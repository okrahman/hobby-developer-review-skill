"""Run from the trusted workflow checkout with python3 -m automation.review."""

import base64
import hashlib
import html
import json
import os
import re
import sys
import time
from collections import Counter
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .context import (
    evidence,
    extra_context,
    instructions,
    redact,
    select,
)
from .diagnostics import ReviewFailure, deprecation, parse_chat, provider_error, warn
from .supplement import CATEGORIES, CONTRACT, collect
from .tickets import LINEAR_GRAPHQL, TICKET

MARKER = "<!-- hobby-project-review:v2 -->"
RUN_MARKER = re.compile(r"<!-- hobby-run:([0-9a-f]{16}):([0-9]+):([0-9a-f]{40}):([0-9a-f]{40}) -->")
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
    return read_json(req, timeout, max_bytes)


def read_json(req, timeout, max_bytes):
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
            timeout=6, max_bytes=6_000_000 if path.startswith("/git/trees/") else 1_500_000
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


CHECK_LABELS = {
    "success": "Passed",
    "failure": "Failed",
    "skipped": "Skipped",
    "cancelled": "Cancelled",
    "pending": "Pending",
    "neutral": "Neutral",
    "timed_out": "Timed out",
    "action_required": "Action required",
    "stale": "Stale",
    "startup_failure": "Startup failure",
    "other": "Other",
}


def checks_for(get, sha):
    try:
        page = get(f"/commits/{sha}/check-runs?per_page=100")
        runs = page["check_runs"]
        if not isinstance(runs, list):
            raise ValueError("invalid checks")
        matches = [c for c in runs if c.get("head_sha") == sha]
        items = []
        for check in matches[:30]:
            result = check.get("conclusion")
            if result is None and check.get("status") in (
                "queued",
                "in_progress",
                "pending",
                "waiting",
                "requested",
            ):
                result = "pending"
            items.append(
                {
                    "name": redact(check["name"])[:100],
                    "result": result if result in CHECK_LABELS else "other",
                }
            )
        truncated = len(matches) > 30 or page.get("total_count", len(runs)) > len(runs)
        return {"runs": items, "truncated": truncated}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def ci_report(checks):
    if checks is None:
        return "**CI status** · Head checks unavailable"
    runs = checks["runs"]
    if not runs and not checks["truncated"]:
        return "**CI status** · No checks found for this head"
    counts = Counter(c["result"] for c in runs)
    rows = [f"**CI status** · {len(runs)} sampled head checks"]
    if checks["truncated"]:
        rows[0] += " · Sample truncated"
    for result, label in CHECK_LABELS.items():
        if counts[result] or result in ("success", "failure", "skipped", "cancelled", "pending"):
            rows.append(f"- {label}: {counts[result]}")
    return "\n".join(rows)


def provider(config, prompt, data, selected):
    base = config.get("API_BASE_URL", "").rstrip("/")
    try:
        parts = urlsplit(base)
        port = parts.port
    except ValueError:
        raise ReviewFailure("CONFIGURATION_ERROR") from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or port == 0
        or any(c.isspace() for c in base)
        or parts.username is not None
        or parts.query
        or parts.fragment
        or not config.get("MODEL", "").strip()
        or not config.get("REVIEW_API_KEY", "").strip()
    ):
        raise ReviewFailure("CONFIGURATION_ERROR")
    body = {
        "model": config["MODEL"],
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": data},
        ],
    }
    summary(f"- Inference requests: 1 · Submitted diff: {selected:,} characters")
    try:
        response = request(base + "/chat/completions", config["REVIEW_API_KEY"], body)
    except (OSError, ValueError) as exc:
        raise ReviewFailure(provider_error(exc)) from None
    return parse_chat(response, summary)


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
    parts = [MARKER, "## Hobby Developer Review", f"**{decision}** · {mode.title()} · `{sha[:12]}`"]
    parts.extend(context_rows)
    parts.extend(row for _, row in sorted(rows))
    if private and rows:
        parts.append("Private context used. Finding descriptions use fixed categories.")
    if decision == "CLEAR" and not rows:
        parts.append("No actionable defects found in the supplied changes.")
    if missing:
        parts.append("**Coverage** — " + " · ".join(missing))
    parts.append(ci_report(checks))
    parts.append("Static review · no tests executed by this reviewer.")
    return decision, "\n\n".join(parts)


def analyze(get, pr, config):
    started = time.monotonic()
    preview = str(config.get("BUDGET_PREVIEW", "false")).lower() == "true"
    deprecation(config, summary)
    mode, gaps, checks, supplement = "auto", [], None, None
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
        category = "UNKNOWN_ERROR"
        if not budget.patches:
            budget.report(summary, 0, preview)
            raise ReviewFailure("NO_USABLE_PATCH")
        checks = checks_for(get, pr["head"]["sha"])
        extra = extra_context(get, pr, budget.locations)
        supplement = collect(
            get, request, config, pr, mode, files, budget.patches, extra, summary, read_json
        )
        criteria = 0
        if supplement:
            extra["supplement"] = supplement.payload()
            criteria = sum(len(t["criteria"]) for t in supplement.tickets)
        budget.report(summary, criteria, preview)
        if preview:
            summary("- Preview complete · Inference requests: 0 · Inference cost: $0.00")
            return None
        prompt = instructions(config["GITHUB_REPOSITORY"], mode) + (CONTRACT if supplement else "")
        data = evidence(mode, budget.patches, extra, checks)
        category = "INVALID_REVIEW_SCHEMA"
        result = provider(
            config, prompt + budget.guidance(criteria), data, sum(map(len, budget.patches))
        )
        decision, body = render(
            mode, pr["head"]["sha"], result, budget.locations, gaps, checks, supplement
        )
        if len(body.encode()) > 45_000:
            raise ReviewFailure("OVERSIZED_REVIEW")
        if decision == "INCOMPLETE":
            warn("Review incomplete. Check coverage and acceptance criteria.", summary)
        summary("- Status: " + decision)
        return body
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        RecursionError,
        OverflowError,
    ) as exc:
        # Never log exception text, provider messages or private context.
        if isinstance(exc, ReviewFailure):
            category = exc.category
        if preview:
            warn(
                f"Preview incomplete ({category}). Inference requests: 0. Inference cost: $0.00",
                summary,
            )
            return None
        warn(f"Review INCOMPLETE ({category}).", summary)
        _, body = render(
            mode,
            pr["head"]["sha"],
            {"findings": [], "gaps": []},
            {},
            gaps + [f"Review unavailable ({category})"],
            checks,
            supplement,
            assessed=False,
        )
        return body
    finally:
        summary(f"- Duration: {time.monotonic() - started:.1f}s")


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
    if body is None:
        return
    with open(config["GITHUB_OUTPUT"], "a") as output:
        print(f"head={head}\nbase={base}", file=output)
        print("comment=" + base64.b64encode(body.encode()).decode(), file=output)


def publish(api, config):
    number = int(config["PR_NUMBER"])
    body = base64.b64decode(config["COMMENT"], validate=True).decode()
    if not body.startswith(MARKER + "\n") or len(body.encode()) > 45_000:
        raise ValueError("invalid comment")
    path = f"/issues/{number}/comments"
    existing = next(
        (
            item
            for item in pages(api, path, 100)
            if item["user"]["login"] == "github-actions[bot]"
            and item["body"].startswith(MARKER + "\n")
        ),
        None,
    )
    pr = api(f"/pulls/{number}")
    head, base = config["HEAD_SHA"], config["BASE_SHA"]
    if (
        not eligible(pr, config["GITHUB_REPOSITORY"])
        or pr["head"]["sha"] != head
        or pr["base"]["sha"] != base
    ):
        summary("Skipped publication because the pull request changed.")
        return

    published_runs = {}
    if existing:
        for line in reversed(existing["body"].rstrip().splitlines()):
            marker = RUN_MARKER.fullmatch(line)
            if marker is None:
                break
            scope, run_number, reviewed_head, reviewed_base = marker.groups()
            if (reviewed_head, reviewed_base) == (head, base):
                published_runs[scope] = max(published_runs.get(scope, 0), int(run_number))

    # Replays keep their original run number, but manual replays can review new commits.
    if config.get("GITHUB_RUN_NUMBER") and config.get("GITHUB_WORKFLOW_REF"):
        workflow = config["GITHUB_WORKFLOW_REF"].split("@", 1)[0]
        scope = hashlib.sha256(workflow.encode()).hexdigest()[:16]
        run_number = int(config["GITHUB_RUN_NUMBER"])
        if published_runs.get(scope, 0) > run_number:
            summary("Skipped publication because a newer run already reviewed these commits.")
            return
        published_runs[scope] = run_number
    if published_runs:
        footer = "\n".join(
            f"<!-- hobby-run:{scope}:{run_number}:{head}:{base} -->"
            for scope, run_number in sorted(published_runs.items())
        )
        body += f"\n\n{footer}"
    if existing is None:
        api(path, body={"body": body}, method="POST")
    else:
        api(f"/issues/comments/{existing['id']}", body={"body": body}, method="PATCH")


if __name__ == "__main__":
    if sys.argv[1:] == ["analyze"]:
        run_review(github, os.environ)
    elif sys.argv[1:] == ["publish"]:
        publish(github, os.environ)
    else:
        raise SystemExit("expected analyze or publish")
