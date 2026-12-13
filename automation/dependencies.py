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


def module_uses(body):
    """Collect bindings for a whole scope before attributing any load to an import."""
    scopes = [(body, set(), set(), True)]
    while scopes:
        pending, inherited, bound, module = scopes.pop()
        pending = list(pending)
        loads, nested = [], []
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                if not isinstance(node, ast.Lambda):
                    bound.add(node.name)
                    pending.extend(node.decorator_list)
                # Defaults are evaluated in the enclosing scope.
                args = node.args
                pending.extend(args.defaults)
                pending.extend(value for value in args.kw_defaults if value is not None)
                params = {arg.arg for arg in ast.iter_child_nodes(args) if isinstance(arg, ast.arg)}
                nested.append(([node.body] if isinstance(node, ast.Lambda) else node.body, params))
                continue
            if isinstance(node, ast.ClassDef):
                bound.add(node.name)
                pending.extend(node.decorator_list + node.bases + node.keywords)
                nested.append((node.body, set()))
                continue
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                # Only the outermost iterable is evaluated outside the comprehension.
                pending.append(node.generators[0].iter)
                inner = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
                for index, generator in enumerate(node.generators):
                    inner.extend([generator.target, *generator.ifs])
                    if index:
                        inner.append(generator.iter)
                nested.append((inner, set()))
                continue
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if not module:
                    bound.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
                continue
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load):
                    loads.append((node.id, node))
                else:
                    bound.add(node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                loads.append((node.value.id, node))
            elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                bound.add(node.name)
            pending.extend(ast.iter_child_nodes(node))
        hidden = inherited | bound if bound else inherited
        for name, node in loads:
            if name not in hidden:
                yield name, node
        scopes.extend((children, hidden, params, False) for children, params in nested)


def python_imports(path, source, changed):
    body = python_body(source)
    uses = {}
    attrs = defaultdict(dict)
    for name, part in module_uses(body):
        table, key = (attrs[name], part.attr) if isinstance(part, ast.Attribute) else (uses, name)
        prior = table.get(key)
        if prior is None or (part.lineno not in changed, part.lineno) < (
            prior not in changed,
            prior,
        ):
            table[key] = part.lineno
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


def js_code_lines(source):
    """Mask comments and strings without changing offsets. Decline uncertain input."""
    if len(source) > 200_000:
        return []
    state = None
    masked = list(source)
    i = 0
    while i < len(source):
        ch = source[i]
        pair = source[i : i + 2]
        if ch in "\r\n\u2028\u2029":
            if state == "//":
                state = None
            elif state in ("'", '"'):
                return []
            i += 1
            continue
        if state is None:
            if pair in ("//", "/*"):
                state = pair
                masked[i : i + 2] = "  "
                i += 2
                continue
            if ch in ("'", '"', "`"):
                state = ch
            elif ch == "/":
                # Division and regular expressions need more grammar to distinguish.
                return []
            else:
                i += 1
                continue
        elif state == "/*":
            if pair == "*/":
                state = None
                masked[i : i + 2] = "  "
                i += 2
                continue
        elif state != "//":
            if ch == "\\":
                masked[i] = " "
                i += 1
                if i < len(source):
                    if source.startswith("\r\n", i):
                        i += 1
                    elif source[i] not in "\r\n":
                        masked[i] = " "
                i += 1
                continue
            if state == "`" and pair == "${":
                return []
            if ch == state:
                state = None
        masked[i] = " "
        i += 1
    return "".join(masked).splitlines() if state in (None, "//") else []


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
        for start, line in enumerate(js_code_lines(source)):
            if match := DECLARATION.match(line):
                key = "default" if match[1] else match[2]
                found.setdefault(key, []).append((start, start + 50))
    return [found[name][0] for name in names if len(found.get(name, ())) == 1]
