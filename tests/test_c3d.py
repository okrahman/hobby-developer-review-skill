"""One runner, no actual provider calls or publication."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_review import BASE, CONFIG, HEAD, PR, branch, completion, get

from automation import review


class Disposable(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pr = dict(PR, draft=True, user={"id": 123})
        self.cfg = dict(
            CONFIG,
            DRAFT_ADVISORY_ENABLED="true",
            EVENT_HEAD=HEAD,
            DRAFT_ADVISORY_EXPECTED_BASE_REF="main",
            C3D_AUTHOR_ID="123",
            C3D_BASE=BASE,
            C3D_STARTUP_DEADLINE=str(int(time.time()) + 300),
            RUNNER_TEMP=tmp.name,
            GITHUB_OUTPUT=tmp.name + "/outputs",
        )
        self.api = Mock(side_effect=self.get)

    def get(self, path, **kwargs):
        if path == "/pulls/7":
            return self.pr
        if path == "/git/ref/heads/main":
            return branch()
        if path.startswith("/issues/7/comments"):
            return {} if kwargs else []
        raise AssertionError(path)

    def test_private_handoff(self):
        self.assertTrue(review.preflight(self.api, self.cfg))
        with patch.object(review, "analyze", return_value=review.MARKER + "\nreport"):
            review.run_review(self.api, self.cfg)
        self.assertEqual(Path(self.cfg["GITHUB_OUTPUT"]).read_text(), "publishable=true\n")
        files = list(Path(self.cfg["RUNNER_TEMP"]).glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        review.publish_local(self.api, self.cfg)
        self.assertEqual(self.api.call_args.kwargs["method"], "POST")
        self.assertFalse(files[0].exists())
        review.publish_local(self.api, self.cfg)
        self.assertEqual(sum(bool(item.kwargs) for item in self.api.call_args_list), 1)

    def test_drift(self):
        for stale in (
            {"user": {"id": 124}},
            {"draft": False},
            {"head": PR["head"] | {"sha": BASE}},
            {"base": PR["base"] | {"sha": HEAD}},
        ):
            with patch.object(
                review, "analyze", return_value=review.MARKER + "\nreport"
            ):
                review.run_review(self.api, self.cfg)
            with patch.dict(self.pr, stale), patch.object(review, "analyze") as paid:
                self.assertFalse(review.preflight(self.api, self.cfg))
                review.run_review(self.api, self.cfg)
                paid.assert_not_called()
                review.publish_local(self.api, self.cfg)
        self.assertFalse(any(item.kwargs for item in self.api.call_args_list))

    def test_missing_linear_key_is_reported_in_comment(self):
        self.pr["body"] = "See DEMO-1 for requirements."
        cfg = dict(
            self.cfg,
            LINEAR_ENABLED="true",
            LINEAR_TEAM_KEYS="DEMO",
            LINEAR_API_KEY="",
            EXPANDED_CONTEXT="false",
        )

        def fetch(path, **kwargs):
            if path.startswith("/compare/") or path.startswith("/contents/"):
                return get(path)
            return self.get(path, **kwargs)

        api = Mock(side_effect=fetch)
        with (
            patch.object(review, "_pause"),
            patch.object(review, "request", return_value=completion()) as provider,
        ):
            review.run_review(api, cfg)
        provider.assert_called_once()
        review.publish_local(api, cfg)
        self.assertEqual(api.call_args.kwargs["method"], "POST")
        comment = api.call_args.kwargs["body"]["body"]
        self.assertIn("Linear configuration unavailable", comment)
        self.assertNotIn("DEMO-1", comment)

    def test_expired_or_invalid_startup_deadline_stops_before_github_reads(self):
        for deadline in ("", "bad-value", "1800000000000", "1800000901", "1799999999", "1800000000"):
            with self.subTest(deadline=deadline), patch.object(review.time, "time", return_value=1_800_000_000):
                cfg = dict(self.cfg, C3D_STARTUP_DEADLINE=deadline)
                self.assertFalse(review.preflight(self.api, cfg))
                review.run_review(self.api, cfg)
        self.api.assert_not_called()
        self.assertFalse(review.local_result(self.cfg).exists())

    def test_deadline_can_expire_during_the_final_freshness_check(self):
        cfg = dict(self.cfg, C3D_STARTUP_DEADLINE="1800000001", EXPANDED_CONTEXT="false")

        def fetch(path):
            if path.startswith("/compare/") or path.startswith("/contents/"):
                return get(path)
            return self.get(path)

        with (
            patch.object(review.time, "time", return_value=1_800_000_000) as clock,
            patch.object(review, "_pause"),
            patch.object(review, "review_current") as current,
            patch.object(review, "request") as provider,
        ):
            def finishes_after_deadline(*args):
                clock.return_value = 1_800_000_001
                return True

            current.side_effect = finishes_after_deadline
            review.run_review(fetch, cfg)
        current.assert_called_once()
        provider.assert_not_called()
        self.assertFalse(review.local_result(cfg).exists())
        self.assertFalse(Path(cfg["GITHUB_OUTPUT"]).exists())

    def test_deadline_can_expire_while_writing_the_inference_summary(self):
        cfg = dict(self.cfg, C3D_STARTUP_DEADLINE="1800000001", EXPANDED_CONTEXT="false")

        def fetch(path):
            if path.startswith("/compare/") or path.startswith("/contents/"):
                return get(path)
            return self.get(path)

        with (
            patch.object(review.time, "time", return_value=1_800_000_000) as clock,
            patch.object(review, "_pause"),
            patch.object(review, "summary") as summary,
            patch.object(review, "request") as provider,
        ):
            def record(line):
                if line.startswith("- Inference pass 1"):
                    clock.return_value = 1_800_000_001

            summary.side_effect = record
            review.run_review(fetch, cfg)
        self.assertEqual(clock.return_value, 1_800_000_001)
        provider.assert_not_called()
        self.assertFalse(review.local_result(cfg).exists())
