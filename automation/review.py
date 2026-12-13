"""Run from the trusted workflow checkout with python3 -m automation.review."""

import base64
import html
import json
import os
import re
import sys
import time
from dataclasses import asdict
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import providers, webhooks
from .context import (
    evidence,
    extra_context,
    instructions,
    redact,
    select,
)
from .diagnostics import ReviewFailure, deprecation, provider_error, warn
from .supplement import CATEGORIES, CONTRACT, Supplement, collect
from .tickets import LINEAR_GRAPHQL, TICKET

MARKER = "<!-- hobby-project-review:v2 -->"
SEVERITY = ("Critical", "High", "Medium", "Low")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, token, body=None, method=None, *, timeout=90, max_bytes=16_000_000):
    if not token.strip():
        raise ValueError("missing credential")
    req = Request(
        url,
        method=method,
        headers={
            "Authorization": token if url == LINEAR_GRAPHQL else "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "hobby-project-review",
        },
        data=json.dumps(body).encode() if body is not None else None,
    )
    try:
        with build_opener(NoRedirect).open(req, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError("response exceeds limit")
            return json.loads(raw)
    except (HTTPException, RecursionError) as exc:
        raise ValueError("invalid response") from exc


def github(path, **kwargs):
    if path.startswith(("/contents/", "/git/trees/")) or re.fullmatch(r"/issues/\d+", path):
        kwargs.update(
            timeout=6,
            max_bytes=6_000_000 if path.startswith("/git/trees/") else 1_500_000,
        )
    return request(
        "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"] + path,
        os.environ["GH_TOKEN"],
        **kwargs,
    )


def pages(get, path, limit):
    for page in range(1, limit + 1):
        items = get(f"{path}?per_page=100&page={page}")
        yield from items
        if len(items) < 100:
            return


def eligible(pr, repo):
    return (
        pr["state"] == "open"
        and not pr["draft"]
        and (pr["head"].get("repo") or {}).get("full_name") == repo
        and pr["base"]["repo"]["full_name"] == repo
    )


def checks_for(get, sha):
    try:
        runs = get(f"/commits/{sha}/check-runs?per_page=100")["check_runs"]
        return [
            {"name": redact(c["name"])[:100], "result": c["conclusion"]}
            for c in runs
            if c.get("head_sha") == sha and c.get("conclusion")
        ][:30]
    except (OSError, ValueError, KeyError):
        return []


def clean(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1500:
        raise ValueError("invalid field")
    text = " ".join(redact(value).split())
    text = re.sub(r"(?i)(?:https?://|www\.)\S+", "[link omitted]", text)
    text = re.sub(r"[\u202a-\u202e\u2066-\u2069]", "", text)
    return re.sub(r"([\\\[\]*_`~|#!])", r"\\\1", html.escape(text)).replace("@", "@\u200b")


def verdict(findings, gaps):
    if any(f["severity"] in SEVERITY[:2] and f["confidence"] == "Proven" for f in findings):
        return "BLOCK"
    if any(
        f["severity"] in SEVERITY[:2] or (f["severity"] == "Medium" and f["confidence"] == "Proven")
        for f in findings
    ):
        return "FIX RECOMMENDED"
    return "INCOMPLETE" if gaps else "CLEAR"


def render(mode, sha, result, locations, gaps, checks, supplement=None, *, assessed=True):
    findings = result["findings"]
    if not isinstance(findings, list) or not isinstance(result["gaps"], list):
        raise ValueError("invalid review")
    missing = list(gaps)
    private = supplement and supplement.private
    if private and result["gaps"]:
        missing.append("Material evidence unavailable. Verify locally.")
    elif not private:
        missing.extend(clean(item) for item in result["gaps"])
    context_rows = []
    if supplement:
        context_rows, unresolved = supplement.assessment_rows(
            result, locations, clean, assessed=assessed
        )
        if unresolved:
            missing.append("One or more explicit criteria need follow-up")
    rows, valid = [], []
    for item in findings:
        path, line = item["path"], item["line"]
        if (
            item["severity"] not in SEVERITY
            or item["confidence"] not in ("Supported", "Proven")
            or type(line) is not int
            or path not in locations
            or line not in (locations[path] or {0})
        ):
            missing.append("A finding had an unverifiable citation or severity")
            continue
        valid.append(item)
        location = clean(TICKET.sub("[ticket]", path) if private else path) + (
            f":{line}" if line else " (deletion)"
        )
        row = f"**{item['severity']} · {item['confidence']}** — {location}\n\n"
        if private:
            category = item.get("category")
            row += (
                CATEGORIES.get(category, CATEGORIES["other"])
                if isinstance(category, str)
                else CATEGORIES["other"]
            )
        else:
            row += (
                f"{clean(item['failure'])} {clean(item['impact'])} "
                f"**Suggested fix** — {clean(item['fix'])}"
            )
        rows.append((SEVERITY.index(item["severity"]), row))
    decision = verdict(valid, missing)
    parts = [
        MARKER,
        "## Hobby Developer Review",
        f"**{decision}** · {mode.title()} · `{sha[:12]}`",
    ]
    parts.extend(context_rows)
    parts.extend(row for _, row in sorted(rows))
    if private and rows:
        parts.append("Private context used. Finding descriptions use fixed categories.")
    if decision == "CLEAR" and not rows:
        parts.append("No actionable defects found in the supplied changes.")
    if missing:
        parts.append("**Coverage** — " + " · ".join(missing))
    successes = sum(c["result"] == "success" for c in checks)
    status = (
        f"{successes}/{len(checks)} sampled head checks successful"
        if checks
        else "no completed head checks supplied"
    )
    parts.append(f"Static review · {status} · no tests executed by this reviewer.")
    return decision, "\n\n".join(parts)


ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    RecursionError,
    OverflowError,
)


def analyze(get, pr, config):
    state = dict(
        number=pr["number"],
        head=pr["head"]["sha"],
        base=pr["base"]["sha"],
        mode="auto",
        gaps=[],
        checks=[],
        supplement=None,
        started=time.time(),
    )
    preview = str(config.get("BUDGET_PREVIEW", "false")).lower() == "true"
    deprecation(config, summary)
    category = "UNKNOWN_ERROR"
    try:
        files = list(pages(get, f"/pulls/{pr['number']}/files", 30))
        category = "CONFIGURATION_ERROR"
        budget = select(
            files,
            pr["changed_files"],
            int(config.get("MAX_DIFF_CHARS", 150000)),
            config["REVIEW_MODE"],
            str(config.get("ADAPTIVE_BUDGETS", "true")).lower() == "true",
        )
        mode, gaps = budget.mode, budget.gaps
        state.update(mode=mode, gaps=gaps)
        category = "UNKNOWN_ERROR"
        if not budget.patches:
            budget.report(summary, 0, preview)
            raise ReviewFailure("NO_USABLE_PATCH")
        checks = state["checks"] = checks_for(get, pr["head"]["sha"])
        extra = extra_context(get, pr, budget.locations)
        supplement = collect(get, request, config, pr, mode, files, budget.patches, extra, summary)
        criteria = 0
        if supplement:
            extra["supplement"] = supplement.payload()
            state["supplement"] = asdict(supplement)
            criteria = sum(len(t["criteria"]) for t in supplement.tickets)
        budget.report(summary, criteria, preview)
        if preview:
            summary("- Preview complete · Inference requests: 0 · Inference cost: $0.00")
            return None
        state.update(
            locations=budget.locations,
            data=evidence(mode, budget.patches, extra, checks),
            prompt=instructions(config["GITHUB_REPOSITORY"], mode)
            + (CONTRACT if supplement else "")
            + budget.guidance(criteria),
            selected=sum(map(len, budget.patches)),
        )
        category = "CONFIGURATION_ERROR"
        routes = providers.configured(config)
        if any(route.webhook for route in routes):
            webhooks.validate(config)
        category = "INVALID_REVIEW_SCHEMA"
        return generate(config, routes, state)
    except ERRORS as exc:
        if preview:
            warn(
                f"Preview incomplete ({category}). Inference requests: 0. Inference cost: $0.00",
                summary,
            )
            return None
        return incomplete(state, failure_category(exc, category))


def failure_category(exc, default):
    if isinstance(exc, ReviewFailure):
        return exc.category
    if isinstance(exc, (OSError, json.JSONDecodeError, UnicodeError)):
        return provider_error(exc)
    return default


def incomplete(state, category):
    warn(f"Review INCOMPLETE ({category}).", summary)
    summary(f"- Duration: {int(time.time() - state['started'])}s")
    _, body = render(
        state["mode"],
        state["head"],
        {"findings": [], "gaps": []},
        {},
        state["gaps"] + [f"Review unavailable ({category})"],
        state["checks"],
        Supplement(**state["supplement"]) if state["supplement"] else None,
        assessed=False,
    )
    return body


def resume_response(config, route, state, remaining, local):
    reg = state["registration"]
    job = reg["job_id"]
    if local:
        return route.poll(
            request,
            job,
            time.monotonic() + min(remaining, state["until"] - time.time()),
            immediate=True,
        )
    # Untrusted dispatches are only wakeups. Reconcile with the original provider.
    try:
        response = route.lookup(request, job)
        waiting = providers.pending(response)
    except ERRORS:
        response = None
        waiting = True
    if waiting and time.time() < state["until"]:
        summary("Still pending. Await another event or expiration.")
        return None
    # A durable, atomic claim covers duplicate dispatches and manual reruns.
    try:
        accepted = webhooks.notify(request, config, reg, "claim")
    except ERRORS:
        # Never overwrite a successful review or submit a fallback without a claim.
        summary("Claim unavailable. Check the receiver before retrying the callback.")
        return None
    if not accepted:
        summary("Callback already handled or superseded.")
        return None
    if response is None:
        raise ValueError("retrieval failed")
    if waiting:
        return route.retrieve(request, job, 5, cancel=True)
    return response


def generate(config, routes, state, *, resume=False, local=False):
    start = state["registration"]["attempt"] - 1 if resume else 0
    deadline = float(config.get("REVIEW_DEADLINE", time.time() + 360))
    for index in range(start, len(routes)):
        route = routes[index]
        remaining = deadline - time.time()
        if remaining < 6:
            return incomplete(state, "REQUEST_TIMEOUT")
        summary(f"- Provider: {route.role} ({route.mode})")
        try:
            if resume and index == start:
                response = resume_response(config, route, state, remaining, local)
                if response is None:
                    return None
            else:
                summary(f"- Submitted diff: {state['selected']:,} characters")
                response = route.submit(
                    request,
                    state["prompt"],
                    state["data"],
                    min(90, remaining),
                )
                if route.background and providers.pending(response):
                    if route.webhook:
                        webhooks.snapshot(config, routes, index, state, response["id"])
                        return None
                    response = route.poll(
                        request,
                        response["id"],
                        time.monotonic() + deadline - time.time(),
                    )
            result = route.parse(response, summary)
        except providers.Unavailable as exc:
            # A lost registration acknowledgement may still result in a dispatch.
            if index + 1 == len(routes) or local:
                return incomplete(state, exc.category)
            summary(f"- Primary unavailable ({exc.category}). Trying fallback once.")
            continue
        decision, body = render(
            state["mode"],
            state["head"],
            result,
            state["locations"],
            state["gaps"],
            state["checks"],
            Supplement(**state["supplement"]) if state["supplement"] else None,
        )
        if len(body.encode()) > 45000:
            raise ReviewFailure("OVERSIZED_REVIEW")
        summary("- Status: " + decision)
        if decision == "INCOMPLETE":
            warn("Review incomplete. Check coverage and acceptance criteria.", summary)
        summary(f"- Completed by {route.role} · Duration: {time.time() - state['started']:.1f}s")
        return body


def summary(line):
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(line, file=out)


def run_review(get, config):
    number = int(config["PR_NUMBER"])
    pr = get(f"/pulls/{number}")
    if not eligible(pr, config["GITHUB_REPOSITORY"]):
        summary("Skipped a draft, closed or external pull request.")
        return
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    if config.get("EVENT_HEAD") and head != config["EVENT_HEAD"]:
        summary("Skipped a superseded pull request event.")
        return
    body = analyze(get, pr, config)
    write_result(config, number, head, base, body)


def write_result(config, number, head, base, body):
    if not body:
        return
    with open(config["GITHUB_OUTPUT"], "a") as output:
        print(f"number={number}\nhead={head}\nbase={base}", file=output)
        print("comment=" + base64.b64encode(body.encode()).decode(), file=output)


def resume_review(get, config, callback=None):
    routes = providers.configured(config)
    state = webhooks.restore(config, routes, callback)
    number = state["number"]
    pr = get(f"/pulls/{number}")
    if (
        not eligible(pr, config["GITHUB_REPOSITORY"])
        or pr["head"]["sha"] != state["head"]
        or pr["base"]["sha"] != state["base"]
    ):
        summary("Skipped superseded review.")
        return
    local = callback is None
    if local and config.get("UPLOADED") == "success":
        try:
            if webhooks.notify(request, config, state["registration"], "register"):
                summary("Registered background review.")
                return
        except ERRORS:
            pass
    if local:
        summary("Registration unavailable. Polling the submitted response.")
    try:
        body = generate(config, routes, state, resume=True, local=local)
    except ERRORS as exc:
        body = incomplete(state, failure_category(exc, "INVALID_REVIEW_SCHEMA"))
    write_result(config, number, state["head"], state["base"], body)


def publish(api, config):
    number = int(config["PR_NUMBER"])
    body = base64.b64decode(config["COMMENT"], validate=True).decode()
    if not body.startswith(MARKER + "\n") or len(body.encode()) > 45_000:
        raise ValueError("invalid comment")
    path = f"/issues/{number}/comments"
    existing = next(
        (
            item["id"]
            for item in pages(api, path, 100)
            if item["user"]["login"] == "github-actions[bot]"
            and item["body"].startswith(MARKER + "\n")
        ),
        None,
    )
    pr = api(f"/pulls/{number}")
    if (
        not eligible(pr, config["GITHUB_REPOSITORY"])
        or pr["head"]["sha"] != config["HEAD_SHA"]
        or pr["base"]["sha"] != config["BASE_SHA"]
    ):
        summary("Skipped publication because the pull request changed.")
        return
    if existing is None:
        api(path, body={"body": body}, method="POST")
    else:
        api(f"/issues/comments/{existing}", body={"body": body}, method="PATCH")


if __name__ == "__main__":
    if sys.argv[1:] == ["analyze"]:
        if os.getenv("GITHUB_EVENT_NAME") == "repository_dispatch":
            with open(os.environ["GITHUB_EVENT_PATH"]) as event:
                resume_review(github, os.environ, json.load(event)["client_payload"])
        else:
            run_review(github, os.environ)
    elif sys.argv[1:] == ["register"]:
        resume_review(github, os.environ)
    elif sys.argv[1:] == ["publish"]:
        publish(github, os.environ)
    else:
        raise SystemExit("expected analyze or publish")
