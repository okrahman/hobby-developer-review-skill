"""Synthetic comment → analysis → publication and retry. No real GitHub or model calls."""

import base64
import json
import unittest
from unittest.mock import Mock, patch

from test_review import BASE, CONFIG, EMPTY, HEAD, PR, REPO, completion, file, get

from automation import followup, review
from automation.supplement import Supplement

NEXT = dict(PR, head=dict(PR["head"], sha="d" * 40), base=dict(PR["base"], sha="b" * 40))
BUG = {
    "path": "fmt.py",
    "line": 1,
    "severity": "Medium",
    "confidence": "Proven",
    "failure": "Blank input crashes",
    "impact": "Worker stops",
    "fix": "Handle blank input",
}
RESOLVED = {"id": "F1", "path": "fmt.py", "line": 1, "status": "Resolved"}


def bot(body):
    return {"id": 42, "body": body, "user": {"login": "github-actions[bot]"}}


def state(body):
    return followup.decode(body, REPO, 7)


class FollowUpTests(unittest.TestCase):
    def analyze(self, old=None, result=EMPTY, files=None, pr=NEXT, fetch=get, **settings):
        def read(path):
            if path.startswith("/issues/7/comments?"):
                return [bot(old)] if old else []
            if files and "/files?" in path:
                return files
            return fetch(path)

        if files:
            pr = dict(pr, changed_files=len(files))
        with patch("automation.review.request", return_value=completion(result)) as send:
            body = review.analyze(read, pr, dict(CONFIG, **settings))
        if settings.get("BUDGET_PREVIEW"):
            send.assert_not_called()
            self.assertIsNone(body)
        else:
            send.assert_called_once()
            messages = send.call_args.args[2]["messages"]
            self.system = messages[0]["content"]
            self.data = json.loads(messages[1]["content"])
        return body

    def first(self, *findings, **kw):
        return self.analyze(result=dict(EMPTY, findings=list(findings)), pr=PR, **kw)

    def test_rebase_full_diff_stable_prefix_and_repeat(self):
        files = [file(), file("other.py")]
        old = self.first(BUG, files=files)
        system, original = self.system, self.data
        body = self.analyze(old, dict(EMPTY, resolutions=[RESOLVED]), files=files)
        self.assertEqual(system, self.system)
        self.assertEqual(self.data["patches"], original["patches"])
        self.assertEqual(len(self.data["patches"]), 2)
        self.assertEqual(list(self.data)[-1], "follow_up")
        self.assertIn("Resolved at fmt.py:1", body)
        self.assertIn("**CLEAR**", body)
        self.assertEqual(state(body)["items"], [])
        self.assertIn("Pass 2", self.analyze(body))
        self.assertNotIn("Follow-up", self.analyze(body, REVIEW_STRATEGY="full"))
        self.assertNotIn("follow_up", self.data)
        self.analyze(old, BUDGET_PREVIEW=True)

    def test_previous_low_visible_new_low_suppressed(self):
        low = dict(BUG, severity="Low")
        old = self.first(low)
        body = self.analyze(
            old,
            dict(
                EMPTY,
                findings=[
                    dict(low, prior_id="F1"),
                    dict(low, failure="New cosmetic nit"),
                ],
            ),
        )
        self.assertIn("Still open", body)
        self.assertIn("**CLEAR**", body)
        self.assertNotIn("New cosmetic nit", body)
        self.assertEqual([i["id"] for i in state(body)["items"]], ["F1"])

    def test_verdict_and_new_defects(self):
        old = self.first(BUG)
        for severity, confidence, expected in [
            ("Medium", "Supported", "CLEAR"),
            ("Medium", "Proven", "FIX RECOMMENDED"),
            ("High", "Supported", "FIX RECOMMENDED"),
            ("Critical", "Proven", "BLOCK"),
        ]:
            finding = dict(BUG, severity=severity, confidence=confidence)
            body = self.analyze(old, dict(EMPTY, findings=[dict(finding, prior_id="F1")]))
            self.assertIn(f"**{expected}**", body)
            body = self.analyze(old, dict(EMPTY, findings=[finding], resolutions=[RESOLVED]))
            self.assertIn(f"**{expected}**", body)
            self.assertEqual(state(body)["items"][0]["id"], "F2")

    def test_missing_or_conflicting_proof_and_renames(self):
        old = self.first(BUG)
        for entries in (
            [],
            [dict(RESOLVED, line=True)],
            [dict(RESOLVED, line=90)],
            [dict(RESOLVED, path="other.py")],
            [RESOLVED, RESOLVED],
        ):
            body = self.analyze(old, dict(EMPTY, resolutions=entries))
            self.assertIn("**INCOMPLETE**", body)
            self.assertIn("F1 · Unverified", body)
            self.assertTrue(state(body)["limited"])
        moved = dict(file("renamed.py"), previous_filename="fmt.py", status="renamed")
        body = self.analyze(
            old, dict(EMPTY, resolutions=[dict(RESOLVED, path="renamed.py")]), [moved]
        )
        self.assertIn("Resolved at renamed.py:1", body)

    def test_revert_requires_complete_trees(self):
        old = self.first(BUG)
        for truncated, changed, expected in [
            (True, False, "INCOMPLETE"),
            (False, True, "INCOMPLETE"),
            (False, False, "CLEAR"),
        ]:

            def fetch(path, changed=changed, truncated=truncated):
                if path.startswith("/compare/"):
                    return {"merge_base_commit": {"sha": BASE}}
                if path.startswith("/git/trees/"):
                    sha = "e" * 40 if changed and BASE in path else HEAD
                    return {
                        "truncated": truncated,
                        "tree": [
                            {
                                "path": "fmt.py",
                                "sha": sha,
                                "type": "blob",
                                "mode": "100644",
                                "size": 40,
                            }
                        ],
                    }
                return get(path)

            body = self.analyze(old, files=[file("other.py")], fetch=fetch)
            self.assertIn(f"**{expected}**", body)
            self.assertEqual("file reverted" in body, expected == "CLEAR")

    def test_history_budget_does_not_displace_diff(self):
        old = self.first(*[dict(BUG, failure="x" * 300) for _ in range(12)])
        self.analyze(REVIEW_STRATEGY="full")
        limit = (len(self.system.encode()) + len(json.dumps(self.data).encode()) + 800) * 10 // 27
        original = self.data["patches"]
        body = self.analyze(old, MAX_INPUT_TOKENS=limit)
        self.assertEqual(self.data["patches"], original)
        self.assertNotIn("follow_up", self.data)
        self.assertIn("**INCOMPLETE**", body)
        self.assertEqual(len(state(body)["items"]), 12)

    def test_private_metadata_and_invalid_history(self):
        private = Supplement(tickets=[{"id": "L1", "criteria": {}, "description": "secret"}])
        with patch("automation.review.collect", return_value=private):
            old = self.first(BUG)
        self.assertNotIn(BUG["failure"], json.dumps(state(old)))
        self.assertIsNone(followup.decode(old, REPO, 8))
        self.assertIsNone(followup.decode(old, "other/repo", 7))
        self.assertIsNone(state(old + "\n" + followup.encode(state(old))))
        self.assertNotIn(
            "Follow-up",
            self.analyze(old.replace(followup.PREFIX, followup.PREFIX + "!")),
        )
        fake = dict(bot(old), user={"login": "other"})
        self.assertIsNone(review.history(lambda path: [fake], PR, CONFIG))

    def test_failure_retains_previous_assessment_for_retry(self):
        old = self.first(BUG) + f"\n\n<!-- hobby-run:{'e' * 16}:5:{HEAD}:{BASE} -->"
        api = Mock(side_effect=[[bot(old)], NEXT, {}])
        failure = review.MARKER + "\nUnavailable" + review.FALLBACK
        review.publish(
            api,
            dict(
                CONFIG,
                COMMENT=base64.b64encode(failure.encode()),
                HEAD_SHA=NEXT["head"]["sha"],
                BASE_SHA=NEXT["base"]["sha"],
                GITHUB_RUN_NUMBER="6",
                GITHUB_WORKFLOW_REF="example@main",
            ),
        )
        posted = api.call_args.kwargs["body"]["body"]
        self.assertEqual(state(posted), state(old))
        self.assertIn("hobby-failure:", posted)
        self.assertIn("Pass 2", self.analyze(posted, dict(EMPTY, resolutions=[RESOLVED])))

    def test_original_pair_survives_unverified_rebase(self):
        old = self.first(BUG)
        unresolved = self.analyze(old, files=[file("other.py")])
        self.assertIn("**INCOMPLETE**", unresolved)
        paths = []

        def fetch(path):
            if path.startswith("/compare/"):
                paths.append(path)
                return {"merge_base_commit": {"sha": BASE}}
            return get(path)

        body = self.analyze(unresolved, files=[file("other.py")], fetch=fetch)
        self.assertIn(f"/compare/{BASE}...{HEAD}?per_page=1", paths)
        self.assertIn("file reverted", body)

    def test_caller_evidence_respects_expanded_context(self):
        def fetch(path):
            if path.startswith("/git/trees/"):
                return {
                    "truncated": False,
                    "tree": [{"path": "main.py", "type": "blob", "mode": "100644", "size": 40}],
                }
            if path.startswith("/contents/main.py"):
                return {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(b"fmt.render(value)").decode(),
                }
            return get(path)

        old = self.first(BUG)
        self.analyze(old, fetch=fetch)
        related = self.data["context"]["supplement"]["related"]
        self.assertTrue(any(x["path"] == "main.py" and x["kind"] == "caller" for x in related))
        self.analyze(old, fetch=fetch, EXPANDED_CONTEXT="false")
        self.assertNotIn("main.py", str(self.data))

    def test_current_nearby_line_must_actually_be_supplied(self):
        old = self.first(BUG)
        proof = dict(EMPTY, resolutions=[dict(RESOLVED, line=2)])

        def fetch(path):
            if path.startswith("/contents/fmt.py"):
                return {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(b"guard()\nreturn 2").decode(),
                }
            return get(path)

        self.assertIn("Resolved at fmt.py:2", self.analyze(old, proof, fetch=fetch))
        self.assertIn("**INCOMPLETE**", self.analyze(old, proof))
