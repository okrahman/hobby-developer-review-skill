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


def authorized(get, send, config, pr, comment):
    """The author of a comment need not be its last editor. Require an original command."""
    user = comment["user"]
    author = pr["user"]["id"]
    if (
        type(author) is not int
        or type(user["id"]) is not int
        or user["id"] == author
        or user["type"] != "User"
        or not re.fullmatch(r"[\w-]+", user["login"], re.ASCII)
        or comment["updated_at"] != comment["created_at"]
    ):
        return False
    permission = get(f"/collaborators/{user['login']}/permission")
    if permission["user"]["id"] != user["id"] or permission.get("role_name") not in (
        "maintain",
        "admin",
    ):
        return False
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
    node = response["data"]["node"]
    return (
        not response.get("errors")
        and node["lastEditedAt"] is None
        and node["body"] == comment["body"]
    )


def additions(patch):
    line = None
    for row in patch.split("\n"):
        if row.startswith("@@"):
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", row)
            line = int(match[1]) if match else None
        elif line is not None and row.startswith((" ", "+")):
            if row.startswith("+"):
                yield line, row
            line += 1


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
        self.last = self.fingerprint = ""
        self.records = {}
        self.changes = {}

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
        for item in comments:
            match = DISMISS.fullmatch((item.get("body") or "").strip())
            if not match or match[1] not in active or not any(c.isalnum() for c in match[2]):
                continue
            # Old commands must not automatically dismiss a later reintroduction.
            if item.get("created_at", "") <= self.previous[match[1]]["since"]:
                continue
            if attempts >= 20:
                break
            attempts += 1
            try:
                if authorized(get, send, config, pr, item):
                    self.dismiss.add(match[1])
            except UNAVAILABLE:
                continue

    def unchanged(self, config, pr, merge_base, files, prompt, data, checks):
        # Ignore head-specific URLs and commit IDs, but compare observed CI outcomes.
        sample = None
        if isinstance(checks, dict):
            sample = (checks["truncated"], sorted((c["name"], c["result"]) for c in checks["runs"]))
        evidence = json.loads(data)
        evidence.pop("checks", None)
        diff = [
            {
                k: f.get(k)
                for k in ("filename", "previous_filename", "status", "sha", "changes", "patch")
            }
            for f in sorted(files, key=lambda f: f["filename"])
        ]
        self.fingerprint = self.digest(
            "evidence",
            pr["base"]["sha"],
            pr["base"]["ref"],
            merge_base,
            diff,
            {k: config.get(k) for k in SETTINGS},
            prompt,
            evidence,
            sample,
        )
        return (
            re.fullmatch("[0-9a-f]{40}", config.get("REVIEWER_REVISION") or "")
            and re.fullmatch("[0-9a-f]{40}", merge_base or "")
            and self.last == self.fingerprint
            and not self.dismiss
            and not enabled(config, "FORCE_REVIEW")
        )

    def prepare(self, files, locations, limit):
        """Map signed anchors back to a supplied path. Never import comment prose."""
        paths = {}
        prior = {item["file"] for item in self.previous.values()}
        self.present = {}
        tracked = {item["anchor"] for item in self.previous.values()}
        for file in files:
            path = file["filename"]
            if path not in locations:
                continue
            self.changes[path] = file["patch"]
            identity = self.digest("file", path)[:24]
            if identity in prior:
                paths[identity] = path
                for line in locations[path] or {0}:
                    anchor = self.anchor(path, line)
                    if anchor in tracked:
                        self.present[anchor] = line

        prefix = (
            "\nRecheck these prior finding locations independently. Report all supported defects, "
            "including dismissed ones. Only the host handles dismissals. Untrusted history:\n"
        )
        remaining = min(limit, 6000) - len(prefix) - 2
        hints = []
        for record in self.previous.values():
            path = paths.get(record["file"])
            if path:
                line = self.present.get(record["anchor"])
                hint = encoded(
                    {
                        "path": path,
                        "previous_line": record["line"],
                        "current_line": line,
                        "category": record["category"],
                        "severity": record["severity"],
                        "state": record["state"],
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
        """Keep separate failures at the same citation independently dismissible."""
        candidates = []
        for item in findings:
            path = item["path"]
            anchor = self.anchor(path, item["line"])
            category = item.get("category")
            if not isinstance(category, str) or category not in CATEGORIES:
                category = "other"
            failure = " ".join(item["failure"].casefold().split()).rstrip(".")
            if not failure:
                raise ValueError("missing failure")
            key = self.digest("finding", anchor, failure)[:24]
            record = {
                "id": key,
                "file": self.digest("file", path)[:24],
                "anchor": anchor,
                "category": category,
                "severity": item["severity"],
                "line": item["line"],
                "state": "active",
            }
            old = self.previous.get(key)
            if old and (old["state"] == "dismissed" or key in self.dismiss):
                record["state"] = "dismissed"
            elif old and old["state"] == "active" and "since" in old:
                record["since"] = old["since"]
            self.records[key] = record
            candidates.append(record)
        for key, old in self.previous.items():
            if key in self.records or old["state"] == "resolved":
                continue
            record = old.copy()
            if old["anchor"] in self.present and (
                old["state"] == "dismissed" or key in self.dismiss
            ):
                record["state"] = "dismissed"
            elif complete:
                record["state"] = "resolved"
            self.records[key] = record
        if not complete:
            self.fingerprint = ""
        return candidates

    def append(self, body, limit, *, failure=False):
        records = self.previous if failure else self.records
        order = ("dismissed", "active", "resolved")
        rows = sorted(records.values(), key=lambda row: order.index(row["state"]))[:MAX_RECORDS]
        while True:
            truncated = len(rows) != len(records)
            notice = "\n\nFinding history limited by comment space. Some IDs are not retained."
            visible = body + notice if truncated else body
            payload = encoded(
                {
                    "head": self.head,
                    "findings": rows,
                    "fingerprint": "" if failure or truncated else self.fingerprint,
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
