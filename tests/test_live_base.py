"""Hosted review with a stale PR snapshot and an independently moving target."""

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from test_review import BASE, CONFIG, HEAD, PR, branch, completion, file, get

from automation import review

TIP = "b" * 40
REF = "release/v1#fix"
REF_PATH = "/git/ref/heads/release/v1%23fix"
COMPARE = f"/compare/{TIP}...{HEAD}?per_page=1"


class LiveBase(unittest.TestCase):
    def setUp(self):
        self.pr = dict(PR, base=dict(PR["base"], ref=REF), changed_files=121)
        self.tip = TIP
        self.files = [file("current.py")]
        self.api = Mock(side_effect=self.fetch)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.output = Path(folder.name) / "outputs"
        self.config = dict(CONFIG, GITHUB_OUTPUT=self.output)
        self.config.pop("REVIEW_TURNS")

    def fetch(self, path, **kwargs):
        if path == "/pulls/7":
            return self.pr
        if path == REF_PATH:
            return branch(self.tip, REF)
        if path == COMPARE:
            return {"base_commit": {"sha": TIP}, "files": self.files}
        if path.startswith("/pulls/7/files"):
            self.fail("used stale PR files")
        if path.startswith("/issues/7/comments"):
            return [] if not kwargs else {}
        return get(path)

    def outputs(self):
        return dict(row.split("=", 1) for row in self.output.read_text().splitlines())

    def test_live_comparison_through_publication(self):
        with patch.object(review, "request", return_value=completion()) as send:
            review.run_review(self.api, self.config)
        self.assertEqual(send.call_count, 3)
        for request in send.call_args_list:
            self.assertIn("current.py", request.args[2]["messages"][1]["content"])
        self.api.assert_any_call(f"/contents/AGENTS.md?ref={TIP}")
        values = self.outputs()
        self.assertEqual(values["base"], TIP)
        self.assertEqual(self.pr["base"]["sha"], BASE)
        config = dict(
            self.config,
            HEAD_SHA=values["head"],
            BASE_SHA=values["base"],
            BASE_REF_HASH=values["base_ref_hash"],
            COMMENT=values["comment"],
            GITHUB_WORKFLOW_REF="example/project/.github/workflows/review.yml@main",
            GITHUB_RUN_NUMBER="147",
        )
        review.publish(self.api, config)
        body = self.api.call_args.kwargs["body"]["body"]
        self.assertIn("CLEAR", body)
        self.assertIn(f":147:{HEAD}:{TIP} -->", body)
        self.tip = HEAD
        self.api.reset_mock()
        review.publish(self.api, config)
        self.assertEqual(self.api.call_args, call(REF_PATH))

    def test_stale_pr_does_not_hide_target_move_between_passes(self):
        def move(*args, **kwargs):
            self.tip = HEAD
            return completion()

        with patch.object(review, "request", side_effect=move) as send:
            review.run_review(self.api, self.config)
        send.assert_called_once()
        self.assertFalse(self.output.exists())

    def test_draft_preview_uses_comparison_without_inference_or_outputs(self):
        self.pr["draft"] = True
        config = dict(self.config, DRAFT_ADVISORY_ENABLED="true", BUDGET_PREVIEW="true")
        with patch.object(review, "request") as send:
            review.run_review(self.api, config)
        self.api.assert_any_call(COMPARE)
        send.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_comparison_limit_cannot_clear(self):
        self.files *= 300
        with patch.object(review, "request") as send:
            review.run_review(self.api, self.config)
        send.assert_not_called()
        body = base64.b64decode(self.outputs()["comment"]).decode()
        self.assertIn("INCOMPLETE", body)
        self.assertIn("COMPARISON_FILE_LIMIT", body)

    def test_unconfirmed_target_skips_review(self):
        self.tip = None
        with patch.object(review, "request") as send:
            review.run_review(self.api, self.config)
        send.assert_not_called()
        self.assertFalse(self.output.exists())
