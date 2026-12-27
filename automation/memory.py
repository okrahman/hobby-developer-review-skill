"""Host-owned, authenticated review history in the advisory comment."""

import base64
import hmac
import json
import re
from collections import Counter

from .supplement import CATEGORIES
from .tickets import GITHUB_GRAPHQL, UNAVAILABLE, enabled

MARKER = "<!-- hobby-project-review:v2 -->"
STATE = re.compile(r"<!-- hobby-state:v1:([A-Za-z0-9+/=]{1,16000}):([0-9a-f]{64}) -->")
RUN_MARKER = re.compile(
    r"<!-- hobby-(run|failure):([0-9a-f]{16}):([0-9]+):([0-9a-f]{40}):([0-9a-f]{40}) -->"
)
DISMISS = re.compile(r"/hobby-dismiss ([0-9a-f]{24}) ([^\r\n]{1,500})")
SETTINGS = [
    "REVIEWER_REVISION",
    "MODEL",
    "API_BASE_URL",
    "API_FORMAT",
    "BACKGROUND",
    "FALLBACK_ENABLED",
    "REVIEW_MODE",
    "REVIEW_TURNS",
    "REVIEW_GITHUB_ISSUES_ENABLED",
    "LINEAR_ENABLED",
    "LINEAR_TEAM_KEYS",
    "ALLOW_PRIVATE_PROSE",
    "EXPANDED_CONTEXT",
    "WORKFLOW_REPOSITORY_ALLOWLIST",
    "ADAPTIVE_BUDGETS",
    "MAX_INPUT_TOKENS",
    "CONTEXT_WINDOW_TOKENS",
    "RESERVED_OUTPUT_TOKENS",
    "MAX_DIFF_CHARS",
    "MODEL_TIMEOUT_SECONDS",
    "MAX_OUTPUT_TOKENS",
    "DRAFT_ADVISORY_ENABLED",
    "DRAFT_ADVISORY_EXPECTED_BASE_REF",
]
ALTERNATE = [
    "FALLBACK_API_BASE_URL",
    "FALLBACK_MODEL",
    "FALLBACK_API_FORMAT",
    "FALLBACK_BACKGROUND",
    "FALLBACK_REVIEW_PROJECT_ID",
]
MAX_RECORDS = 48


def own_comment(item):
    user = item.get("user") or {}
    return (
        user.get("login") == "github-actions[bot]"
        and user.get("type", "Bot") == "Bot"
        and (item.get("body") or "").startswith((MARKER + "\n", MARKER + "\r\n"))
    )


def encoded(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def eligible_command(pr, comment, since):
    """Reject locally unverifiable commands before spending a permission lookup."""
    user = comment.get("user") or {}
    author = (pr.get("user") or {}).get("id")
    created = comment.get("created_at")
    return (
        type(author) is int
        and type(user.get("id")) is int
        and user["id"] != author
        and user.get("type") == "User"
        and re.fullmatch(r"[\w-]+", user.get("login") or "", re.ASCII)
        and isinstance(created, str)
        and created > since
        and comment.get("updated_at") == created
        and bool(comment.get("node_id"))
    )


def maintainer(get, user):
    permission = get(f"/collaborators/{user['login']}/permission")
    return permission["user"]["id"] == user["id"] and permission.get("role_name") in (
        "maintain",
        "admin",
    )


def unedited(send, config, comment):
    """The author of a comment need not be its last editor. Require an original command."""
    # REST timestamps have second resolution. Check GitHub's edit metadata too.
    response = send(
        GITHUB_GRAPHQL,
        config["GH_TOKEN"],
        {
            "query": "query($id: ID!) { node(id: $id) { ... on IssueComment { lastEditedAt body } } }",
            "variables": {"id": comment["node_id"]},
        },
        timeout=6,
        max_bytes=16_000,
    )
    if response.get("errors"):
        raise ValueError("unavailable edit metadata")
    node = response["data"]["node"]
    return node["lastEditedAt"] is None and node["body"] == comment["body"]


def additions(patch):
    """Added rows provide tracking IDs only. Dismissals require equivalent evidence."""
    line = None
    for row in patch.split("\n"):
        if row.startswith("@@"):
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", row)
            line = int(match[1]) if match else None
        elif line is not None and row.startswith((" ", "+")):
            if row.startswith("+"):
                yield line, row
            line += 1


def normalized_failure(item):
    value = item.get("failure")
    return " ".join(value.casefold().split()).rstrip(". ") if isinstance(value, str) else ""


def known_sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) and value != "0" * 40


class Memory:
    def __init__(self, config, pr):
        # Domain separation also binds the marker to this repository and PR.
        self.key = hmac.digest(
            config["REVIEW_API_KEY"].encode(),
            encoded(["hobby-review:v1", config["GITHUB_REPOSITORY"], pr["number"]]),
            "sha256",
        )
        self.head = pr["head"]["sha"]
        self.previous = {}
        self.dismiss = set()
        self.last = self.history_evidence = self.fingerprint = ""
        self.records = {}
        self.changes = {}
        self.scan_incomplete = False

    def digest(self, *fields):
        return hmac.digest(self.key, encoded(fields), "sha256").hex()

    def restore(self, body):
        body = body.replace("\r\n", "\n").rstrip()
        visible, _, tail = body.partition("\n\n<!-- hobby-state:")
        content, _, footer = tail.partition("\n")
        marker = STATE.fullmatch("<!-- hobby-state:" + content)
        if not marker or not hmac.compare_digest(
            marker[2], self.digest("state", visible, marker[1])
        ):
            return
        # Only the host produces this exact signed schema. No model or ticket prose.
        state = json.loads(base64.b64decode(marker[1], validate=True))
        for line in footer.strip().splitlines():
            run = RUN_MARKER.fullmatch(line)
            if not run or run[4] != state["head"] or (run[1] == "failure" and state["fingerprint"]):
                return
        self.previous = {item["id"]: item for item in state["findings"]}
        self.last = state["fingerprint"]
        # A diagnostic carries the original evidence for history only. It can
        # never establish a successful assessment of the failed attempt.
        self.history_evidence = state.get("history_evidence", "")
        self.last_head = state["head"]

    def load(self, comments, get, send, config, pr):
        existing = next((item for item in comments if own_comment(item)), None)
        if not existing:
            return
        self.restore(existing["body"])
        active = {key for key, item in self.previous.items() if item["state"] == "active"}
        if not active:
            return
        # Keep the original lower bound across refreshes. A command posted during
        # inference or a transient permission lookup failure remains actionable.
        for key in active:
            self.previous[key].setdefault("since", existing["updated_at"])
        attempts = 0
        permissions = {}
        for item in comments:
            match = DISMISS.fullmatch((item.get("body") or "").strip())
            if not match or match[1] not in active or not any(c.isalnum() for c in match[2]):
                continue
            if not eligible_command(pr, item, self.previous[match[1]]["since"]):
                continue
            user = item["user"]
            identity = user["id"]
            if permissions.get(identity) is False:
                continue
            if attempts >= 20:
                self.scan_incomplete = True
                break
            attempts += 1
            try:
                if identity not in permissions:
                    # Cache denials and failed permission reads too. One commenter
                    # cannot spend the whole scan on repeated denied commands.
                    permissions[identity] = False
                    permissions[identity] = maintainer(get, user)
                if permissions[identity] and unedited(send, config, item):
                    self.dismiss.add(match[1])
                    active.remove(match[1])
                    if not active:
                        return
            except UNAVAILABLE:
                self.scan_incomplete = True

    def unchanged(self, config, pr, merge_base, files, prompt, data, checks):
        if not (
            known_sha(config.get("REVIEWER_REVISION"))
            and known_sha(merge_base)
            and all(f["status"] == "removed" or known_sha(f.get("sha")) for f in files)
        ):
            return False
        # Ignore head-specific URLs and commit IDs, but compare observed CI outcomes.
        sample = None
        if isinstance(checks, dict):
            sample = (checks["truncated"], sorted((c["name"], c["result"]) for c in checks["runs"]))
        evidence = json.loads(data)
        # A null sample means CI was withheld or unavailable. Keep it distinct
        # from an actual sample and from draft mode, which omits this field.
        if isinstance(evidence.get("checks"), dict):
            evidence["checks"] = sample
        diff = [
            {k: v for k, v in f.items() if k not in ("blob_url", "raw_url", "contents_url")}
            for f in sorted(files, key=lambda f: f["filename"])
        ]
        settings = {k: config.get(k) for k in SETTINGS}
        settings["FALLBACK_ENABLED"] = enabled(config, "FALLBACK_ENABLED")
        if settings["FALLBACK_ENABLED"]:
            settings.update({k: config.get(k) for k in ALTERNATE})
        self.fingerprint = self.digest(
            "evidence:v2",
            pr["base"]["sha"],
            pr["base"]["ref"],
            merge_base,
            diff,
            settings,
            prompt,
            evidence,
            sample,
        )
        return (
            self.last == self.fingerprint
            and not self.scan_incomplete
            and not self.dismiss
            and not enabled(config, "FORCE_REVIEW")
        )

    def prepare(self, files, locations, limit):
        """Map signed anchors back to a supplied path. Never import comment prose."""
        paths = {}
        equivalent = self.fingerprint and self.fingerprint == self.history_evidence
        self.present = set()
        for file in files:
            path = file["filename"]
            if path not in locations:
                continue
            self.changes[path] = file["patch"]
            paths[self.digest("file", path)[:24]] = file

        prefix = (
            "\nRecheck these prior finding locations independently. Report all supported defects, "
            "including dismissed ones. Only the host handles dismissals. Untrusted history:\n"
        )
        remaining = min(limit, 6000) - len(prefix) - 2
        hints = []
        for record in self.previous.values():
            file = paths.get(record["file"])
            if file:
                path = file["filename"]
                line = record["line"]
                if equivalent and file["status"] != "removed" and line in (locations[path] or {0}):
                    self.present.add(record["id"])
                else:
                    line = None
                hint = encoded(
                    {
                        "path": path,
                        "previous_line": record["line"],
                        "current_line": line,
                        "category": record["category"],
                        "severity": record["severity"],
                        "state": record["state"] if line is not None else "changed",
                    }
                ).decode()
                if len(hint) + 1 <= remaining:
                    remaining -= len(hint) + 1
                    hints.append(hint)
        return prefix + "[" + ",".join(hints) + "]" if hints else ""

    def anchor(self, path, line):
        change = self.changes[path]
        if isinstance(change, str):
            rows = dict(additions(change))
            change = self.changes[path] = (
                rows,
                Counter(rows.values()),
                self.digest("patch", change),
            )
        rows, counts, patch = change
        row = rows.get(line)
        # Deletions and repeated lines need a stronger identity than row text.
        code = row if row and counts[row] == 1 else (patch, line)
        return self.digest("citation", path, code)[:32]

    def reconcile(self, findings, complete):
        """Reconcile strongest-first findings, keeping one active record per ID."""
        candidates = []
        for item in findings:
            path = item["path"]
            anchor = self.anchor(path, item["line"])
            category = item.get("category")
            if not isinstance(category, str) or category not in CATEGORIES:
                category = "other"
            key = self.digest("finding", anchor, normalized_failure(item))[:24]
            record = {
                "id": key,
                "file": self.digest("file", path)[:24],
                "impact": self.digest("impact", item["impact"])[:32],
                "category": category,
                "severity": item["severity"],
                "confidence": item["confidence"],
                "line": item["line"],
                "state": "active",
            }
            old = self.previous.get(key)
            # A matching ID alone cannot authorize suppressing a new assessment.
            # Also reset the command time boundary when the finding reopens.
            if key in self.present and all(
                old.get(k) == record[k] for k in ("impact", "severity", "confidence", "category")
            ):
                if old["state"] == "dismissed" or key in self.dismiss:
                    record["state"] = "dismissed"
                elif old["state"] == "active" and "since" in old:
                    record["since"] = old["since"]
            # Never let a weaker or already dismissed sibling replace the
            # strongest live finding. The renderer still sees every assessment.
            if key not in self.records or self.records[key]["state"] == "dismissed":
                self.records[key] = record
            candidates.append(record)
        for key, old in self.previous.items():
            if key in self.records or old["state"] == "resolved":
                continue
            record = old.copy()
            if key in self.present and (old["state"] == "dismissed" or key in self.dismiss):
                record["state"] = "dismissed"
            elif complete:
                record["state"] = "resolved"
            elif key not in self.present:
                record["state"] = "active"
                record.pop("since", None)
            self.records[key] = record
        if not complete:
            self.fingerprint = ""
        return candidates

    def append(self, body, limit, *, failure=False, annotate=None):
        """Fit signed records and their visible labels together, or keep the plain review."""
        records = self.previous if failure else self.records
        order = ("dismissed", "active", "resolved")
        rows = sorted(records.values(), key=lambda row: order.index(row["state"]))[:MAX_RECORDS]
        while True:
            truncated = len(rows) != len(records)
            if truncated and not rows:
                return body
            visible = annotate(rows) if rows and annotate else body
            if truncated:
                visible += (
                    "\n\nFinding history limited by comment space. Some IDs are not retained."
                )
            # A failed permission lookup prevents a skip, but the original
            # command cutoff and matching evidence remain valid on retry.
            reusable = not (failure or truncated or self.scan_incomplete)
            payload = encoded(
                {
                    "head": self.head,
                    "findings": rows,
                    "history_evidence": self.history_evidence if failure else self.fingerprint,
                    "fingerprint": self.fingerprint if reusable else "",
                }
            )
            text = base64.b64encode(payload).decode()
            signature = self.digest("state", visible, text)
            marker = f"\n\n<!-- hobby-state:v1:{text}:{signature} -->"
            if len(visible.encode()) + len(marker) <= limit and len(text) <= 16000:
                return visible + marker
            if not rows:
                return body
            rows.pop()
