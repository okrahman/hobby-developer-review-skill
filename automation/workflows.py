"""Read direct job-level reusable workflow calls as bounded, untrusted evidence."""

import re
from urllib.request import Request

from .context import KEY, PRIVATE, read_source, redact
from .tickets import UNAVAILABLE, size

PATH = r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml"
EXTERNAL = re.compile(rf"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/({PATH})@([a-fA-F0-9]{{40}})")
LOCAL = re.compile(rf"\./({PATH})")


def calls(source, notes):
    # BaseLoader only constructs strings, lists and mappings, including for tagged scalars.
    try:
        import yaml
    except ImportError:
        notes.add("Workflow parser unavailable")
        return

    if not source or len(source) > 200_000 or KEY.search(source):
        notes.add("Workflow caller unavailable")
        return
    try:
        jobs = yaml.load(source, Loader=yaml.BaseLoader)["jobs"]
        for job in jobs.values():
            if isinstance(job, dict) and isinstance(job.get("uses"), str):
                yield job["uses"]
    except (yaml.YAMLError, RecursionError, TypeError, KeyError, AttributeError):
        notes.add("Workflow caller unreadable")


def resolve(ref, repo, head, allowed):
    if local := LOCAL.fullmatch(ref):
        path, owner, sha = local[1], repo, head
    elif external := EXTERNAL.fullmatch(ref):
        owner, path, sha = external.groups()
        if owner.lower() == repo.lower():
            # A pinned call to another revision does not represent the reviewed head.
            if sha.lower() != head.lower():
                return None
            owner = repo
        elif owner.lower() not in allowed or owner.split("/")[1] in (".", ".."):
            return None
    else:
        return None
    if PRIVATE.search(path) or redact(path) != path or redact(owner) != owner:
        return None
    return owner, path, sha.lower()


def excerpt(source, label, budget, notes):
    if not source or KEY.search(source) or "\x00" in source:
        notes.add("Reusable workflow unavailable")
        return None
    item = dict(kind="workflow", path=label, start=1, text="")
    # Prefer complete files. For long workflows keep a contiguous, line-numbered
    # window around the permissions/concurrency and job declarations.
    lines = source.splitlines()
    if size(dict(item, text=redact(source))) > budget:
        notes.add("Reusable workflow truncated")
        anchor = next(
            (
                i
                for i, line in enumerate(lines)
                if line.startswith(("permissions:", "concurrency:", "jobs:"))
            ),
            0,
        )
        item["start"] = max(1, anchor - 2)
    remaining = budget - size(item)
    for line in lines[item["start"] - 1 :]:
        line = redact(line)
        remaining -= size(line)
        if remaining < 0:
            notes.add("Reusable workflow truncated")
            break
        item["text"] += line + "\n"
    item["text"] = item["text"].rstrip()
    if item["text"]:
        return item
    notes.add("Reusable workflow unavailable")
    return None


def workflows(get, read_json, pr, files, allowlist, limit, chars, notes):
    repo = pr["head"]["repo"]["full_name"]
    head = pr["head"]["sha"]
    allowed = {name.strip().lower() for name in allowlist.split(",") if name.strip()}
    seen = set()
    results = []
    reads = 0
    for file in files:
        path = file["filename"]
        if (
            file.get("status") == "removed"
            or not re.fullmatch(PATH, path)
            or PRIVATE.search(path)
            or redact(path) != path
        ):
            continue
        if reads >= limit:
            notes.add("Workflow read limit reached")
            break
        reads += 1
        for ref in calls(read_source(get, path, head), notes):
            target = resolve(ref, repo, head, allowed)
            if not target:
                notes.add("Workflow reference excluded or unpinned")
                continue
            if target in seen:
                continue
            seen.add(target)
            if reads >= limit:
                notes.add("Workflow read limit reached")
                return results, reads
            if chars - size(results) <= 2:
                notes.add("Reusable workflow truncated")
                return results, reads
            reads += 1
            owner, workflow, sha = target
            label = workflow
            fetch = get
            if owner != repo:
                # Fixed public GitHub destination, no auth headers, no redirects.
                label = f"{owner}/{workflow}@{sha}"

                def fetch(path, owner=owner):
                    req = Request(
                        f"https://api.github.com/repos/{owner}{path}",
                        headers={"User-Agent": "hobby-project-review"},
                    )
                    return read_json(req, 6, 1_500_000)

            try:
                source = read_source(fetch, workflow, sha)
            except UNAVAILABLE:
                source = ""
            budget = min(8_000, chars - size(results) - 2)
            item = excerpt(source, label, budget, notes)
            if item:
                results.append(item)
    return results, reads
