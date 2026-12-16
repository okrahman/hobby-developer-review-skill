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
    source = safe_source(label.split("@", 1)[0], source)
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
            budget = min(24_000 if chars >= 120_000 else 8_000, chars - size(results) - 2)
            item = excerpt(source, label, budget, notes)
            if item:
                results.append(item)
    return results, reads


TEST_COMMAND = re.compile(
    r"(?:(?:/usr/bin/)?python3? -m (?:unittest|pytest)|pytest|node --test|"
    r"npm (?:run )?test|go test|cargo test)(?: [a-zA-Z0-9_./-]+)*"
)


def mapping(node):
    """Reject ambiguous paths instead of guessing which duplicate key wins."""
    if node is None or node.id != "mapping":
        return {}
    fields = {}
    for key, value in node.value:
        if key.id != "scalar" or key.value in fields or key.value == "<<":
            raise UnsafeYaml
        fields[key.value] = value
    return fields


def default_shell(fields, inherited=None):
    defaults = mapping(fields.get("defaults"))
    return mapping(defaults.get("run")).get("shell", inherited)


def run_commands(source):
    """Extract simple commands only from complete, redacted workflow documents."""
    commands = []
    try:
        root = mapping(yaml_tree(source))
        shell = default_shell(root)
        jobs = root.get("jobs")
        for job in mapping(jobs).values():
            fields = mapping(job)
            steps = fields.get("steps")
            if "uses" in fields or steps is None or steps.id != "sequence":
                continue
            job_shell = default_shell(fields, shell)
            for step in steps.value:
                fields = mapping(step)
                run = fields.get("run")
                if "uses" in fields or run is None or run.id != "scalar":
                    continue
                effective = fields.get("shell", job_shell)
                if effective is not None and (
                    effective.id != "scalar"
                    or effective.value.lower() not in {"sh", "bash", "pwsh", "powershell", "cmd"}
                ):
                    continue
                if (
                    effective is not None
                    and effective.value.lower() in {"pwsh", "powershell"}
                    and ("<#" in run.value or "#>" in run.value)
                ):
                    continue
                # A cmd caret can continue the previous command onto a test-looking line.
                if (
                    effective is not None
                    and effective.value.lower() == "cmd"
                    and any(line.rstrip().endswith("^") for line in run.value.splitlines())
                ):
                    continue
                # Avoid treating quoted text or a here-document as a separate command.
                if any(mark in run.value for mark in ("<<", "'", '"', "\\", "`")):
                    continue
                for line in run.value.splitlines():
                    command = line.strip()
                    if (
                        len(command) <= 120
                        and TEST_COMMAND.fullmatch(command)
                        and command in source[run.start_mark.index : run.end_mark.index]
                    ):
                        commands.append(command)
    except UnsafeYaml:
        return []
    return commands


def configured_commands(budget, supplement, snapshots):
    """Use only complete definitions already available during evidence selection."""
    commands = []
    excluded = {path for path, _ in budget.exclusions}
    for path, patch in zip(budget.locations, budget.patches, strict=True):
        if path in excluded or not re.fullmatch(PATH, path):
            continue
        header, _, body = patch.partition("\n")
        if header == f"added {path}":
            hunk, _, rows = body.partition("\n")
            if not re.fullmatch(r"@@ -0,0 \+1(?:,\d+)? @@", hunk) or "\n@@ " in rows:
                continue
            source = "\n".join(row[1:] for row in rows.split("\n") if row.startswith("+"))
        else:
            source = safe_source(path, snapshots.get(path, ""))
        if source:
            commands.extend(run_commands(source))
    if supplement and "Reusable workflow truncated" not in supplement.notes:
        for item in supplement.related:
            if item["kind"] == "workflow" and item["start"] == 1:
                commands.extend(run_commands(item["text"]))
    return list(dict.fromkeys(commands))[:5]
