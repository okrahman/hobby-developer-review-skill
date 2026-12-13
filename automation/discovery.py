"""Best-effort static discovery from a single head tree and a few candidate files."""

import re
from pathlib import PurePosixPath

from .context import KEY, PRIVATE, priority, read_source, redact
from .tickets import UNAVAILABLE, size
from .workflows import workflows

SOURCE = {".py", ".js", ".ts", ".jsx", ".tsx", ".rs", ".go", ".java", ".kt", ".rb", ".cs", ".php"}
SYMBOL = re.compile(r"\b(?:def|class|function|func|fn|interface|const|type)\s+([a-zA-Z_]\w*)")
IMPORT = re.compile(r"""\b(?:from|import|use|require)\s*[( ]*['"]?([\w./:-]+)""")
TEST = re.compile(
    r"(^|/)(?:tests?|__tests__|specs?|integration|test_[^/]*)\b|(?:[._](?:spec|test)|Test)\.", re.I
)
SKIP = re.compile(
    r"(^|/)(?:node_modules|vendor|dist|build|generated|coverage|\.git)(?:/|$)|\.min\."
)


def candidates(tree, changed, code, priority_paths):
    modules = {PurePosixPath(path).stem.lower() for path in priority_paths[:32]}
    imports = {re.split(r"[./:]", item)[-1].lower() for item in IMPORT.findall(code)[:32]}
    imports.discard("")
    symbols = set(SYMBOL.findall(code)[:32])
    parents = {str(PurePosixPath(path).parent) for path in changed}
    terms = modules | imports | {s.lower() for s in symbols}
    ranked = []
    for entry in tree[:20_000]:
        path = entry["path"]
        if (
            entry["type"] != "blob"
            or entry["mode"] not in ("100644", "100755")
            or path in changed
            or not 0 < entry["size"] <= 200_000
            or SKIP.search(path)
            or PRIVATE.search(path)
            or redact(path) != path
            or len(path) > 300
            or not path.isprintable()
        ):
            continue
        file = PurePosixPath(path)
        stem = file.stem.lower()
        related = any(term and term in stem for term in terms)
        nearby = str(file.parent) in parents
        if file.name.lower() in ("readme.md", "runbook.md"):
            kind, score = "doc", 4 + int(nearby)
        elif file.suffix not in SOURCE:
            continue
        elif TEST.search(path):
            kind, score = "test", 10 if related else 2
        elif stem in imports:
            kind, score = "dependency", 9
        elif related or nearby or stem in ("main", "app", "worker", "routes", "handler"):
            kind, score = "caller", 6 + int(related) + int(nearby)
        else:
            continue
        ranked.append((-score, path, kind))
    # Avoid using the entire read budget on a single kind of evidence.
    seen = set()
    first, rest = [], []
    for candidate in sorted(ranked):
        kind = candidate[2]
        (rest if kind in seen else first).append(candidate)
        seen.add(kind)
    return first + rest, symbols | modules


def discover(get, pr, files, patches, nearby, limit, chars, notes, *, allowlist="", read_json=None):
    excerpts, spent = workflows(get, read_json, pr, files, allowlist, limit, chars, notes)
    if spent == limit or size(excerpts) >= chars:
        return excerpts
    sha = pr["head"]["sha"]
    try:
        listing = get(f"/git/trees/{sha}?recursive=1")
        if listing["truncated"] or len(listing["tree"]) > 20_000:
            notes.add("Repository tree truncated")
        changed = {f["filename"] for f in files}
        code = "\n".join(patches + [v for k, v in nearby.items() if k != "base_guidance_excerpt"])
        priority_paths = [f["filename"] for f in sorted(files, key=priority, reverse=True)]
        ranked, symbols = candidates(listing["tree"], changed, code, priority_paths)
    except UNAVAILABLE:
        notes.add("Repository tree unavailable")
        return excerpts
    if len(ranked) > limit - spent:
        notes.add("Related file selection limited")
    for _, path, kind in ranked[: limit - spent]:
        source = read_source(get, path, sha)
        if not source or KEY.search(source) or "\x00" in source:
            notes.add("Related source unavailable")
            continue
        lines = source.splitlines()
        hit = next(
            (n for n, line in enumerate(lines) if any(term in line for term in symbols)), None
        )
        if hit is None and kind == "caller":
            continue
        start = max(0, (hit or 0) - 5)
        if start or len(lines) > 80:
            notes.add("Related files excerpted")
        item = {"path": path, "kind": kind, "start": start + 1, "text": ""}
        remaining = chars - size(excerpts) - size(item) - 2
        cap = min(4_000, remaining, chars // limit - size(item) - 2)
        if cap <= 0:
            notes.add("Related context truncated")
            break
        # Keep complete lines for verifiable source citations.
        for line in lines[start : start + 80]:
            line = redact(line)
            cost = size(line)  # JSON quotes cost as much as the escaped newline.
            if cost > cap:
                notes.add("Related context truncated")
                break
            item["text"] += line + "\n"
            cap -= cost
        item["text"] = item["text"].rstrip("\n")
        if item["text"].strip():
            excerpts.append(item)
    return excerpts
