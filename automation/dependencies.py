"""One-hop import resolution against eligible blobs in the reviewed head tree."""

import ast
import posixpath
import re
import warnings
from collections import defaultdict
from itertools import islice
from pathlib import PurePosixPath

JS = (".ts", ".tsx", ".js", ".jsx")
IMPORT = re.compile(
    r"""^[ \t]*import\s+(?:type\s+)?(\{[^{};]{1,500}\}|\w+)\s+from\s+['"](\.{1,2}/[\w./-]+)['"]""",
    re.M,
)
DECLARATION = re.compile(
    r"^[ \t]*export\s+(?:(default)\s+)?(?:async\s+)?(?:function|class|const|let|interface|type)\s+(\w+)"
)


def python_body(source):
    if len(source) > 200_000:
        return []
    try:
        # Parser warnings can contain lines of untrusted source.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(source).body
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return []


def python_imports(path, source, changed):
    body = python_body(source)
    uses = {}
    attrs = defaultdict(dict)
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for part in ast.walk(node):
            if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load):
                uses.setdefault(part.id, part.lineno)
                if part.lineno in changed:
                    uses[part.id] = part.lineno
            elif isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name):
                attrs[part.value.id].setdefault(part.attr, part.lineno)
                if part.lineno in changed:
                    attrs[part.value.id][part.attr] = part.lineno
    for node in body:
        if not isinstance(node, (ast.ImportFrom, ast.Import)):
            continue
        module = ""
        if isinstance(node, ast.ImportFrom):
            if node.level > len(path.parts):
                continue
            base = path.parts[: -node.level] if node.level else ()
            module = "/".join((*base, (node.module or "").replace(".", "/"))).rstrip("/")
        for name in node.names:
            alias = name.asname or name.name
            if module and alias in uses:
                yield uses[alias], module, name.name
            for attr, line in attrs.get(alias, {}).items():
                yield line, posixpath.join(module, name.name.replace(".", "/")), attr


def js_imports(path, source, changed):
    # Index changed occurrences once. An import's own binding is not a use.
    changed_uses = {}
    offset = 0
    for line, text in enumerate(source.split("\n"), 1):
        if line in changed:
            for word in re.finditer(r"\w+", text):
                changed_uses[word.group()] = (offset + word.start(), line)
        offset += len(text) + 1

    for match in islice(IMPORT.finditer(source), 32):
        names, ref = match.groups()
        module = posixpath.normpath(posixpath.join(str(path.parent), ref))
        if module.startswith("../"):
            continue
        for part in names.strip("{}").split(",")[:32]:
            name = re.fullmatch(r"(\w+)(?:\s+as\s+(\w+))?", part.strip())
            if not name:
                continue
            local = name[2] or name[1]
            position, line = changed_uses.get(local, (-1, None))
            if position < match.end():
                use = re.compile(r"\b" + re.escape(local) + r"\b").search(source, match.end())
                if not use:
                    continue
                line = source.count("\n", 0, use.start()) + 1
            yield line, module, name[1] if names.startswith("{") else "default"


def references(sources, head_paths, *, ambiguous=None):
    """Rank imports used in changed regions first. Never guess among multiple matches."""
    hits = []
    for order, (filename, (source, changed)) in enumerate(sources.items()):
        path = PurePosixPath(filename)
        if path.suffix == ".py":
            imports = python_imports(path, source, changed)
            suffixes = (".py", "/__init__.py")
        elif path.suffix in JS:
            imports = js_imports(path, source, changed)
            suffixes = (*JS, *("/index" + ext for ext in JS))
        else:
            continue
        for line, base, name in islice(imports, 64):
            candidates = (
                [base]
                if path.suffix in JS and base.endswith(JS)
                else [base + ext for ext in suffixes]
            )
            matches = [target for target in candidates if target in head_paths]
            if len(matches) > 1 and ambiguous is not None:
                ambiguous.update(matches)
            if len(matches) == 1:
                hits.append((line not in changed, order, line, matches[0], name))
    result = {}
    for _, _, _, target, name in sorted(hits):
        result.setdefault(target, {}).setdefault(name, None)
    return result


def definitions(path, source, names):
    """Return unique declaration spans, never source text or parser diagnostics."""
    found = {}
    if path.endswith(".py"):
        for node in python_body(source):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found.setdefault(node.name, []).append((node.lineno - 1, node.end_lineno))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        found.setdefault(target.id, []).append((node.lineno - 1, node.end_lineno))
    else:
        for start, line in enumerate(source.splitlines()):
            if match := DECLARATION.match(line):
                key = "default" if match[1] else match[2]
                found.setdefault(key, []).append((start, start + 50))
    return [found[name][0] for name in names if len(found.get(name, ())) == 1]
