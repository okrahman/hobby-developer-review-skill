"""Synthetic fixtures only. No network, model, or comment publication."""

import base64
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from test_review import CONFIG, HEAD, PR, comparison, completion, file, get

from automation import context, redaction, review, workflows


def added(path, text):
    rows = text.split("\n")
    return dict(
        file(path),
        status="added",
        changes=len(rows),
        patch=f"@@ -0,0 +1,{len(rows)} @@\n+" + "\n+".join(rows),
    )


class Redaction(unittest.TestCase):
    def test_yaml_values(self):
        for scalar in (
            "'sample-one\n    sample-two'",
            '"sample-one\n    sample-two"',
            "'sample-one''s\n    sample-two'",
            '"sample-one\\"\n    sample-two"',
            "sample-one\n    sample-two",
            "|2- # comment\n    sample-one\n    sample-two",
            ">+2\n    sample-one\n    sample-two",
            "\n    nested: sample-one\n    other: sample-two",
        ):
            with self.subTest(scalar=scalar):
                text = f'env:\n  "MY_API_KEY": {scalar}\n  PUBLIC: visible'
                safe = redaction.redact_yaml(text)
                self.assertNotIn("sample-", safe)
                self.assertIn("PUBLIC: visible", safe)
                self.assertEqual(safe.count("\n"), text.count("\n"))
                result = context.select([added("config.yaml", text)], 1, 1000)
                self.assertNotIn("sample-", result.patches[0])
                self.assertEqual(
                    result.locations["config.yaml"], set(range(1, len(text.splitlines()) + 1))
                )

    def test_aliases_keep_source_spans_without_expanding(self):
        text = "defaults: &base {token: hidden, public: visible}\ncopy: *base\nagain: *base"
        result = context.select([added("job.yml", text)], 1, 1000)
        self.assertFalse(result.gaps)
        self.assertNotIn("hidden", result.patches[0])
        self.assertEqual(result.patches[0].count("visible"), 1)
        self.assertIn("+again: *base", result.patches[0])
        self.assertEqual(result.locations["job.yml"], {1, 2, 3})
        for suffix in ("token: *base", "token: [*base]", "*base: val", "<<: *base", "x: *bad"):
            with self.subTest(suffix=suffix):
                self.assertIsNone(redaction.safe_source("job.yml", "value: &base data\n" + suffix))

    def test_anchor_in_first_hunk_checks_unseen_tail(self):
        change = dict(file("job.yml"), patch="@@ -1 +1 @@\n-x: &a old\n+x: &a new")
        result = context.select(
            [change], 1, 1000, yaml_head=lambda _: "x: &a new\ntoken: *a"
        )
        self.assertFalse(result.patches)
        self.assertTrue(result.gaps)

    @patch("automation.review.summary")
    def test_file_and_eligible_coverage(self, summary):
        files = [added(f"x{i}.py", "ok") for i in range(40)]
        files.extend(added(f"ABC-42/job{i}.yaml", "bad: *unknown") for i in range(13))
        budget = context.select(files, 53, 0)
        body = review.coverage_report(budget, True)
        self.assertIn("Full file coverage: 75.5%", body)
        self.assertIn("Eligible coverage: 100%", body)
        self.assertIn("job12.yaml — Patch withheld", body)
        self.assertNotIn("ABC-42", body + str(summary.call_args_list))
        self.assertEqual(review.verdict([], budget.gaps), "INCOMPLETE")
        hidden = context.select([added(".env", "private")], 1, 0)
        self.assertNotIn(".env", review.coverage_report(hidden, False))

    def test_incomplete_anchored_file_is_withheld(self):
        item = dict(added("job.yml", "x: &a value"), changes=2)
        budget = context.select([item], 1, 0)
        self.assertFalse(budget.patches)
        self.assertIn("Incomplete patch from GitHub", budget.gaps)

    @patch("automation.review.summary")
    def test_exclusions_yield_to_findings_and_metrics(self, summary):
        budget = context.select([added("job.py", "ok")], 1, 0)
        budget.exclusions = [(f"job{i}.yaml", "unavailable") for i in range(100)]
        coverage = review.coverage_report(budget, False) + "  \nDuration: 2s"
        findings = [dict(
            path="job.py", line=1, severity="Medium", confidence="Proven",
            failure="é" * 700, impact="y" * 1400, fix="z" * 1450,
        )] * 10
        decision, body = review.render(
            "release", HEAD, dict(findings=findings, gaps=[]), budget.locations, [], None,
            coverage=coverage,
        )
        self.assertEqual(decision, "FIX RECOMMENDED")
        self.assertLessEqual(len(body.encode()), 45000)
        self.assertEqual(body.count("Suggested fix"), 10)
        self.assertIn("Duration: 2s", body)
        self.assertNotIn("job99.yaml", body)
        self.assertIn("job99.yaml", str(summary.call_args_list))

    def test_sibling_fields_preserved(self):
        for text in ("token:\npublic: visible", "env: {token: sample-key, public: visible}"):
            safe = redaction.redact_yaml(text)
            self.assertIn("public: visible", safe)
            self.assertNotIn("sample-key", safe)

    def test_ambiguous_code_cannot_pass_as_complete(self):
        item = added("test.py", "token:\ncompute_total()")
        result = context.select([item, file()], 2, 500)
        self.assertEqual(result.uncertain, 1)
        self.assertEqual(review.verdict([], result.gaps), "INCOMPLETE")

    def test_unsafe_sources_withheld(self):
        for text in (
            'token: "unclosed',
            "loop: &a [*a]",
            "[" * 80 + "]" * 80,
            "a: " + "x" * 200000,
            "-----BEGIN " + "PRIVATE KEY-----",
        ):
            notes = set()
            self.assertIsNone(workflows.excerpt(text, "job.yml", 3000, notes))
            self.assertTrue(notes)
        with patch.dict(sys.modules, {"yaml": None}):
            notes = set()
            self.assertIsNone(workflows.excerpt("key: value", "job.yml", 3000, notes))
            self.assertTrue(notes)
            self.assertTrue(context.select([added("a.yml", "key: value")], 1, 500).gaps)

    def test_comments_and_hunk_boundaries(self):
        for path, comment in [
            ("sample.py", "#"),
            ("build.sh", "#"),
            ("job.yaml", "#"),
            ("main.js", "//"),
            ("main.ts", "//"),
            ("other.js", "/*"),
        ]:
            row = "public: visible" if path.endswith("yaml") else "compute_total()"
            text = f"{comment} password: synthetic-value\n{comment} token:\n{row}"
            result = context.select([added(path, text)], 1, 1000)
            self.assertIn("+" + row, result.patches[0])
            self.assertNotIn("synthetic-value", result.patches[0])
            self.assertEqual(result.gaps, [])
        raw = "@@ -1 +1 @@\n-# secret:\n+token:\n@@ -10 +10 @@\n-old()\n+new()"
        self.assertIn("-old()\n+new()", redaction.redact(raw, diff=True))

    def test_diff_reconstructs_both_sides_and_preserves_citations(self):
        raw = "@@ -3,2 +3,2 @@ sample-heading\n-  sample-old\n+  sample-new\n   last'"
        item = dict(file("a.yml"), patch=raw)
        head = "token: 'sample-start\n  middle\n  sample-new\n  last'\npublic: visible"
        result = context.select([item], 1, 500, yaml_head=lambda _: head)
        self.assertFalse(result.gaps)
        self.assertEqual(result.locations, {"a.yml": {3}})
        self.assertNotIn("sample-", result.patches[0])
        self.assertNotIn("last", result.patches[0])
        for unavailable in (None, lambda _: "unrelated: text"):
            partial = context.select([item, file()], 2, 500, yaml_head=unavailable)
            self.assertEqual(partial.uncertain, 1)
            self.assertEqual(review.verdict([], partial.gaps), "INCOMPLETE")
            self.assertNotIn("a.yml", partial.locations)

    def test_pinned_yaml_reads_bounded_across_reselection(self):
        files = [
            dict(file(f"c{i}.yaml"), patch="@@ -2 +2 @@\n-value: old\n+value: new")
            for i in range(65)
        ]
        files.append(file("big.py", "x" * 50000))
        reads = []

        def fetch(path):
            if path.startswith("/compare/"):
                return comparison(files)
            if path.startswith("/contents/c"):
                reads.append(path)
                return dict(
                    type="file",
                    encoding="base64",
                    content=base64.b64encode(b"name: demo\nvalue: new").decode(),
                )
            return get(path)

        with (
            patch("automation.review.request") as send,
            patch("automation.review.summary") as report,
        ):
            review.analyze(
                fetch,
                dict(PR, changed_files=len(files)),
                dict(CONFIG, BUDGET_PREVIEW="true", MAX_INPUT_TOKENS=12000),
            )
        self.assertEqual(len(reads), 64)
        self.assertEqual(len(set(reads)), 64)
        self.assertTrue(all(path.endswith("?ref=" + HEAD) for path in reads))
        self.assertIn("YAML snapshot read limit reached", str(report.call_args_list))
        self.assertIn("Uncertain patches withheld: 1", str(report.call_args_list))
        self.assertIn("Input token budget reached", str(report.call_args_list))
        send.assert_not_called()

    def test_workflow_context_end_to_end(self):
        caller = ".github/workflows/main.yml"
        local = ".github/workflows/reusable.yml"
        text = f"jobs:\n  local:\n    uses: ./{local}"
        target = 'env:\n  API_KEY: "sample-private\n    sample-continuation"\n  PUBLIC: visible'
        files = [added(caller, text), added("config.yaml", target)]

        def fetch(path):
            if path.startswith("/compare/"):
                return comparison(files)
            if "/git/trees/" in path:
                return {"tree": [], "truncated": False}
            for name, source in [(caller, text), (local, target)]:
                if path == f"/contents/{name}?ref={HEAD}":
                    return dict(
                        type="file",
                        encoding="base64",
                        content=base64.b64encode(source.encode()).decode(),
                    )
            return get(path)

        with (
            patch("automation.review.request", return_value=completion()) as send,
            patch("automation.review.summary") as report,
            redirect_stdout(io.StringIO()) as out,
        ):
            comment = review.analyze(
                fetch, dict(PR, changed_files=2), dict(CONFIG, EXPANDED_CONTEXT="true")
            )
        send.assert_called_once()
        payload = send.call_args.args[2]
        evidence = json.loads(payload["messages"][1]["content"])
        excerpt = evidence["context"]["supplement"]["related"][0]
        self.assertEqual(excerpt["path"], local)
        self.assertIn("PUBLIC: visible", excerpt["text"])
        self.assertIn("CLEAR", comment)
        self.assertIn("Masked diff rows", str(report.call_args_list))
        for value in (str(payload), comment, str(report.call_args_list), out.getvalue()):
            self.assertNotIn("sample-", value)

        target = 'env: {token: "sample-private'
        with patch("automation.review.request", return_value=completion()) as send:
            comment = review.analyze(
                fetch, dict(PR, changed_files=2), dict(CONFIG, EXPANDED_CONTEXT="true")
            )
        self.assertIn("Reusable workflow unavailable", comment)
        self.assertIn("CLEAR", comment)
        self.assertNotIn("sample-private", str(send.call_args))
