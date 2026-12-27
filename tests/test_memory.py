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
        self.files = [dict(file(), sha="1" * 40)]
        self.permission = {"role_name": "maintain", "user": {"id": 20}}
        self.edited = None
        self.pr = PR
        self.check = "success"
        self.check_link = {}
        self.merge_base = "a" * 40
        self.permission_reads = 0

    def fetch(self, path, **kwargs):
        head, base = self.pr["head"]["sha"], self.pr["base"]["sha"]
        if path.startswith("/issues/7/comments?"):
            start = (int(path.rsplit("=", 1)[1]) - 1) * 100
            return self.comments[start : start + 100]
        if path.startswith("/collaborators/"):
            self.permission_reads += 1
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
            return {
                "check_runs": [
                    {"head_sha": head, "name": "unit", "conclusion": self.check, **self.check_link}
                ]
            }
        if kwargs:
            self.assertIn(path, ("/issues/7/comments", "/issues/comments/42"))
            self.comments[:1] = [
                {"id": 42, "user": BOT, "body": kwargs["body"]["body"], "updated_at": "2026-01-01"}
            ]
            return {}
        return get(path)

    def analyze(self, findings=(HIGH,), gaps=(), assessments=(), **config):
        result = completion(
            {"findings": list(findings), "gaps": list(gaps), "assessments": list(assessments)}
        )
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

    def test_inactive_fallback_keeps_dismissal_and_active_changes_invalidate(self):
        self.comments.append(command(self.first()))
        self.publish(self.analyze(), 2)
        self.comments.pop()
        alternate = {
            "FALLBACK_MODEL": "other",
            "FALLBACK_API_FORMAT": "responses",
            "FALLBACK_API_BASE_URL": "https://alternate.example/v1",
            "FALLBACK_BACKGROUND": "true",
            "FALLBACK_REVIEW_API_KEY": "alternate",
        }
        self.assertIsNone(self.analyze(**alternate))
        self.provider.assert_not_called()
        self.assertIn("1 dismissed", self.analyze(FORCE_REVIEW="true", **alternate))
        alternate["FALLBACK_ENABLED"] = "true"
        changed = self.analyze(**alternate)
        self.assertIn("**BLOCK**", changed)
        self.publish(changed, 3)
        self.assertIsNone(self.analyze(**alternate))
        self.assertIn("**BLOCK**", self.analyze(**dict(alternate, FALLBACK_MODEL="new")))

    def test_reused_synthesis_job_preserves_published_block(self):
        from test_providers import completed

        self.first()
        previous = self.comments[0]["body"]
        cfg = dict(CONFIG, REVIEW_TURNS="3", API_FORMAT="responses", BACKGROUND="true")
        replies = [completed("a"), completed("b", {"findings": [HIGH], "gaps": []}), completed("a")]
        with patch.object(review, "request", side_effect=replies) as send:
            body = review.analyze(self.fetch, self.pr, cfg)
        self.assertEqual(send.call_count, 3)
        self.assertIn(HIGH["failure"], str(send.call_args.args[2]))
        self.publish(body, 2)
        self.assertEqual(self.comments[0]["body"], previous)
        self.assertTrue(body.endswith(review.FALLBACK))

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
            dict(
                file(),
                sha="2" * 40,
                patch="@@ -1 +1,2 @@\n-return 1\n+unrelated\n+return 2",
                changes=3,
            )
        ]
        shifted = dict(HIGH, line=2, failure="ACCEPTS   an expired session.")
        body = self.analyze([shifted, dict(shifted, failure="A separate bug")])
        self.assertIn("**BLOCK**", body)
        self.assertIn("A separate bug", body)
        self.assertIn("ACCEPTS", body)
        self.assertEqual(state(body)["findings"][0]["id"], key)
        self.assertEqual(state(body)["findings"][0]["state"], "active")
        self.publish(body, 3)
        self.files = [dict(file(code="return 3"), sha="3" * 40)]
        body = self.analyze()
        self.assertIn("**BLOCK**", body)
        self.assertIn('"current_line":null', self.provider.call_args.args[3])
        records = state(body)["findings"]
        self.assertEqual({r["id"] for r in records if r["state"] == "dismissed"}, set())
        self.assertIn(key, {r["id"] for r in records if r["state"] == "resolved"})
        self.assertNotEqual(records[0]["id"], key)

    def test_changed_recipient_reopens_dismissal_on_all_pass_counts(self):
        def module(recipient, blob):
            self.files = [
                dict(
                    file(),
                    status="added",
                    changes=2,
                    sha=blob,
                    patch=f'@@ -0,0 +1,2 @@\n+recipient = "{recipient}"\n+send_report(recipient, redact=False)',
                )
            ]

        module("internal_audit", "1" * 40)
        item = dict(HIGH, line=2, failure="Report sent without redaction")
        body = self.analyze([item])
        key = state(body)["findings"][0]["id"]
        self.publish(body)
        self.comments.append(command(key, reason="Internal audit only"))
        dismissed = self.analyze([item])
        self.assertIn("**CLEAR**", dismissed)
        self.publish(dismissed, 2)
        self.comments.pop()
        self.pr = dict(PR, head=dict(PR["head"], sha="d" * 40))
        module("external_vendor", "2" * 40)
        for turns in ("1", "3"):
            with self.subTest(turns=turns):
                body = self.analyze([dict(item, impact="External disclosure")], REVIEW_TURNS=turns)
                self.assertEqual(self.provider.call_count, int(turns))
                self.assertIn("**BLOCK**", body)
                self.assertIn("External disclosure", body)
                (record,) = state(body)["findings"]
                self.assertEqual((record["id"], record["state"]), (key, "active"))

    def test_only_a_matching_whole_blob_preserves_a_dismissal(self):
        key = self.first()
        self.comments.append(command(key))
        dismissed = self.analyze()
        self.publish(dismissed, 2)
        self.comments.pop()
        self.pr = dict(PR, head=dict(PR["head"], sha="d" * 40))
        self.assertIn("1 dismissed", self.analyze(FORCE_REVIEW="true"))
        # Identical patch, but bytes outside the hunk changed or cannot be verified.
        for blob in ("2" * 40, None, "", "invalid", "0" * 40):
            with self.subTest(blob=blob):
                self.files = [dict(file(), sha=blob)]
                body = self.analyze()
                self.assertIn("**BLOCK**", body)
                self.assertIn('"state":"changed"', self.provider.call_args.args[3])
                self.assertEqual(state(body)["findings"][0]["state"], "active")

    def test_missing_blob_never_authorizes_pending_dismissal(self):
        self.files = [file()]
        key = self.first()
        self.comments.append(command(key))
        self.assertIn("**BLOCK**", self.analyze())

    def test_pending_and_retained_dismissals_require_equivalent_evidence(self):
        self.pr = dict(PR, changed_files=2)
        self.files.append(dict(file("route.py", "internal()"), sha="2" * 40))
        key = self.first()
        self.comments.append(command(key, reason="Internal destination only"))
        pending = self.comments.copy()
        self.publish(self.analyze(), 2)
        dismissed = self.comments[:1]
        self.pr = dict(self.pr, head=dict(PR["head"], sha="d" * 40))
        for comments in [pending, dismissed]:
            self.comments = comments
            with self.subTest(pending=len(comments) == 2):
                self.assertIn("1 dismissed", self.analyze(FORCE_REVIEW="true"))
                self.files[1] = dict(file("route.py", "external()"), sha="3" * 40)
                body = self.analyze()
                self.assertIn("**BLOCK**", body)
                self.assertIn('"state":"changed"', self.provider.call_args.args[3])
                self.assertNotIn("since", state(body)["findings"][0])
                self.files[1] = dict(file("route.py", "internal()"), sha="2" * 40)
                self.merge_base = "b" * 40
                self.assertIn("**BLOCK**", self.analyze())
                self.merge_base = "a" * 40
                self.pr = dict(self.pr, base=dict(PR["base"], sha="b" * 40))
                self.assertIn("**BLOCK**", self.analyze())
                self.pr = dict(self.pr, base=PR["base"])
                self.check = "failure"
                self.assertIn("**BLOCK**", self.analyze())
                self.check = "success"
                self.assertIn(
                    "**BLOCK**",
                    self.analyze([dict(HIGH, impact="Public disclosure")], FORCE_REVIEW="true"),
                )

    def test_removed_file_can_skip_but_cannot_be_dismissed(self):
        self.files = [dict(file(), status="removed", changes=1, patch="@@ -1 +0,0 @@\n-return 1")]
        deletion = dict(HIGH, line=0)
        body = self.analyze([deletion])
        self.assertIn("**BLOCK**", body)
        self.publish(body)
        self.assertIsNone(self.analyze([deletion]))
        self.provider.assert_not_called()
        self.comments.append(command(state(body)["findings"][0]["id"]))
        self.assertIn("**BLOCK**", self.analyze([deletion]))

    def test_empty_normalized_failure_does_not_hide_another_finding(self):
        bad = dict(HIGH, failure=" ... ")
        for turns in ("1", "3"):
            for findings, verdict in [([bad, HIGH], "BLOCK"), ([bad], "INCOMPLETE")]:
                with self.subTest(turns=turns, verdict=verdict):
                    body = self.analyze(findings, REVIEW_TURNS=turns)
                    self.assertFalse(body.endswith(review.FALLBACK))
                    self.assertIn(f"**{verdict}**", body)
                    self.assertIn("failure description", body)
                    self.assertFalse(state(body)["fingerprint"])
                    self.assertEqual(len(state(body)["findings"]), len(findings) - 1)
                    if verdict == "BLOCK":
                        self.assertIn(HIGH["failure"], body)
                    if turns == "3":
                        self.assertNotIn(" ... ", self.provider.call_args.args[3])

    def test_restricted_linear_review_keeps_blocker_when_sibling_lacks_impact(self):
        ticket = {"id": "L1", "criteria": {}, "description": "Private ticket text"}
        valid = completion({"findings": [HIGH], "gaps": []})
        for turns in (1, 3):
            for fields in ({}, {"impact": None}, {"impact": "  "}, {"impact": 42}):
                with self.subTest(turns=turns, fields=fields):
                    sibling = finding("Private low finding", severity="Low")
                    del sibling["impact"]
                    sibling.update(fields)
                    final = completion({"findings": [HIGH, sibling], "gaps": []})
                    config = dict(CONFIG, REVIEW_TURNS=str(turns), ALLOW_PRIVATE_PROSE="false")
                    with (
                        patch.object(review, "collect", return_value=Supplement(tickets=[ticket])),
                        patch.object(
                            review, "provider", side_effect=[valid] * (turns - 1) + [final]
                        ),
                        patch.object(review, "summary"),
                    ):
                        body = review.analyze(self.fetch, self.pr, config)
                    self.assertIn("**BLOCK**", body)
                    self.assertIn("**High · Proven**", body)
                    self.assertNotIn("**Low", body)
                    self.assertIn("**Coverage**", body)
                    self.assertIn("impact", body)
                    history = state(body)
                    self.assertFalse(history["fingerprint"])
                    (record,) = history["findings"]
                    self.assertEqual(record["severity"], "High")
                    for private in (ticket["description"], HIGH["failure"], sibling["failure"]):
                        self.assertNotIn(private, body + str(history))

    def test_published_provider_failure_preserves_original_history_only(self):
        key = self.first()
        self.comments.append(command(key))
        self.publish(self.analyze(), 2)
        self.comments.pop()
        self.pr = dict(PR, head=dict(PR["head"], sha="d" * 40))
        with patch.object(review, "provider", side_effect=TimeoutError()):
            diagnostic = review.analyze(self.fetch, self.pr, dict(CONFIG, FORCE_REVIEW="true"))
        self.publish(diagnostic, 3)
        posted = self.comments[0]["body"]
        self.assertNotIn(review.FALLBACK, posted)
        self.assertIn("<!-- hobby-failure:", posted)
        self.assertFalse(state(posted)["fingerprint"])
        body = self.analyze()
        self.provider.assert_called_once()
        self.assertIn("1 dismissed", body)
        self.assertEqual(state(body)["findings"][0]["id"], key)
        self.merge_base = "b" * 40
        self.assertIn("**BLOCK**", self.analyze())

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

    def test_move_and_escalation_each_reopen_the_same_id(self):
        def handler(name, prefix=""):
            rows = (prefix + f"def {name}():\n    return accept()").splitlines()
            self.files = [
                dict(
                    file(),
                    status="added",
                    sha=("2" if prefix else "1" if name == "offline_preview" else "3") * 40,
                    changes=len(rows),
                    patch=f"@@ -0,0 +1,{len(rows)} @@\n+" + "\n+".join(rows),
                )
            ]

        handler("offline_preview")
        medium = dict(HIGH, severity="Medium", line=2)
        body = self.analyze([medium])
        key = state(body)["findings"][0]["id"]
        self.publish(body)
        self.comments.append(command(key))
        dismissed = self.analyze([medium])
        self.assertIn("**CLEAR**", dismissed)
        self.publish(dismissed, 2)
        self.comments.pop()
        self.pr = dict(PR, head=dict(PR["head"], sha="d" * 40))
        handler("offline_preview", "# note\n")
        self.assertIn("**FIX RECOMMENDED**", self.analyze([dict(medium, line=3)]))
        for name, severity in (("admin", "Medium"), ("offline_preview", "High"), ("admin", "High")):
            with self.subTest(name=name, severity=severity):
                handler(name)
                item = dict(
                    medium, severity=severity, impact="Elevated access", fix="Reject stale sessions"
                )
                body = self.analyze([item], REVIEW_TURNS="3", FORCE_REVIEW="true")
                self.assertEqual(self.provider.call_count, 3)
                self.assertIn("**BLOCK**" if severity == "High" else "**FIX RECOMMENDED**", body)
                (record,) = state(body)["findings"]
                self.assertEqual((record["id"], record["state"]), (key, "active"))

    def test_new_omitted_criterion_prevents_reuse_even_with_identical_messages(self):
        config = {
            "MAX_INPUT_TOKENS": "4900",
            "MAX_OUTPUT_TOKENS": "900",
            "REVIEW_GITHUB_ISSUES_ENABLED": "true",
        }
        answer = {"id": "G1.1", "path": "fmt.py", "line": 1, "status": "Satisfied"}
        criteria = {"G1.1": "One criterion"}

        def run():
            ticket = {"id": "G1", "criteria": criteria.copy(), "description": "detail " * 800}
            supplement = Supplement(tickets=[ticket])
            with patch.object(review, "collect", return_value=supplement):
                body = self.analyze([], assessments=[answer], **config)
            return supplement, body

        initial, body = run()
        self.assertIn("**CLEAR**", body)
        self.assertFalse(initial.omitted)
        before = self.provider.call_args.args[1:3]
        self.publish(body)
        criteria["G1.2"] = "additional criterion " * 50
        updated, body = run()
        self.assertEqual(updated.omitted, {"G1.2"})
        self.provider.assert_called_once()
        self.assertEqual(before, self.provider.call_args.args[1:3])
        self.assertIn("**INCOMPLETE**", body)
        self.assertIn("Unverified", body)
        self.assertFalse(state(body)["fingerprint"])

    def test_model_visible_ci_change_at_budget_boundary(self):
        self.check = "failure"
        self.analyze([])
        prompt, data = self.provider.call_args.args[1:3]
        maximum = str((len(prompt.encode()) + len(data.encode()) + 10) * 10 // 27)
        self.check_link = {"id": 101, "html_url": "https://github.com/example/project/runs/101"}
        body = self.analyze([], MAX_INPUT_TOKENS=maximum)
        self.assertIsNone(json.loads(self.provider.call_args.args[2])["checks"])
        self.publish(body)
        self.check_link = {}
        self.pr = dict(PR, head=dict(PR["head"], sha="d" * 40))
        self.analyze([], MAX_INPUT_TOKENS=maximum)
        self.provider.assert_called_once()
        checks = json.loads(self.provider.call_args.args[2])["checks"]
        self.assertEqual(checks["runs"][0]["result"], "failure")

    def test_hunk_section_change_invalidates_a_pending_command(self):
        def section(name):
            self.files = [
                dict(
                    file(),
                    sha=("1" if name == "offline_preview" else "2") * 40,
                    patch=f"@@ -1 +1 @@ def {name}():\n-    return 1\n+    return 2",
                )
            ]

        section("offline_preview")
        key = self.first()
        self.comments.append(command(key))
        section("admin")
        body = self.analyze()
        self.assertIn("**BLOCK**", body)
        self.assertEqual(state(body)["findings"][0]["id"], key)
        self.assertNotIn("since", state(body)["findings"][0])
        self.publish(body, 2)
        self.comments[0]["updated_at"] = "2026-01-03"
        self.assertIn("**BLOCK**", self.analyze(FORCE_REVIEW="true"))

    def test_ineligible_commands_cannot_starve_a_maintainer(self):
        key = self.first()
        self.comments.extend(
            [
                command(key, user=10),
                dict(command(key), updated_at="later"),
                dict(command(key), user={"type": "Bot", "id": 30, "login": "bot"}),
            ]
            * 20
        )
        self.comments.append(command(key))
        body = self.analyze()
        self.provider.assert_called_once()
        self.assertIn("1 dismissed", body)
        self.assertEqual(self.permission_reads, 1)

    def test_repeated_denied_commands_cost_one_lookup(self):
        key = self.first()
        self.comments.extend(command(key, user=30) for _ in range(100))
        self.comments.append(command(key))
        body = self.analyze()
        self.provider.assert_called_once()
        self.assertIn("1 dismissed", body)
        self.assertEqual(self.permission_reads, 2)

    def test_incomplete_comment_pagination_cannot_reuse_or_seed_a_skip(self):
        key = self.first()
        self.comments.extend(command(key, user=10) for _ in range(999))
        self.comments.append(command(key))
        body = self.analyze()
        self.provider.assert_called_once()
        self.assertIn("**BLOCK**", body)
        self.assertFalse(state(body)["fingerprint"])
        self.assertIn("Dismissal scan incomplete", str(self.summary.call_args_list))

    def test_bounded_command_scan_reports_uncertainty_and_does_not_skip(self):
        key = self.first()
        self.comments.extend(command(key, user=i) for i in range(100, 121))
        self.comments.append(command(key))
        body = self.analyze()
        self.provider.assert_called_once()
        self.assertIn("**BLOCK**", body)
        self.assertIn("Dismissal scan incomplete", str(self.summary.call_args_list))
        self.assertEqual(self.permission_reads, 20)
        self.assertFalse(state(body)["fingerprint"])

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
        self.assertEqual(body.count(" · ID `"), len(state(body)["findings"]))
        self.assertFalse(state(body)["fingerprint"])
        self.publish(body)
        self.assertIn("**BLOCK**", self.analyze())

    def test_tracking_yields_to_large_publishable_reviews(self):
        for width in (1415, 1430, 1440):
            with self.subTest(width=width):
                findings = [
                    dict(
                        HIGH,
                        severity="Low" if i else "High",
                        failure=f"Finding {i} " + "a" * width,
                        impact="b" * width,
                        fix="c" * width,
                    )
                    for i in range(10)
                ]
                body = self.analyze(findings)
                self.assertIn("**BLOCK**", body)
                self.assertIn("**High · Proven**", body)
                self.assertFalse(body.endswith(review.FALLBACK))
                self.assertLessEqual(len(body.encode()), review.COMMENT_BYTES)
                for finding in findings:
                    self.assertIn(finding["failure"], body)
                restored = memory.Memory(CONFIG, self.pr)
                restored.restore(body)
                self.assertFalse(restored.last)
                self.assertEqual(body.count(" · ID `"), len(restored.previous))
                for key in restored.previous:
                    self.assertIn(f" · ID `{key}`", body)
                self.assertEqual("/hobby-dismiss" in body, bool(restored.previous))

    def test_duplicate_id_keeps_strongest_active_record_in_either_order(self):
        key = self.first()
        self.comments.append(command(key))
        self.publish(self.analyze(), 2)
        self.comments.pop()
        blocker = dict(HIGH, impact="New impact")
        lower = dict(HIGH, severity="Low", impact="Another impact")
        for findings in ([blocker, lower], [lower, blocker], [HIGH, blocker], [blocker, HIGH]):
            with self.subTest(findings=findings):
                body = self.analyze(findings, FORCE_REVIEW="true")
                self.assertIn("**BLOCK**", body)
                self.assertIn("New impact", body)
                self.assertEqual("Another impact" in body, lower in findings)
                self.assertIn("1 active", body)
                self.assertIn("0 dismissed", body)
                self.assertEqual(body.count(f" · ID `{key}`"), 1)
                (record,) = state(body)["findings"]
                self.assertEqual(
                    (record["id"], record["state"], record["severity"]), (key, "active", "High")
                )
        self.publish(body, 3)
        self.comments.append(command(key))
        retry = self.analyze([blocker])
        self.assertIsNotNone(retry)
        self.assertIn("1 dismissed", retry)

    def test_permission_outage_preserves_command_for_equivalent_retry_only(self):
        key = self.first()
        self.comments.append(command(key))
        with patch.object(memory, "maintainer", side_effect=TimeoutError):
            body = self.analyze()
        self.assertIn("**BLOCK**", body)
        self.assertFalse(state(body)["fingerprint"])
        self.publish(body, 2)
        self.comments[0]["updated_at"] = "2026-01-03"
        self.assertIn("1 dismissed", self.analyze())
        self.assertIn("**BLOCK**", self.analyze([dict(HIGH, impact="Changed impact")]))
        self.merge_base = "d" * 40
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
