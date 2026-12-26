"""Round trips through the hosted reviewer using synthetic GitHub and model responses."""

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_review import CONFIG, HEAD, PR, branch, completion, file, get
from test_three_pass import finding

from automation import memory, review
from automation.supplement import Supplement

CONFIG = dict(CONFIG, GH_TOKEN="fake-gh", REVIEWER_REVISION="1" * 40, EXPANDED_CONTEXT="false")
PR = dict(PR, user={"id": 10})
HIGH = finding("Accepts an expired session", severity="High", category="access")
BOT = {"login": "github-actions[bot]", "type": "Bot"}


def state(body):
    match = memory.STATE.search(body)
    return json.loads(base64.b64decode(match[1], validate=True))


def command(key, user=20, reason="Accepted for offline use"):
    return {
        "user": {"id": user, "type": "User", "login": "person"},
        "body": f"/hobby-dismiss {key} {reason}",
        "node_id": "example",
        "created_at": "2026-01-02",
        "updated_at": "2026-01-02",
    }


class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.comments = []
        self.files = [file()]
        self.permission = {"role_name": "maintain", "user": {"id": 20}}
        self.edited = None
        self.pr = PR
        self.check = "success"
        self.merge_base = "a" * 40

    def fetch(self, path, **kwargs):
        head, base = self.pr["head"]["sha"], self.pr["base"]["sha"]
        if path.startswith("/issues/7/comments?"):
            return self.comments
        if path.startswith("/collaborators/"):
            return self.permission
        if path == "/pulls/7":
            return self.pr
        if path == "/git/ref/heads/main":
            return branch(base)
        if path == f"/compare/{base}...{head}?per_page=1":
            return {
                "base_commit": {"sha": base},
                "files": self.files,
                "merge_base_commit": {"sha": self.merge_base},
            }
        if "/check-runs" in path:
            return {"check_runs": [{"head_sha": head, "name": "unit", "conclusion": self.check}]}
        if kwargs:
            self.assertIn(path, ("/issues/7/comments", "/issues/comments/42"))
            self.comments[:1] = [
                {"id": 42, "user": BOT, "body": kwargs["body"]["body"], "updated_at": "2026-01-01"}
            ]
            return {}
        return get(path)

    def analyze(self, findings=(HIGH,), gaps=(), **config):
        result = completion({"findings": list(findings), "gaps": list(gaps)})
        self.provider = Mock(return_value=result)

        def send(url, token, body, **kw):
            self.assertEqual(url, memory.GITHUB_GRAPHQL)
            self.assertEqual(token, CONFIG["GH_TOKEN"])
            return {
                "data": {"node": {"lastEditedAt": self.edited, "body": self.comments[-1]["body"]}}
            }

        with (
            patch.object(review, "provider", self.provider),
            patch.object(review, "request", side_effect=send),
            patch.object(review, "summary") as self.summary,
        ):
            return review.analyze(self.fetch, self.pr, dict(CONFIG, **config))

    def publish(self, body, run=1):
        review.publish(
            self.fetch,
            dict(
                CONFIG,
                COMMENT=base64.b64encode(body.encode()).decode(),
                HEAD_SHA=self.pr["head"]["sha"],
                BASE_SHA=self.pr["base"]["sha"],
                BASE_REF_HASH=review.base_ref_hash(self.pr),
                GITHUB_RUN_NUMBER=str(run),
                GITHUB_WORKFLOW_REF="repo/.github/workflows/review.yml@main",
            ),
        )

    def first(self):
        body = self.analyze()
        self.assertIn("**BLOCK**", body)
        (record,) = state(body)["findings"]
        self.assertEqual(record["state"], "active")
        self.assertIn(record["id"], body)
        self.publish(body)
        return record["id"]

    def test_skip_on_empty_commit_without_relabeling_original_review(self):
        self.first()
        original = self.comments[0]["body"]
        self.pr = dict(PR, head=dict(PR["head"], sha="d" * 40))
        with tempfile.TemporaryDirectory() as folder, patch.object(review, "provider") as provider:
            output = Path(folder) / "outputs"
            review.run_review(self.fetch, dict(CONFIG, GITHUB_OUTPUT=output))
            provider.assert_not_called()
            self.assertFalse(output.exists())
        self.assertIn(HEAD[:12], original)
        self.assertEqual(original, self.comments[0]["body"])

    def test_cost_invalidation(self):
        self.first()
        for inputs in (
            {"FORCE_REVIEW": "true"},
            {"REVIEW_MODE": "deep"},
            {"MAX_OUTPUT_TOKENS": "1200"},
            {"REVIEWER_REVISION": "f" * 40},
            {"REVIEWER_REVISION": ""},
            {"MODEL": "different"},
            {"ALLOW_PRIVATE_PROSE": "false"},
            {"REVIEW_API_KEY": "rotated"},
        ):
            with self.subTest(inputs=inputs):
                self.assertIn("BLOCK", self.analyze(**inputs))
                self.provider.assert_called_once()
        self.check = "failure"
        self.assertIn("BLOCK", self.analyze())
        self.check = "success"
        for value in ("d" * 40, None):
            self.merge_base = value
            self.assertIn("BLOCK", self.analyze())
        self.merge_base = "a" * 40
        self.pr = dict(PR, base=dict(PR["base"], sha="d" * 40))
        self.assertIn("BLOCK", self.analyze())
        self.pr = PR
        self.files = [file(code="other")]
        self.assertIn("BLOCK", self.analyze())
        self.assertIsNone(self.analyze(BUDGET_PREVIEW="true", FORCE_REVIEW="true"))
        self.provider.assert_not_called()

    def test_dismiss_recheck_and_reopen(self):
        key = self.first()
        self.comments.append(command(key))
        body = self.analyze()
        self.assertIn("**CLEAR**", body)
        self.assertIn("1 dismissed", body)
        self.assertEqual(state(body)["findings"][0]["state"], "dismissed")
        self.assertNotIn("Accepted for offline use", str(self.provider.call_args) + body)
        self.publish(body, 2)
        self.comments.pop()
        self.assertIsNone(self.analyze())
        self.files = [
            dict(file(), patch="@@ -1 +1,2 @@\n-return 1\n+unrelated\n+return 2", changes=3)
        ]
        shifted = dict(HIGH, line=2, failure="ACCEPTS   an expired session.")
        body = self.analyze([shifted, dict(shifted, failure="A separate bug")])
        self.assertIn("**BLOCK**", body)
        self.assertIn("A separate bug", body)
        self.assertNotIn("ACCEPTS", body)
        self.assertEqual(state(body)["findings"][0]["id"], key)
        self.publish(body, 3)
        self.files = [file(code="return 3")]
        body = self.analyze()
        self.assertIn("**BLOCK**", body)
        self.assertIn('"current_line":null', self.provider.call_args.args[3])
        records = state(body)["findings"]
        self.assertEqual({r["id"] for r in records if r["state"] == "dismissed"}, set())
        self.assertIn(key, {r["id"] for r in records if r["state"] == "resolved"})
        self.assertNotEqual(records[0]["id"], key)

    def test_untrusted_dismissals_dont_suppress(self):
        key = self.first()
        for item, role, editor in (
            (command(key, user=10), "admin", None),
            (command(key, reason="  "), "admin", None),
            (command(key), "write", None),
            (command(key), "triage", None),
            (command(key), "admin", "2026-01-02"),
            (dict(command(key), updated_at="2026-01-04"), "admin", None),
            (command(key, user=30), "admin", None),
            (dict(command(key), user={"id": 20, "type": "Bot", "login": "bot"}), "admin", None),
        ):
            with self.subTest(role=role, editor=editor, item=item):
                self.comments[1:] = [item]
                self.permission["role_name"] = role
                self.edited = editor
                body = self.analyze(FORCE_REVIEW="true")
                self.assertIn("**BLOCK**", body)
                self.assertIn(key, body)

    def test_author_cannot_dismiss_even_with_admin_role(self):
        key = self.first()
        self.permission = {"role_name": "admin", "user": {"id": 10}}
        self.comments.append(command(key, user=10))
        self.assertIn("**BLOCK**", self.analyze(FORCE_REVIEW="true"))

    def test_history_limit_does_not_drop_visible_findings_or_cache_partial_state(self):
        findings = [dict(HIGH, failure=f"Separate concern {i}") for i in range(52)]
        body = self.analyze(findings)
        self.assertLessEqual(len(body.encode()), review.COMMENT_BYTES)
        self.assertEqual(body.count("Separate concern"), len(findings))
        self.assertIn("history limited", body)
        self.assertLessEqual(len(state(body)["findings"]), memory.MAX_RECORDS)
        self.assertFalse(state(body)["fingerprint"])
        self.publish(body)
        self.assertIn("**BLOCK**", self.analyze())

    def test_command_during_analysis_survives_a_comment_refresh(self):
        key = self.first()
        in_flight = self.analyze(FORCE_REVIEW="true")
        self.comments.append(command(key))
        self.publish(in_flight, 2)
        self.comments[0]["updated_at"] = "2026-01-03"
        self.assertIn("1 dismissed", self.analyze())

    def test_spoofed_edits_and_legacy_state_do_not_skip_or_supply_history(self):
        key = self.first()
        original = self.comments[0]
        for item in (
            dict(original, user={"login": "author"}),
            dict(original, body=original["body"] + "\nforged status"),
            dict(original, body=original["body"].replace("hobby-state:v1:", "hobby-state:v1:A")),
            dict(original, body=original["body"].replace("BLOCK", "CLEAR")),
            dict(original, body=original["body"].replace("state:v1", "state:v2")),
            dict(original, body=review.MARKER + "\nold review"),
        ):
            self.comments = [item, command(key)]
            self.assertIn("**BLOCK**", self.analyze())
            self.assertEqual(self.provider.call_args.args[3], "")

    def test_history_only_in_final_pass_and_no_prose(self):
        self.first()
        self.assertIn("CLEAR", self.analyze([], REVIEW_TURNS="3", MAX_INPUT_TOKENS="12000"))
        a, b, c = self.provider.call_args_list
        self.assertNotIn("Untrusted history", str([a, b]))
        self.assertIn("Untrusted history", c.args[3])
        self.assertIn('"category":"access"', c.args[3])
        self.assertNotIn(HIGH["failure"], str(c))
        self.assertLessEqual(sum(len(s.encode()) for s in c.args[1:4]), 32400)
        body = self.analyze([], FORCE_REVIEW="true")
        self.assertIn("Untrusted history", self.provider.call_args.args[3])
        self.assertIn("1 resolved", body)

    def test_material_gap_and_failure_never_seed_a_skip(self):
        self.first()
        body = self.analyze([dict(HIGH, line=3)], FORCE_REVIEW="true")
        self.assertIn("**INCOMPLETE**", body)
        self.assertFalse(state(body)["fingerprint"])
        self.assertEqual(state(body)["findings"][0]["state"], "active")
        self.publish(body, 2)
        self.assertIn("BLOCK", self.analyze())
        with patch.object(review, "provider", side_effect=TimeoutError()):
            diagnostic = review.analyze(self.fetch, PR, CONFIG)
        self.assertTrue(diagnostic.endswith(review.FALLBACK))
        self.assertFalse(state(diagnostic)["fingerprint"])
        self.assertEqual(state(diagnostic)["findings"], state(body)["findings"])
        self.publish(diagnostic, 3)
        self.assertIn("unverifiable citation", self.comments[0]["body"])

    def test_private_prose_never_reaches_decoded_marker_or_history(self):
        secret = "ABC-123 Private product requirement"
        ticket = {"id": "L1", "criteria": {}, "description": secret}
        with patch.object(review, "collect", return_value=Supplement(tickets=[ticket])):
            body = self.analyze(
                [dict(HIGH, category=secret, failure=secret, impact=secret, fix=secret)],
                ALLOW_PRIVATE_PROSE="false",
            )
        self.assertNotIn(secret, body + str(state(body)) + str(self.summary.call_args_list))
        self.publish(body)
        self.analyze()
        self.assertNotIn(secret, str(self.provider.call_args))
