"""One runner, no actual provider calls or publication."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_review import BASE, CONFIG, HEAD, PR, branch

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
