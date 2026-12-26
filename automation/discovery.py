"""Best-effort static discovery from a single head tree and a few candidate files."""

import re
from pathlib import PurePosixPath

from .context import priority, read_source
from .dependencies import definitions, references
from .redaction import private_path, safe_source
from .tickets import UNAVAILABLE, size
from .workflows import workflows

SOURCE = {".py", ".js", ".ts", ".jsx", ".tsx", ".rs", ".go", ".java", ".kt", ".rb", ".cs", ".php"}
SYMBOL = re.compile(r"\b(?:def|class|function|func|fn|interface|const|type)\s+([a-zA-Z_]\w*)")
IMPORT = re.compile(r"""\b(?:from|import|use|require)\s*[( ]*['"]?([\w./:-]+)""")
TEST = re.compile(
    r"(^|/)(?:tests?|__tests__|specs?|integration|test_[^/]*)\b|(?:[._](?:spec|test)|Test)\.|_test\.py$",
    re.I,
)
JS_SETUP = re.compile(
    r"(?:(?:jest|vitest)[.-]?(?:global[.-]?)?setup(?:afterenv)?|setup[.-]?tests?|"
    r"test[.-]?setup|setup|global[.-]?setup)\.[cm]?[jt]sx?",
    re.I,
)
SKIP = re.compile(
    r"(^|/)(?:node_modules|vendor|dist|build|generated|coverage|\.git)(?:/|$)|\.min\."
)


def eligible(entry, changed):
    path = entry["path"]
    return (
        entry["type"] == "blob"
        and entry["mode"] in ("100644", "100755")
        and path not in changed
        and 0 < entry["size"] <= 200_000
        and len(path) <= 300
        and path.isprintable()
        and not SKIP.search(path)
        and not private_path(path)
    )


def shared_setup(allowed, changed):
    """Prefer the nearest applicable fixtures, including conventional JS test roots."""
    python, javascript = set(), set()
    for path in changed:
        file = PurePosixPath(path)
        if not (TEST.search(path) or file.name == "conftest.py" or JS_SETUP.fullmatch(file.name)):
            continue
        if file.suffix == ".py":
            python.update(file.parents)
        elif re.fullmatch(r"\.[cm]?[jt]sx?", file.suffix):
            javascript.update(file.parents)
    if not (python or javascript):
        return []
    matches = []
    for path in allowed:
        file = PurePosixPath(path)
        parent = file.parent
        if file.name == "conftest.py" and parent in python:
            matches.append(path)
        elif javascript and JS_SETUP.fullmatch(file.name):
            if parent in javascript or (
                parent.name in ("test", "tests", "__tests__", "src", "spec")
                and parent.parent in javascript
            ):
                matches.append(path)
    return sorted(matches, key=lambda path: (-path.count("/"), path))


def candidates(allowed, changed, code, priority_paths):
    modules = {PurePosixPath(path).stem.lower() for path in priority_paths[:32]}
    imports = {re.split(r"[./:]", item)[-1].lower() for item in IMPORT.findall(code)[:32]}
    imports.discard("")
    symbols = set(SYMBOL.findall(code)[:32])
    parents = {str(PurePosixPath(path).parent) for path in changed}
    terms = modules | imports | {s.lower() for s in symbols}
    ranked = []
    for path in allowed:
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
            if any(stem in (f"test_{mod}", f"{mod}.test", f"{mod}.spec") for mod in modules):
                score = 12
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


def discover(
    get,
    pr,
    files,
    patches,
    nearby,
    limit,
    chars,
    notes,
    *,
    allowlist="",
    read_json=None,
    sources=None,
    caps=(8, 4),
    stats=None,
):
    if stats is None:
        stats = {}
    sha = pr["head"]["sha"]
    try:
        listing = get(f"/git/trees/{sha}?recursive=1")
        truncated = listing["truncated"] or len(listing["tree"]) > 20_000
        if truncated:
            notes.add("Repository tree truncated")
        changed = {f["filename"] for f in files}
        code = "\n".join(patches + [v for k, v in nearby.items() if k != "base_guidance_excerpt"])
        priority_paths = [f["filename"] for f in sorted(files, key=priority, reverse=True)]
        # Filtering before resolution can make an ambiguous target look unique.
        tree = listing["tree"][:20_000]
        ambiguous = set()
        resolved = (
            {}
            if truncated
            else references(sources or {}, {entry["path"] for entry in tree}, ambiguous=ambiguous)
        )
        allowed = {entry["path"] for entry in tree if eligible(entry, changed)}
        direct = {path: names for path, names in resolved.items() if path in allowed}
        if ambiguous:
            notes.add("Ambiguous dependency skipped")
        stats["resolved"] = len(direct)
        ranked, symbols = candidates(allowed - ambiguous, changed, code, priority_paths)
    except UNAVAILABLE:
        notes.add("Repository tree unavailable")
        excerpts, stats["reads"] = workflows(
            get, read_json, pr, files, allowlist, limit, chars, notes
        )
        return excerpts
    setup = shared_setup(allowed, changed)
    excerpts = []
    stats["reads"] = 0
    # One request per path. A single file may provide several disjoint definitions.
    queue = [(path, "test") for path in setup]
    # Resolve workflows after setup so even a busy workflow cannot exhaust the
    # read window or serialized evidence allowance before the fixtures.
    queue.append((None, "workflow"))
    fixtures = set(setup)
    queue.extend(
        (path, "test" if TEST.search(path) else "dependency")
        for path in direct
        if path not in fixtures
    )
    queue.extend(
        (path, kind)
        for _, path, kind in ranked
        if path not in direct
        and path not in fixtures
        and PurePosixPath(path).name != "conftest.py"
        and not JS_SETUP.fullmatch(PurePosixPath(path).name)
    )
    remaining = dict(source=caps[0], test=caps[1])
    for path, kind in queue:
        if kind == "workflow":
            results, spent = workflows(
                get,
                read_json,
                pr,
                files,
                allowlist,
                limit - stats["reads"],
                chars - size(excerpts) if excerpts else chars,
                notes,
            )
            stats["reads"] += spent
            excerpts.extend(results)
            continue
        group = "test" if kind == "test" else "source"
        if kind != "doc" and not remaining[group]:
            notes.add("Related file selection limited")
            continue
        if stats["reads"] >= limit:
            notes.add("Related file selection limited")
            break
        if size(excerpts) >= chars - 2:
            notes.add("Related context truncated")
            break
        stats["reads"] += 1
        source = read_source(get, path, sha)
        fixture = path in fixtures
        safe = safe_source(path, source, setup=fixture) if len(source) <= 200_000 else None
        if not safe:
            notes.add("Related source unavailable")
            continue
        lines = safe.splitlines()
        spans = [(0, 100)] if fixture else []
        if path in direct and not fixture:
            spans = definitions(path, source, direct[path])
        exact = bool(spans) and not fixture
        if path in direct and not spans:
            # Reuse this read. A mention can provide context but cannot establish a definition.
            notes.add("Referenced definition unavailable")
            names = direct[path]
            hit = next(
                (
                    n
                    for n, row in enumerate(lines)
                    if any(word in names for word in re.findall(r"\w+", row))
                ),
                None,
            )
            if hit is not None:
                spans = [(hit, hit + 50)]
        if not spans:
            hit = next(
                (n for n, line in enumerate(lines) if any(term in line for term in symbols)), None
            )
            if hit is None and kind == "caller":
                continue
            start = max(0, (hit or 0) - 5)
            spans = [(start, start + 80)]
        used = set()
        # Share scarce slots across modules when multiple targets are available.
        if len(direct) > 1 and len(spans) > 2:
            notes.add("Related file selection limited")
            spans = spans[:2]
        for start, end in spans:
            if start in used or (kind != "doc" and not remaining[group]):
                continue
            stop = min(end, start + 100, len(lines))
            item = {"path": path, "kind": kind, "start": start + 1, "text": ""}
            if fixture:
                item["setup"] = True
            if exact:
                item["direct"] = True
            cap = min(6500 if exact else 4000, chars - size(excerpts) - size(item) - 2)
            # Spend space on the requested declaration first. Spare space can
            # include adjacent helpers without following another import.
            for n in range(start, stop):
                cost = size(lines[n])
                if n in used or cost > cap:
                    notes.add("Related context truncated")
                    stop = n
                    break
                cap -= cost
            if stop <= start:
                continue
            if path in direct and path.endswith(".py"):
                for n in range(start - 1, max(-1, start - 31), -1):
                    cost = size(lines[n])
                    if n in used or cost > cap:
                        break
                    cap -= cost
                    start = n
            item["start"] = start + 1
            item["text"] = "\n".join(lines[start:stop]).rstrip("\n")
            if item["text"].strip():
                used.update(range(start, stop))
                if start or stop < len(lines):
                    notes.add("Related files excerpted")
                excerpts.append(item)
                if kind != "doc":
                    remaining[group] -= 1
    return excerpts
