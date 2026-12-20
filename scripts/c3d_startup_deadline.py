"""Watch one disposable review job from its trusted launcher."""

import argparse
import json
import re
import subprocess
import time


WAITING = {"queued", "pending", "waiting", "requested"}


def api(path, method="GET"):
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", method, path],
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    if method == "GET":
        return json.loads(result.stdout)


def watch(api, repo, run_id, job_id, label, deadline, *, now=time.time, sleep=time.sleep):
    if (
        not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
        or repo.split("/")[1] in {".", ".."}
        or min(run_id, job_id, deadline) < 1
        or not re.fullmatch(r"c3d-[0-9a-f]{32}", label)
    ):
        raise ValueError("Expected a repository, run ID, job ID, disposable label and deadline.")

    actions = f"repos/{repo}/actions"
    run_path = f"{actions}/runs/{run_id}"

    def waiting():
        job = api(f"{actions}/jobs/{job_id}")
        if job["id"] != job_id or job["run_id"] != run_id or job["labels"] != [label]:
            raise ValueError("GitHub returned a different review job.")
        if job["status"] in {"in_progress", "completed"}:
            return False
        if job["status"] not in WAITING:
            raise ValueError("GitHub returned an unexpected review job status.")
        return True

    while waiting():
        remaining = deadline - now()
        if remaining > 0:
            sleep(min(5, remaining))
            continue
        run = api(run_path)
        if run["id"] != run_id:
            raise ValueError("GitHub returned a different review run.")
        if run["run_attempt"] != 1 or run["status"] == "completed" or not waiting():
            break
        api(f"{run_path}/cancel", method="POST")
        return "GitHub accepted the cancellation for the review that missed its startup deadline."
    return "The review is no longer waiting for its disposable runner."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--job-id", required=True, type=int)
    parser.add_argument("--label", required=True)
    parser.add_argument("--deadline", required=True, type=int, help="Startup deadline as Unix seconds")
    try:
        print(watch(api, **vars(parser.parse_args())))
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        parser.exit(1, "Could not verify the disposable review job or confirm cancellation.\n")
