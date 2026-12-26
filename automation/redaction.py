"""Evidence filtering. Never return parser errors or partially sanitized YAML."""

import re

PRIVATE = re.compile(
    r"(^|/)(\.env(?:\..*)?|\.ssh|\.aws|\.npmrc|\.netrc|secrets?|credentials?|"
    r"id_rsa|id_ed25519|\.pypirc)([./_-]|$)|"
    r"\.(?:pem|key|p12|pfx|jks|keystore|tfstate|db|sqlite3?|dump|log|csv|jsonl)$",
    re.IGNORECASE,
)
FIELD = (
    r"(?:api[_-]?key|password|passwd|authorization|access[_-]?token|secret|private[_-]?key|token)"
)
ASSIGNMENT = FIELD + r"['\"]?[ \t]*[:=][ \t]*"
CONTINUATION = re.compile(
    rf"(?:{ASSIGNMENT}(?P<block>[|>](?:[1-9][-+]?|[-+][1-9]?)?[ \t]*)?|\bbearer[ \t]*)"
    r"(?:#.*)?$",
    re.IGNORECASE,
)
SENSITIVE = re.compile(
    rf"(?i)lin_api_[a-z0-9_-]{{8,}}|{ASSIGNMENT}(?![ \t\x00])[^\n]+|"
    r"\b(?:gh[pousr]_|github_pat_|sk-|AKIA|xox[baprs]-)[a-z0-9_-]{8,}|"
    r"\bbearer[ \t]+\S+|[\w.+-]{1,96}@[\w.-]{1,255}\.\w+|"
    r"\b\d{3}-\d{2}-\d{4}\b|(?<!\w)\+?\d[\d ().-]{8,}\d(?!\w)|"
    r"[a-z]{1,16}://[^\s/]+:[^\s/]+@[^\s]+"
)
KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def redact(text, *, diff=False, strict=False):
    if KEY.search(text):
        return "[REDACTED]"
    # Track both sides separately so a deletion cannot consume the new value.
    pending = {}
    output = []
    for row in text.split("\n"):
        if diff and row.startswith("@@"):
            pending.clear()
        prefix = row[:1] if diff and row.startswith((" ", "-", "+")) else ""
        value = row[len(prefix) :]
        sides = prefix if prefix in ("+", "-") else "+-"
        indent = len(value) - len(value.lstrip(" \t"))
        hide = False
        if value.strip() and (not diff or prefix):
            comment = value.lstrip().startswith(("#", "//", "/*", "*", "*/"))
            continues = not comment and CONTINUATION.search(value.rstrip())
            for side in sides:
                if side in pending:
                    parent, first = pending[side]
                    if first and indent <= parent and strict:
                        # A fragment alone cannot distinguish a continued credential
                        # from an unrelated statement at the same indentation.
                        raise UncertainRedaction
                    if first or indent > parent:
                        hide = True
                        pending[side] = (parent, False)
                    else:
                        del pending[side]
                if continues and side not in pending:
                    pending[side] = (indent, not continues["block"])
        output.append(prefix + ("[REDACTED]" if hide else SENSITIVE.sub("[REDACTED]", value)))
    return "\n".join(output)


def private_path(path):
    return bool(PRIVATE.search(path) or redact(path) != path)


class UncertainRedaction(ValueError):
    """Masking would obscure potentially unrelated changed code."""

    reason = "uncertain redaction"


class UnsafeSetup(UncertainRedaction):
    reason = "Shared test setup withheld · possible credential or unverifiable source"


class YamlReadLimit(UncertainRedaction):
    reason = "YAML snapshot read limit reached"


class UnsafeYaml(UncertainRedaction):
    """The source cannot be safely mapped back to its original lines."""

    reason = "YAML could not be safely parsed or matched to the patch"


def yaml_tree(source):
    """Keep aliases as opaque source spans. Never expand the referenced subtree."""
    if len(source) > 200_000 or KEY.search(source) or "\x00" in source:
        raise UnsafeYaml
    try:
        import yaml
    except ImportError:
        raise UnsafeYaml from None

    class Alias(yaml.Node):
        id = "alias"

    class Loader(yaml.BaseLoader):
        remaining = 20_000
        depth = 0

        def __init__(self, stream):
            super().__init__(stream)
            self.complete = set()

        def compose_node(self, parent, index):
            if self.remaining <= 0 or self.depth >= 64:
                raise UnsafeYaml
            self.remaining -= 1
            event = self.peek_event()
            if isinstance(event, yaml.AliasEvent):
                if event.anchor not in self.complete:
                    raise UnsafeYaml
                self.get_event()
                return Alias(None, None, event.start_mark, event.end_mark)
            self.depth += 1
            node = super().compose_node(parent, index)
            if event.anchor:
                self.complete.add(event.anchor)
            self.depth -= 1
            return node

    try:
        return yaml.compose(source, Loader=Loader)
    except (yaml.YAMLError, RecursionError, OverflowError, ValueError):
        raise UnsafeYaml from None


SENSITIVE_KEY = re.compile(FIELD + r"$", re.IGNORECASE)


def sensitive_spans(node, protected=False):
    if node is None:
        return
    if node.id == "alias" and protected:
        # Masking the reference alone would leave its definition visible.
        raise UnsafeYaml
    if node.id == "mapping":
        for key, value in node.value:
            if key.id != "scalar" or key.value == "<<":
                raise UnsafeYaml
            sensitive = bool(SENSITIVE_KEY.search(key.value.strip()))
            if sensitive and not protected:
                yield value.start_mark.index, value.end_mark.index
            yield from sensitive_spans(value, protected or sensitive)
    elif node.id == "sequence":
        for child in node.value:
            yield from sensitive_spans(child, protected)


def redact_yaml(source):
    """Replace complete sensitive source spans, keeping every original line break."""
    parts = []
    end = 0
    for start, stop in sensitive_spans(yaml_tree(source)):
        if not end <= start <= stop <= len(source):
            raise UnsafeYaml
        parts.append(source[end:start])
        # NUL cannot occur in YAML input. It keeps the generic assignment
        # matcher from consuming a following flow entry or an empty key's sibling.
        parts.append(re.sub(r"[^\r\n]+", "\x00", source[start:stop]) or "\x00")
        end = stop
    parts.append(source[end:])
    return redact("".join(parts)).replace("\x00", "[REDACTED]")


JS_SETUP = re.compile(
    r"(?:(?:jest|vitest)[.-]?(?:global[.-]?)?setup(?:afterenv)?|setup[.-]?tests?|"
    r"test[.-]?setup|setup|global[.-]?setup)\.[cm]?[jt]sx?",
    re.IGNORECASE,
)


def setup_path(path):
    name = path.rsplit("/", 1)[-1]
    return name == "conftest.py" or bool(JS_SETUP.fullmatch(name))


# Deliberately include comments, substrings in identifiers and setter arguments.
SETUP_CREDENTIAL = re.compile(r"password|passwd|key|token|secret|authorization", re.IGNORECASE)


def safe_source(path, source):
    if not source or KEY.search(source) or "\x00" in source:
        return None
    if setup_path(path) and SETUP_CREDENTIAL.search(source):
        return None
    if not path.lower().endswith((".yaml", ".yml")):
        return redact(source)
    try:
        return redact_yaml(source)
    except UnsafeYaml:
        return None


def yaml_patch(path, raw, read_head, *, modified=False):
    """Reverse the diff against the head so both revisions have scalar boundaries."""
    rows = raw.split("\n")
    head = None
    before, after, positions = [], [], []
    for i, row in enumerate(rows):
        if row.startswith("@@"):
            match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", row)
            if not match:
                raise UnsafeYaml
            old, old_count, new, new_count = match.groups()
            start = int(new) - int(new_count != "0")
            gap = start - len(after)
            if gap < 0 or len(before) + gap != int(old) - int(old_count != "0"):
                raise UnsafeYaml
            if gap:
                if head is None:
                    source = read_head(path) if read_head else ""
                    if not source or len(source) > 200_000:
                        raise UnsafeYaml
                    head = source.split("\n")
                if start > len(head):
                    raise UnsafeYaml
                unchanged = head[len(after) : start]
                before.extend(unchanged)
                after.extend(unchanged)
            # Hunk context suffixes can contain unmasked source.
            rows[i] = match[0]
        elif row.startswith(("+", "-", " ")):
            positions.append((i, len(before), len(after)))
            if row[0] != "+":
                before.append(row[1:])
            if row[0] != "-":
                after.append(row[1:])
        elif row and row != r"\ No newline at end of file":
            raise UnsafeYaml
    # A later, unchanged sensitive field could refer to an anchor in the first hunk.
    if head is None and modified and "&" in raw:
        source = read_head(path) if read_head else ""
        if not source or len(source) > 200_000:
            raise UnsafeYaml
        head = source.split("\n")
    if head is not None:
        if head[: len(after)] != after:
            raise UnsafeYaml
        before.extend(head[len(after) :])
        after = head
    old_safe, new_safe = (redact_yaml("\n".join(lines)).split("\n") for lines in (before, after))
    for i, old, new in positions:
        prefix = rows[i][0]
        if prefix == " " and old_safe[old] != new_safe[new]:
            rows[i] = " [REDACTED]"
        else:
            rows[i] = prefix + (old_safe[old] if prefix == "-" else new_safe[new])
    return "\n".join(rows)


def redact_patch(path, old, raw, read_head=None, *, modified=False):
    if setup_path(path) or setup_path(old):
        if SETUP_CREDENTIAL.search(raw):
            raise UnsafeSetup
        if modified:
            # A credential mention may be outside the patch. Share the bounded
            # snapshot cache with YAML and fail closed on an unavailable file.
            try:
                source = read_head(path) if read_head else ""
            except YamlReadLimit as exc:
                raise UnsafeSetup from exc
            if not source or SETUP_CREDENTIAL.search(source):
                raise UnsafeSetup
    if any(name.lower().endswith((".yml", ".yaml")) for name in (path, old)):
        return yaml_patch(path, raw, read_head, modified=modified)
    return redact(raw, diff=True, strict=True)
