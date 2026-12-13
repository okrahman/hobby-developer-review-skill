"""Run from the trusted workflow checkout with python3 -m automation.review."""

import base64
import hashlib
import html
import json
import os
import re
import sys
from collections import Counter
from http.client import HTTPException
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .context import (
    BUDGETS,
    choose_mode,
    evidence,
    extra_context,
    instructions,
    redact,
    select,
)
from .supplement import CATEGORIES, CONTRACT, collect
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


def provider(config, mode, data, *, enhanced=False):
    base = config["API_BASE_URL"].rstrip("/")
    parts = urlsplit(base)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
        or not config["MODEL"].strip()
    ):
        raise ValueError("invalid model configuration")
    limit = min(int(config["MAX_OUTPUT_TOKENS"]), BUDGETS[mode][1])
    if limit <= 0:
        raise ValueError("invalid token limit")
    # OpenAI counts reasoning and visible output against this same ceiling.
    limit_field = "max_completion_tokens" if parts.hostname == "api.openai.com" else "max_tokens"
    body = {
        "model": config["MODEL"],
        limit_field: limit,
        "messages": [
            {
                "role": "system",
                "content": instructions(config["GITHUB_REPOSITORY"], mode)
                + (CONTRACT if enhanced else ""),
            },
            {"role": "user", "content": data},
        ],
    }
    response = request(base + "/chat/completions", config["REVIEW_API_KEY"], body)
    if isinstance(response.get("usage"), dict):
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = response["usage"].get(key)
            if type(value) is int:
                summary(f"- {key}: {value}")
    choice = response["choices"][0]
    if choice.get("finish_reason") != "stop" or choice["message"].get("refusal"):
        raise ValueError("incomplete model response")
    return json.loads(choice["message"]["content"])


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


def render(mode, sha, result, locations, gaps, checks, supplement=None):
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
        context_rows, unresolved = supplement.assessment_rows(result, locations, clean)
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
    return "\n\n".join(parts)


def analyze(get, pr, config):
    mode, gaps, checks, supplement = "auto", [], None, None
    try:
        files = list(pages(get, f"/pulls/{pr['number']}/files", 30))
        mode = choose_mode(files, config["REVIEW_MODE"])
        limit = min(int(config["MAX_DIFF_CHARS"]), BUDGETS[mode][0])
        patches, locations, gaps = select(files, pr["changed_files"], limit)
        if not patches:
            raise ValueError("no usable patch")
        checks = checks_for(get, pr["head"]["sha"])
        extra = extra_context(get, pr, locations)
        supplement = collect(
            get, request, config, pr, mode, files, patches, extra, summary, read_json
        )
        if supplement:
            extra["supplement"] = supplement.payload()
        result = provider(
            config, mode, evidence(mode, patches, extra, checks), enhanced=bool(supplement)
        )
        body = render(mode, pr["head"]["sha"], result, locations, gaps, checks, supplement)
        if len(body.encode()) > 45_000:
            raise ValueError("oversized review")
        return body
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        # Exception text may contain private paths or provider data.
        gaps.append("Review unavailable or invalid. Check workflow configuration and rerun.")
        return render(
            mode, pr["head"]["sha"], {"findings": [], "gaps": []}, {}, gaps, checks, supplement
        )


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
    # The publisher is serialized per PR. Replays retain the original workflow
    # run number, even when a newer run reviewed exactly the same pair of SHAs.
    if config.get("GITHUB_RUN_NUMBER") and config.get("GITHUB_WORKFLOW_REF"):
        workflow = config["GITHUB_WORKFLOW_REF"].split("@", 1)[0]
        scope = hashlib.sha256(workflow.encode()).hexdigest()[:16]
        prefix = f"<!-- hobby-run:{scope}:"
        run_number = int(config["GITHUB_RUN_NUMBER"])
        if existing:
            match = re.search(r"^" + re.escape(prefix) + r"(\d+) -->$", existing["body"], re.M)
            if match and int(match[1]) > run_number:
                summary("Skipped publication because a newer run already published.")
                return
        body += f"\n\n{prefix}{run_number} -->"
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
        api(f"/issues/comments/{existing['id']}", body={"body": body}, method="PATCH")


if __name__ == "__main__":
    if sys.argv[1:] == ["analyze"]:
        run_review(github, os.environ)
    elif sys.argv[1:] == ["publish"]:
        publish(github, os.environ)
    else:
        raise SystemExit("expected analyze or publish")
