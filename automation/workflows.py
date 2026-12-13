"""Read direct job-level reusable workflow calls as bounded, untrusted evidence."""

import re
from urllib.request import Request

from .context import read_source
from .redaction import UnsafeYaml, private_path, safe_source, yaml_tree
from .tickets import UNAVAILABLE, size

PATH = r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml"
EXTERNAL = re.compile(rf"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)/({PATH})@([a-fA-F0-9]{{40}})")
LOCAL = re.compile(rf"\./({PATH})")


def calls(source, notes):
    if not source:
        notes.add("Workflow caller unavailable")
        return
    try:
        root = yaml_tree(source)
    except UnsafeYaml:
        notes.add("Workflow caller unreadable")
        return
    if root is None or root.id != "mapping":
        notes.add("Workflow caller unreadable")
        return
    for key, jobs in root.value:
        if key.value == "jobs" and jobs.id == "mapping":
            for _, job in jobs.value:
                if job.id == "mapping":
                    for name, value in job.value:
                        if name.value == "uses" and value.id == "scalar":
                            yield value.value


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
    if private_path(path) or private_path(owner):
        return None
    return owner, path, sha.lower()


def excerpt(source, label, budget, notes):
    source = safe_source(label, source)
    if not source:
        notes.add("Reusable workflow unavailable")
        return None
    item = dict(kind="workflow", path=label, start=1, text="")
    # Prefer complete files. For long workflows keep a contiguous, line-numbered
    # window around the permissions/concurrency and job declarations.
    lines = source.splitlines()
    if size(dict(item, text=source)) > budget:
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
        if file.get("status") == "removed" or not re.fullmatch(PATH, path) or private_path(path):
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
