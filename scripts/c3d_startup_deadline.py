"""Watch one disposable review job from its trusted launcher."""

import argparse
import json
import re
import subprocess
import time
from email.parser import Parser

if __package__:
    from .c3d_deadline import parse_deadline
else:
    from c3d_deadline import parse_deadline


WAITING = {"queued", "pending", "waiting", "requested"}
POLL_SECONDS = 5
RECOVERY_SECONDS = 30


class TemporaryAPIError(OSError):
    def __init__(self, retry_after=0):
        self.retry_after = retry_after


class ThrottledAPIError(TemporaryAPIError):
    """GitHub explicitly rejected the request due to a rate limit."""


def is_secondary_rate_limit(body):
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    message = payload.get("message") if isinstance(payload, dict) else None
    return isinstance(message, str) and message.casefold().startswith(
        "you have exceeded a secondary rate limit"
    )


def api(path, method="GET", timeout=10):
    try:
        result = subprocess.run(
            ["gh", "api", "--hostname", "github.com", "--include", "--method", method, path],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise TemporaryAPIError() from None
    headers, _, body = result.stdout.partition("\n\n")
    status_line, _, fields = headers.partition("\n")
    match = re.fullmatch(r"HTTP/\S+ ([0-9]{3})(?: .*)?", status_line)
    if not match:
        if result.returncode:
            raise TemporaryAPIError()
        raise ValueError("GitHub returned no HTTP status.")
    status = int(match[1])
    headers = Parser().parsestr(fields)
    retry_after = headers.get("Retry-After", "")
    delay = int(retry_after) if re.fullmatch(r"[0-9]{1,9}", retry_after) else None
    rate_exhausted = headers.get("X-RateLimit-Remaining") == "0"
    if status == 429 or (
        status == 403 and (retry_after or rate_exhausted or is_secondary_rate_limit(body))
    ):
        reset = headers.get("X-RateLimit-Reset", "")
        if rate_exhausted and re.fullmatch(r"[0-9]{1,12}", reset):
            delay = max(delay or 0, int(reset) - int(time.time()))
        raise ThrottledAPIError(60 if delay is None else delay)
    if status >= 500 or status == 408:
        raise TemporaryAPIError(delay or 0)
    if method == "POST" and status == 409:
        raise TemporaryAPIError()
    if method == "GET" and status == 200:
        if result.returncode:
            raise TemporaryAPIError(delay or 0)
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            raise TemporaryAPIError(delay or 0) from None
    if method != "POST" or status != 202:
        raise ValueError("GitHub rejected the review job request.")


def watch(api, repo, run_id, job_id, label, deadline, *, now=time.time, sleep=time.sleep):
    if (
        not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
        or repo.split("/")[1] in {".", ".."}
        or min(run_id, job_id) < 1
        or not re.fullmatch(r"c3d-[0-9a-f]{32}", label)
    ):
        raise ValueError("Expected a repository, run ID, job ID and disposable label.")

    started_at = now()
    deadline = parse_deadline(deadline, started_at)
    actions = f"repos/{repo}/actions"
    run_path = f"{actions}/runs/{run_id}"
    recovery_until = max(deadline, started_at) + RECOVERY_SECONDS

    def read(path, cap=None):
        delay = 1
        while True:
            try:
                return api(path) if cap is None or cap >= 10 else api(path, timeout=max(1, cap))
            except TemporaryAPIError as error:
                wait = max(delay, error.retry_after)
                if now() + wait >= recovery_until:
                    raise
                sleep(wait)
                delay = min(delay * 2, POLL_SECONDS)

    def waiting():
        job = read(f"{actions}/jobs/{job_id}")
        if job["id"] != job_id or job["run_id"] != run_id or job["labels"] != [label]:
            raise ValueError("GitHub returned a different review job.")
        if job["status"] in {"in_progress", "completed"}:
            return False
        if job["status"] not in WAITING:
            raise ValueError("GitHub returned an unexpected review job status.")
        return True

    def first_attempt_active(cap=None):
        run = read(run_path, cap)
        if run["id"] != run_id:
            raise ValueError("GitHub returned a different review run.")
        return run["run_attempt"] == 1 and run["status"] != "completed"

    while waiting():
        remaining = deadline - now()
        if remaining > 0:
            sleep(min(POLL_SECONDS, remaining))
            continue
        if not first_attempt_active() or not waiting():
            break
        if now() >= recovery_until:
            raise TimeoutError("The cancellation window expired while checking the job.")
        try:
            api(f"{run_path}/cancel", method="POST")
        except ThrottledAPIError as error:
            # An explicit rejection permits a retry after a fresh run and job check.
            wait = max(1, error.retry_after)
            if now() + wait >= recovery_until:
                raise
            sleep(wait)
            continue
        except TemporaryAPIError:
            # The server may already have accepted the write. Only read after uncertainty.
            while True:
                remaining = recovery_until - now()
                if remaining <= 0:
                    raise
                if not first_attempt_active(remaining):
                    break
                remaining = recovery_until - now()
                if remaining <= 0:
                    raise
                sleep(min(POLL_SECONDS, remaining))
            return "The first review attempt ended after the unconfirmed cancellation request."
        return "GitHub accepted the cancellation for the review that missed its startup deadline."
    return "The review is no longer waiting for its disposable runner."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--job-id", required=True, type=int)
    parser.add_argument("--label", required=True)
    parser.add_argument("--deadline", required=True, help="Startup deadline as Unix seconds")
    try:
        print(watch(api, **vars(parser.parse_args())))
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        parser.exit(1, "Could not verify the disposable review job or confirm cancellation.\n")
