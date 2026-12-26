"""Synthetic data only. No network requests or live comments."""

import base64
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from automation import context as ctx
from automation import review

REPO = "example/project"
HEAD = "c" * 40
BASE = "a" * 40
PR = {
    "state": "open",
    "number": 7,
    "draft": False,
    "changed_files": 1,
    "head": {"sha": HEAD, "repo": {"full_name": REPO}},
    "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
}
CONFIG = dict(
    GITHUB_REPOSITORY=REPO,
    PR_NUMBER="7",
    API_BASE_URL="https://example.com/api/v1",
    MODEL="demo",
    # Exercise the legacy single-request contract separately from the new defaults.
    REVIEW_TURNS="1",
    REVIEW_MODE="auto",
    REVIEW_API_KEY="fake",
    MAX_DIFF_CHARS="150000",
)
EMPTY = {"findings": [], "gaps": []}


def file(path="fmt.py", code="return 2"):
    return dict(
        filename=path, changes=2, status="modified", patch="@@ -1 +1 @@\n-return 1\n+" + code
    )


def branch(sha=BASE, ref="main"):
    return {"ref": "refs/heads/" + ref, "object": {"type": "commit", "sha": sha}}


def comparison(files):
    return {"base_commit": {"sha": BASE}, "files": files}


def get(path):
    if path.startswith("/issues/7/comments?"):
        return []
    if path == "/git/ref/heads/main":
        return branch()
    if path == "/pulls/7":
        return PR
    if path == f"/compare/{BASE}...{HEAD}?per_page=1":
        return comparison([file()])
    if path.startswith("/compare/"):
        raise OSError("comparison unavailable")
    if path.startswith("/git/trees/"):
        return {"tree": [], "truncated": False}
    if "/check-runs" in path:
        return {
            "check_runs": [
                {"head_sha": HEAD, "name": "unit", "conclusion": "success"},
                {"head_sha": BASE, "name": "other", "conclusion": "failure"},
            ]
        }
    if path.startswith("/contents/"):
        return {"type": "file", "encoding": "base64", "content": "eA=="}
    raise AssertionError(path)


def completion(data=EMPTY):
    return {
        "choices": [{"message": {"content": json.dumps(data)}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
    }


class ContextTests(unittest.TestCase):
    def test_modes_and_priority(self):
        cases = [
            ("README.md", "quick"),
            ("webhook.py", "risk"),
            ("db/customer.py", "risk"),
            ("alembic/versions/001.py", "release"),
            ("app.py", "quick"),
        ]
        for name, expected in cases:
            self.assertEqual(ctx.choose_mode([file(name)], "auto"), expected)
        self.assertEqual(ctx.choose_mode([file()], "release"), "release")
        self.assertEqual(ctx.choose_mode([file("migration/1.py")], "quick"), "release")
        self.assertEqual(ctx.choose_mode([file()], "deep"), "deep")
        guard = dict(file(), patch="@@ -1 +1 @@\n-if paused: stop()\n+send()")
        self.assertEqual(ctx.choose_mode([guard], "auto"), "release")
        budget = ctx.select([file(), guard], 3, 55)
        self.assertTrue(budget.gaps)
        self.assertLessEqual(sum(map(len, budget.patches)), 55)
        self.assertIn("paused", budget.patches[0])

    def test_redaction_and_missing_patches(self):
        secret = "sk-" + "x" * 20
        text = ctx.redact(f"email: a@example.org phone +1 555 555 0123 value {secret}")
        for sensitive in ("example.org", "555", secret):
            self.assertNotIn(sensitive, text)
        for name in [
            ".env.test",
            "a/secret.json",
            "a/private.pem",
            "credentials",
            "x/access.log",
            ".env",
            "keys.jks",
        ]:
            self.assertEqual(ctx.select([file(name)], 1, 500).patches, [])
        self.assertFalse(ctx.select([dict(file(), previous_filename=".env")], 1, 500).patches)
        self.assertFalse(ctx.select([file(code="-----BEGIN " + "PRIVATE KEY-----")], 1, 500).patches)
        self.assertTrue(ctx.select([dict(file(), changes=200)], 1, 500).gaps)
        self.assertTrue(ctx.select([dict(file(), patch=None)], 1, 500).gaps)

    def test_redacted_diff_preserves_both_sides_and_citations(self):
        raw = (
            "@@ -10,3 +10,4 @@\n API_KEY:\n-  old-value\n+  new-value\n"
            "+password = another-value\n unchanged\n@@ -30 +31 @@\n-before\n+after"
        )
        item = dict(file(), patch=raw, changes=5)
        budget = ctx.select([item], 1, 1000)
        self.assertEqual(budget.gaps, [])
        self.assertEqual(budget.locations["fmt.py"], {11, 12, 31})
        patch = budget.patches[0]
        self.assertIn("-[REDACTED]\n+[REDACTED]\n+[REDACTED]", patch)
        self.assertNotIn("-value", patch)
        self.assertEqual(patch.count("\n"), raw.count("\n") + 1)
        clipped = ctx.select([item], 1, patch.index("+after") + 2)
        self.assertEqual(clipped.locations["fmt.py"], {11, 12})
        self.assertEqual(clipped.gaps, ["Diff limit reached"])
        self.assertNotIn("@@ -30", clipped.patches[0])

    def test_multiline_credentials_keep_line_boundaries(self):
        text = "password: |\n  hidden-one\n  hidden-two\npublic\nBearer\n\nhidden-three"
        safe = ctx.redact(text)
        self.assertNotIn("hidden", safe)
        self.assertIn("public", safe)
        self.assertEqual(safe.count("\n"), text.count("\n"))

    def test_fixture_source_reviewable_and_runtime_key_omitted(self):
        source = 'key = "-----BEGIN " + "PRIVATE KEY-----"'
        fixture = file("tests/test_example.py", source)
        self.assertEqual(ctx.select([fixture], 1, 500).gaps, [])
        runtime = file("tests/test_example.py", "-----BEGIN " + "PRIVATE KEY-----")
        self.assertEqual(ctx.select([runtime], 1, 500).gaps, ["Sensitive file omitted"])

    @patch("automation.review.request", return_value=completion())
    def test_missing_changes_cannot_be_clear(self, send):
        def fetch(path):
            return comparison([dict(file(), changes=3)]) if path.startswith("/compare/") else get(path)

        body = review.analyze(fetch, PR, CONFIG)
        self.assertIn("**INCOMPLETE**", body)
        self.assertIn("Incomplete patch", body)
        send.assert_called_once()

    def test_context_uses_base_instructions(self):
        fetch = Mock(side_effect=get)
        ctx.extra_context(fetch, PR, {"file.py": {1}})
        fetch.assert_any_call("/contents/AGENTS.md?ref=" + BASE)
        fetch.assert_any_call("/contents/file.py?ref=" + HEAD)
        self.assertEqual(len(review.checks_for(get, HEAD)["runs"]), 1)
        self.assertTrue(ctx.profile("example/Hermes_Leasing_Agent_V2"))
        self.assertFalse(ctx.profile("example/unrelated"))

    def test_hunks(self):
        self.assertEqual(
            ctx.changed_lines("@@ -2,2 +3,2 @@\n same\n-x\n+y\n@@ -9 +10 @@\n+z"), ({4, 10}, 3)
        )


class ReviewTests(unittest.TestCase):
    def test_decision_examples(self):
        for severity, confidence, gaps, expected in [
            ("Critical", "Proven", ["missing test"], "BLOCK"),
            ("High", "Proven", [], "BLOCK"),
            ("High", "Supported", [], "FIX RECOMMENDED"),
            ("Medium", "Proven", [], "FIX RECOMMENDED"),
            ("Low", "Proven", ["missing contract"], "INCOMPLETE"),
            ("Low", "Proven", [], "CLEAR"),
        ]:
            self.assertEqual(
                review.verdict([dict(severity=severity, confidence=confidence)], gaps), expected
            )

    def test_safe_render_and_citation(self):
        finding = dict(
            severity="Medium",
            confidence="Proven",
            path="fmt.py",
            line=1,
            failure="empty input",
            impact="@user <img> [x](https://example.org)",
            fix="preserve input",
        )
        result = dict(findings=[finding], gaps=[])

        def format_result():
            return review.render("risk", HEAD, result, {"fmt.py": {1}}, [], None)[1]

        body = format_result()
        self.assertIn("FIX RECOMMENDED", body)
        self.assertIn("fmt.py:1", body)
        for value in ["@user", "<img>", "example.org"]:
            self.assertNotIn(value, body)
        finding["line"] = 100
        self.assertIn("INCOMPLETE", format_result())
        result["findings"].append(dict(finding, severity="High", line=1))
        self.assertIn("BLOCK", format_result())

    @patch("automation.review.request")
    def test_one_request_limits_and_usage(self, send):
        send.return_value = completion()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "summary"
            with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(path)):
                body = review.analyze(get, PR, CONFIG)
            self.assertIn("total_tokens: 140", path.read_text())
        self.assertIn("CLEAR", body)
        self.assertIn("Passed: 1", body)
        send.assert_called_once()
        endpoint, _, data = send.call_args.args
        self.assertEqual(endpoint, "https://example.com/api/v1/chat/completions")
        self.assertEqual(data["model"], "demo")
        self.assertEqual(set(data), {"model", "messages"})
        self.assertNotIn("return 2", data["messages"][0]["content"])
        self.assertIn("return 2", data["messages"][1]["content"])
        for mode, target in [
            ("quick", "1,000"),
            ("risk", "2,000"),
            ("release", "4,000"),
            ("deep", "6,000"),
        ]:
            review.analyze(get, PR, dict(CONFIG, REVIEW_MODE=mode))
            payload = send.call_args.args[2]
            self.assertEqual(set(payload), {"model", "messages"})
            self.assertIn(target + " visible output tokens", payload["messages"][0]["content"])

    def test_provider_failures_and_gaps(self):
        error = OSError("sensitive error message")
        for reply in [
            error,
            {},
            completion({"foo": "bar"}),
            completion(dict(EMPTY, gaps=["missing consumer"])),
            {"choices": [{"finish_reason": "length"}]},
        ]:
            with patch("automation.review.request", side_effect=[reply]) as send:
                body = review.analyze(get, PR, CONFIG)
                self.assertIn("INCOMPLETE", body)
                self.assertNotIn("sensitive error", body)
                send.assert_called_once()
        with patch("automation.review.request", return_value=completion()) as send:
            self.assertIn("INCOMPLETE", review.analyze(get, PR, dict(CONFIG, MAX_DIFF_CHARS=2)))
            self.assertIn(
                "INCOMPLETE", review.analyze(get, PR, dict(CONFIG, API_BASE_URL="http://bad"))
            )
            send.assert_not_called()
            self.assertIn("INCOMPLETE", review.analyze(get, dict(PR, changed_files=2), CONFIG))

    def test_missing_key(self):
        with patch("automation.review.build_opener") as network:
            result = review.analyze(get, PR, dict(CONFIG, REVIEW_API_KEY=""))
            self.assertIn("INCOMPLETE", result)
            network.assert_not_called()

    def test_event_gates(self):
        fork = copy.deepcopy(PR)
        fork["head"]["repo"]["full_name"] = "external/project"
        for pr in [fork, dict(PR, draft=True), dict(PR, state="closed")]:
            self.assertFalse(review.eligible(pr, REPO))

    def test_draft_advisory_gates(self):
        draft = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        self.assertTrue(review.eligible(draft, REPO, allow_draft=True, expected_base_ref="main"))
        self.assertTrue(review.eligible(draft, REPO, allow_draft=True))
        self.assertFalse(review.eligible(PR, REPO, allow_draft=True, expected_base_ref="main"))
        self.assertFalse(
            review.eligible(draft, REPO, allow_draft=True, expected_base_ref="master")
        )
        self.assertFalse(review.eligible(dict(draft, state="closed"), REPO, allow_draft=True))
        fork = copy.deepcopy(draft)
        fork["base"]["repo"]["full_name"] = "external/project"
        self.assertFalse(review.eligible(fork, REPO, allow_draft=True))

    def test_draft_advisory_omits_ci_status(self):
        calls = []

        draft_pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))

        def counting_get(path):
            calls.append(path)
            return draft_pr if path == "/pulls/7" else get(path)

        config = dict(
            CONFIG,
            DRAFT_ADVISORY_ENABLED="true",
            DRAFT_ADVISORY_EXPECTED_BASE_REF="main",
        )
        with (
            patch("automation.review._pause"),
            patch("automation.review.request", return_value=completion()) as send,
        ):
            body = review.analyze(counting_get, draft_pr, config)
        self.assertFalse(any("check-runs" in path for path in calls))
        payload = json.loads(send.call_args.args[2]["messages"][1]["content"])
        self.assertNotIn("checks", payload)
        self.assertNotIn("**CI status**", body)
        self.assertNotIn("sampled head checks", body)
        self.assertIn("marked ready for configured callers", body)

    def test_legacy_mode_keeps_ci_status(self):
        calls = []

        def counting_get(path):
            calls.append(path)
            return get(path)

        with patch("automation.review.request", return_value=completion()) as send:
            body = review.analyze(counting_get, PR, CONFIG)
        self.assertTrue(any("check-runs" in path for path in calls))
        payload = json.loads(send.call_args.args[2]["messages"][1]["content"])
        self.assertIn("checks", payload)
        self.assertIn("**CI status**", body)
        self.assertIn("sampled head checks", body)
        self.assertNotIn("marked ready for configured callers", body)

    def _draft_case(self, holder, pause_effect=None):
        def fetch(path):
            if path == "/pulls/7":
                return holder["pr"]
            return get(path)

        event_pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        config = dict(
            CONFIG,
            DRAFT_ADVISORY_ENABLED="true",
            DRAFT_ADVISORY_EXPECTED_BASE_REF="main",
        )
        with (
            patch("automation.review._pause", side_effect=pause_effect) as pause,
            patch("automation.review.request", return_value=completion()) as send,
        ):
            body = review.analyze(fetch, event_pr, config)
        return body, pause, send

    def test_draft_burst_superseded_during_quiet_period_skips_paid_work(self):
        event_pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        holder = {"pr": event_pr}
        newer = dict(event_pr, head=dict(PR["head"], sha="d" * 40))

        def flip(*_args):
            holder["pr"] = newer

        body, pause, send = self._draft_case(holder, flip)
        self.assertIsNone(body)
        pause.assert_called_once_with(review.DRAFT_QUIET_SECONDS)
        send.assert_not_called()

    def test_draft_out_of_order_old_event_skips_paid_work(self):
        event_pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        holder = {"pr": dict(event_pr, head=dict(PR["head"], sha="d" * 40))}
        body, pause, send = self._draft_case(holder)
        self.assertIsNone(body)
        send.assert_not_called()

    def test_draft_ready_during_quiet_period_skips_paid_work(self):
        event_pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        holder = {"pr": event_pr}

        def mark_ready(*_args):
            holder["pr"] = dict(event_pr, draft=False)

        body, pause, send = self._draft_case(holder, mark_ready)
        self.assertIsNone(body)
        send.assert_not_called()

    def test_draft_head_change_during_context_building_skips_paid_work(self):
        event_pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        newer = dict(event_pr, head=dict(PR["head"], sha="d" * 40))
        calls = {"pulls": 0}

        def fetch(path):
            if path == "/pulls/7":
                calls["pulls"] += 1
                return event_pr if calls["pulls"] <= 2 else newer
            return get(path)

        config = dict(
            CONFIG,
            DRAFT_ADVISORY_ENABLED="true",
            DRAFT_ADVISORY_EXPECTED_BASE_REF="main",
        )
        with (
            patch("automation.review._pause"),
            patch("automation.review.request", return_value=completion()) as send,
        ):
            body = review.analyze(fetch, event_pr, config)
        self.assertIsNone(body)
        self.assertGreaterEqual(calls["pulls"], 2)
        send.assert_not_called()

    def test_draft_latest_head_reviews_once_after_quiet_period(self):
        event_pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        holder = {"pr": event_pr}
        body, pause, send = self._draft_case(holder)
        pause.assert_called_once_with(review.DRAFT_QUIET_SECONDS)
        self.assertEqual(send.call_count, 1)
        self.assertIn("marked ready for configured callers", body)

    def test_draft_freshness_skips_without_analysis_outputs(self):
        draft = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        for checkpoint, fresh_reads in [
            ("after the quiet period", [draft]),
            ("before inference", [draft, draft]),
        ]:
            for result, expected in [
                (dict(draft, draft=False), f"Skipped {checkpoint}"),
                (dict(draft, state="closed"), f"Skipped {checkpoint}"),
                (dict(draft, base=dict(draft["base"], sha="d" * 40)), f"Skipped {checkpoint}"),
                (TimeoutError("fixture API detail"), f"check unavailable {checkpoint}"),
                ({"state": "open", "draft": False}, f"check unavailable {checkpoint}"),
            ]:
                with self.subTest(checkpoint=checkpoint, expected=expected):
                    responses = Mock(side_effect=[draft] * (2 * len(fresh_reads) - 1) + [result])
                    tip = result.get("base", PR["base"])["sha"] if isinstance(result, dict) else BASE
                    refs = Mock(side_effect=[branch()] * (2 * len(fresh_reads) - 1) + [branch(tip)])

                    def fetch(path):
                        if path == "/git/ref/heads/main":
                            return refs()
                        return responses() if path == "/pulls/7" else get(path)

                    with (
                        tempfile.TemporaryDirectory() as folder,
                        patch("automation.review._pause"),
                        patch("automation.review.request") as send,
                        patch("automation.review.summary") as report,
                        patch("automation.diagnostics.print", create=True) as log,
                    ):
                        out = Path(folder) / "outputs"
                        review.run_review(
                            fetch, dict(CONFIG, DRAFT_ADVISORY_ENABLED="true", GITHUB_OUTPUT=out)
                        )
                        self.assertFalse(out.exists())
                    self.assertEqual(responses.call_count, 2 * len(fresh_reads))
                    send.assert_not_called()
                    self.assertIn(expected, str(report.call_args_list))
                    self.assertNotIn("fixture API detail", str(report.call_args_list))
                    self.assertNotIn("fixture API detail", str(log.call_args_list))
                    self.assertEqual(log.call_count, int("unavailable" in expected))

    def test_draft_preview_uses_no_inference_or_publication_outputs(self):
        draft = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        fetch = Mock(side_effect=lambda path: draft if path == "/pulls/7" else get(path))
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("automation.review._pause") as pause,
            patch("automation.review.request") as send,
        ):
            out = Path(folder) / "outputs"
            review.run_review(
                fetch,
                dict(
                    CONFIG,
                    DRAFT_ADVISORY_ENABLED="true",
                    BUDGET_PREVIEW="true",
                    REVIEW_API_KEY="",
                    GITHUB_OUTPUT=out,
                ),
            )
            self.assertFalse(out.exists())
        self.assertEqual(fetch.call_args_list.count(call("/pulls/7")), 1)
        pause.assert_not_called()
        send.assert_not_called()

    def test_legacy_mode_never_waits_or_rechecks_draft(self):
        with (
            patch("automation.review._pause") as pause,
            patch("automation.review.request", return_value=completion()) as send,
        ):
            body = review.analyze(get, PR, CONFIG)
        pause.assert_not_called()
        self.assertEqual(send.call_count, 1)
        self.assertIn("sampled head checks", body)
        with patch("automation.review.analyze") as run:
            review.run_review(get, dict(CONFIG, EVENT_HEAD="old"))
            run.assert_not_called()

    def test_publish_or_refresh_latest_head(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "out"
            with patch("automation.review.request", return_value=completion()):
                review.run_review(get, dict(CONFIG, GITHUB_OUTPUT=out))
            values = dict(row.split("=", 1) for row in out.read_text().splitlines())
        self.assertEqual(values["head"], HEAD)
        config = dict(
            CONFIG,
            BASE_REF_HASH=values["base_ref_hash"],
            **{
                key: values[k]
                for key, k in [("COMMENT", "comment"), ("BASE_SHA", "base"), ("HEAD_SHA", "head")]
            },
        )
        body = base64.b64decode(config["COMMENT"]).decode()
        self.assertIn(HEAD[:12], body)
        fake = dict(id=99, user={"login": "someone"}, body=body)
        bot = dict(fake, id=42, user={"login": "github-actions[bot]"})
        for comments, endpoint, method in [
            ([fake], "/issues/7/comments", "POST"),
            ([fake, bot], "/issues/comments/42", "PATCH"),
        ]:
            api = Mock(side_effect=[comments, PR, branch(), PR, branch(), PR, {}])
            review.publish(api, config)
            api.assert_called_with(endpoint, body={"body": body}, method=method)
        for override in [dict(HEAD_SHA="stale"), dict(BASE_SHA="stale")]:
            api = Mock(side_effect=[[], PR, branch()])
            review.publish(api, dict(config, **override))
            self.assertEqual(api.call_count, 2 if "HEAD_SHA" in override else 3)
