"""Recover missing PR patches from regular blobs at immutable revisions."""

import base64
import re
import subprocess
import tempfile
import time
from pathlib import Path

from .context import changed_lines, complete_hunks, priority
from .redaction import KEY, private_path

MIB = 1024**2


def reconstruct(before, after, seconds):
    with tempfile.TemporaryDirectory() as root:
        for name, data in (("old", before), ("new", after)):
            Path(root, name).write_bytes(data)
        result = subprocess.run(
            [
                "git",
                "diff",
                "--no-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--",
                "old",
                "new",
            ],
            cwd=root,
            env={
                "GIT_CONFIG_NOSYSTEM": "1",
                "HOME": root,
                "GIT_CEILING_DIRECTORIES": root,
            },
            capture_output=True,
            timeout=seconds,
        )
        if result.returncode != 1:
            raise ValueError
        patch = result.stdout.decode().partition("\n@@ ")
        if not patch[1]:
            raise ValueError
        return "@@ " + patch[2].removesuffix("\n")


def recover(files, pr, get):
    deadline = time.monotonic() + 60
    cache = {}
    trees = {}
    remaining = 10 * MIB
    base = None
    head = pr["head"]["sha"]

    def fetch(path):
        if time.monotonic() >= deadline:
            raise TimeoutError
        return get(path)

    def read(ref, path):
        nonlocal remaining
        if ref not in trees:
            trees[ref] = {}
            tree = fetch(f"/git/trees/{ref}?recursive=1")
            trees[ref] = {
                row["path"]: row
                for row in tree["tree"]
                if row["mode"] in ("100644", "100755") and row["type"] == "blob"
            }
        row = trees[ref][path]
        sha = row["sha"]
        if sha not in cache:
            if (
                len(cache) >= 20
                or not 0 <= row["size"] <= min(MIB, remaining)
                or not re.fullmatch("[0-9a-f]{40}", sha)
            ):
                raise ValueError
            cache[sha] = None
            obj = fetch("/git/blobs/" + sha)
            if obj["encoding"] != "base64" or obj["sha"] != sha:
                raise ValueError
            data = base64.b64decode(obj["content"])
            remaining -= len(data)
            if len(data) != row["size"] or b"\0" in data or KEY.search(data.decode()):
                raise ValueError
            cache[sha] = data
        if cache[sha] is None:
            raise ValueError
        return cache[sha]

    for item in sorted(files, key=priority, reverse=True):
        raw = item.get("patch") or ""
        path = item["filename"]
        old = item.get("previous_filename", path)
        status = item["status"]
        if (
            not item.get("changes")
            or private_path(path)
            or private_path(old)
            or KEY.search(raw)
            or status not in ("added", "removed", "modified", "renamed")
            or (status == "renamed" and old == path)
        ):
            continue
        if (
            raw.startswith("@@")
            and not complete_hunks(raw, raw)[2]
            and changed_lines(raw)[1] == item["changes"]
        ):
            continue
        try:
            if base is None:
                base = ""
                comparison = fetch(f"/compare/{pr['base']['sha']}...{head}?per_page=1")
                candidate = comparison["merge_base_commit"]["sha"]
                if re.fullmatch("[0-9a-f]{40}", candidate):
                    base = candidate
            if not base or time.monotonic() >= deadline:
                break
            before = b"" if status == "added" else read(base, old)
            after = b"" if status == "removed" else read(head, path)
            left = deadline - time.monotonic()
            if left <= 0:
                break
            patch = reconstruct(before, after, left)
            added, changes = changed_lines(patch)
            if (
                changes == item["changes"]
                and len(added) == item.get("additions", len(added))
                and changes - len(added) == item.get("deletions", changes - len(added))
                and not complete_hunks(patch, patch)[2]
            ):
                item.update(patch=patch, reconstructed=True)
        except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
            continue
