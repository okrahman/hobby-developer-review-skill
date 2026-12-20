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

    def test_push_during_either_branch_lookup_stops_ready_and_draft_inference(self):
        for draft in (False, True):
            for lookup in (1, 2):
                with self.subTest(draft=draft, lookup=lookup):
                    self.pr = dict(self.pr, draft=draft, head=PR["head"])
                    snapshot = dict(self.pr, base=dict(self.pr["base"], sha=TIP))
                    reads = 0

                    def push(path):
                        nonlocal reads
                        if path == REF_PATH:
                            reads += 1
                            if reads == lookup:
                                self.pr = dict(self.pr, head=dict(PR["head"], sha="d" * 40))
                        return self.fetch(path)

                    config = dict(self.config, DRAFT_ADVISORY_ENABLED=str(draft).lower())
                    self.assertFalse(review.review_current(push, snapshot, config))
                    self.assertEqual(reads, lookup)

    def test_matching_base_uses_pinned_diff_even_after_complete_rollback(self):
        self.pr = dict(self.pr, base=dict(self.pr["base"], sha=TIP), changed_files=1)

        def rollback(path):
            # The mutable endpoint could serve an intervening patch even though
            # both branch and PR reads before and after retrieval agree.
            if path.startswith("/pulls/7/files"):
                return [file("intervening.py")]
            return self.fetch(path)

        fetch = Mock(side_effect=rollback)
        with patch.object(review, "request", return_value=completion()) as send:
            review.run_review(fetch, self.config)
        fetch.assert_any_call(COMPARE)
        self.assertFalse(any(c.args[0].startswith("/pulls/7/files") for c in fetch.call_args_list))
        self.assertEqual(send.call_count, 3)
        for request in send.call_args_list:
            evidence = request.args[2]["messages"][1]["content"]
            self.assertIn("current.py", evidence)
            self.assertNotIn("intervening.py", evidence)

    def test_target_move_during_pr_read_stops_inference_even_with_lagging_metadata(self):
        for draft in (False, True):
            with self.subTest(draft=draft):
                self.tip = TIP
                self.pr = dict(self.pr, draft=draft)
                snapshot = dict(self.pr, base=dict(self.pr["base"], sha=TIP), stale_base=True)

                def move(path):
                    if path == "/pulls/7":
                        self.tip = HEAD
                    return self.fetch(path)

                config = dict(self.config, DRAFT_ADVISORY_ENABLED=str(draft).lower())
                self.assertFalse(review.review_current(move, snapshot, config))

    def test_target_move_during_intermediate_pr_read_prevents_publication(self):
        reads = 0

        def move(path, **kwargs):
            nonlocal reads
            if path == "/pulls/7":
                reads += 1
                if reads == 2:
                    self.tip = HEAD
                    self.pr = dict(self.pr, base=dict(self.pr["base"], sha=HEAD))
            return self.fetch(path, **kwargs)

        api = Mock(side_effect=move)
        config = dict(
            self.config,
            HEAD_SHA=HEAD,
            BASE_SHA=TIP,
            BASE_REF_HASH=review.base_ref_hash(self.pr),
            COMMENT=base64.b64encode((review.MARKER + "\nreview").encode()).decode(),
        )
        review.publish(api, config)
        self.assertEqual(reads, 2)
        self.assertFalse(any(c.kwargs for c in api.call_args_list))

    def test_retarget_during_either_publication_lookup_prevents_write(self):
        original = self.pr
        config = dict(
            self.config,
            HEAD_SHA=HEAD,
            BASE_SHA=TIP,
            BASE_REF_HASH=review.base_ref_hash(original),
            COMMENT=base64.b64encode((review.MARKER + "\nreview").encode()).decode(),
        )
        for lookup in (1, 2):
            with self.subTest(lookup=lookup):
                self.pr = original
                reads = 0

                def retarget(path, **kwargs):
                    nonlocal reads
                    if path == REF_PATH:
                        reads += 1
                        if reads == lookup:
                            self.pr = dict(original, base=dict(original["base"], ref="other"))
                    return self.fetch(path, **kwargs)

                api = Mock(side_effect=retarget)
                review.publish(api, config)
                self.assertEqual(reads, lookup)
                self.assertFalse(any(c.kwargs for c in api.call_args_list))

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

    def test_unrecoverable_comparison_patch_cannot_clear(self):
        self.files.append(dict(file("missing.py"), patch=None))
        with patch.object(review, "request", return_value=completion()):
            review.run_review(self.api, self.config)
        body = base64.b64decode(self.outputs()["comment"]).decode()
        self.assertIn("INCOMPLETE", body)
        self.assertIn("Patch unavailable", body)
        self.assertEqual(self.api.call_args_list.count(call(COMPARE)), 2)

    def test_capped_preview_has_no_publication_outputs(self):
        self.files *= 300
        with patch.object(review, "request") as send:
            review.run_review(self.api, dict(self.config, BUDGET_PREVIEW="true"))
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
