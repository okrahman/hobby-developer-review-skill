"""Exercise the actual serialized messages without sending them."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml
from test_review import CONFIG, HEAD, PR, REPO, completion, file, get

from automation import context, review, workflows
from automation.budget import InputBudget
from automation.supplement import Supplement


class ReviewCase(unittest.TestCase):
    def run_case(self, files, **kwargs):
        def fetch(path):
            return files if "/files?" in path else get(path)

        with (
            patch("automation.review.summary") as summary,
            patch("automation.review.request", return_value=completion()) as send,
            redirect_stdout(io.StringIO()),
        ):
            body = review.analyze(fetch, dict(PR, changed_files=len(files)), dict(CONFIG, **kwargs))
        self.assertLessEqual(send.call_count, 1)
        messages = send.call_args.args[2]["messages"] if send.called else []
        return body, messages, str(summary.call_args_list)


class InputTests(ReviewCase):
    def test_inputs(self):
        root = Path(__file__).resolve().parents[1]
        spec = yaml.load(
            (root / ".github/workflows/review.yml").read_text(), Loader=yaml.BaseLoader
        )
        inputs = spec["on"]["workflow_call"]["inputs"]
        env = spec["jobs"]["analyze"]["steps"][-1]["env"]
        for key, default in [
            ("max_input_tokens", "0"),
            ("context_window_tokens", "0"),
            ("reserved_output_tokens", "8192"),
        ]:
            self.assertEqual(inputs[key]["default"], default)
            self.assertIn("inputs." + key, env[key.upper()])
        self.assertEqual(InputBudget.load(CONFIG).effective, 0)
        self.assertEqual(InputBudget(80000, 60000, 10000).effective, 45000)
        self.assertEqual(InputBudget(80000, 128000, 8192).effective, 72000)

    def test_invalid_and_tiny_budgets(self):
        for settings in [
            dict(MAX_INPUT_TOKENS="-1"),
            dict(MAX_INPUT_TOKENS="1.5"),
            dict(CONTEXT_WINDOW_TOKENS=60000),
            dict(MAX_INPUT_TOKENS=100, CONTEXT_WINDOW_TOKENS=8192),
            dict(RESERVED_OUTPUT_TOKENS=-1),
            dict(MAX_INPUT_TOKENS=1),
        ]:
            with self.subTest(settings=settings):
                body, messages, summary = self.run_case([file()], **settings)
                self.assertFalse(messages)
                self.assertIn("INCOMPLETE", body)
                self.assertIn(
                    "INPUT_BUDGET_TOO_SMALL"
                    if settings == {"MAX_INPUT_TOKENS": 1}
                    else "CONFIGURATION_ERROR",
                    summary,
                )

    def test_serialized_input_and_preview(self):
        files = [file("large.py", '😊"\\' * 6000), file("small.py")]
        body, messages, summary = self.run_case(files, MAX_INPUT_TOKENS=12000)
        self.assertIn("Input token budget reached", body)
        self.assertIn("INCOMPLETE", body)
        self.assertIn("large.py", body)
        self.assertEqual(len(messages), 2)
        data = json.loads(messages[1]["content"])
        self.assertEqual(len(data["patches"]), 1)
        self.assertIn("small.py", data["patches"][0])
        count = (sum(len(m["content"].encode()) for m in messages) + 2) // 3
        self.assertLessEqual(count, 10800)
        for output in [body, summary]:
            self.assertIn(f"Estimated input tokens: {count:,}", output)
        preview, sent, report = self.run_case(files, MAX_INPUT_TOKENS=12000, BUDGET_PREVIEW=True)
        self.assertIsNone(preview)
        self.assertFalse(sent)
        self.assertIn(f"Estimated input tokens: {count:,}", report)

    def test_drop_related_before_patch(self):
        supplement = Supplement(related=[dict(kind="test", text="x" * 40000, start=1, path="t.py")])
        with patch("automation.review.collect", return_value=supplement):
            body, messages, _ = self.run_case([file()], MAX_INPUT_TOKENS=12000)
        self.assertIn("Related context reduced", body)
        self.assertEqual(len(json.loads(messages[1]["content"])["patches"]), 1)
        self.assertEqual(supplement.related, [])

    def test_risk_order_and_whole_hunks(self):
        large = "@@ -1 +1 @@\n-old\n+" + "x" * 500
        short = "@@ -7 +8 @@\n-old\n+new"
        item = dict(file("auth.py"), patch=large + "\n" + short, changes=4)
        result = context.select([file("a.md"), item], 2, 1000, patch_bytes=65)
        self.assertEqual(result.patches, ["modified auth.py\n" + short])
        self.assertEqual(result.locations, {"auth.py": {8}})
        self.assertEqual(result.partial, 1)
        self.assertEqual(result.gaps, ["Input token budget reached"])

    def test_github_cut_off_inside_hunk(self):
        item = file()
        item["patch"] += "\n@@ -7 +8,2 @@\n-old\n+unfinished"
        item["changes"] = 5
        result = context.select([item], 1, 1000)
        self.assertEqual(result.partial, 1)
        self.assertEqual(result.locations, {"fmt.py": {1}})
        self.assertNotIn("unfinished", result.patches[0])
        self.assertIn("Incomplete patch from GitHub", result.gaps)

    def test_sensitive_path_never_reported(self):
        body, _, report = self.run_case([file("secret-personal.pem"), file()])
        self.assertNotIn("secret-personal", body + report)
        self.assertIn("Sensitive omissions: 1", body)
        self.assertIn("INCOMPLETE", body)


class EvidenceTests(ReviewCase):
    def test_yaml_scalars(self):
        for marker in ("|2", ">2-", "|+2", "| # comment", ">- # comment", ">9+ # note"):
            with self.subTest(marker=marker):
                source = f"token: {marker}\n          opaque-one\n\n          opaque-two\npublic: visible"
                excerpt = workflows.excerpt(source, "test.yml", 4000, set())
                self.assertNotIn("opaque", excerpt["text"])
                self.assertIn("public: visible", excerpt["text"])
                raw = f"@@ -1,3 +1,3 @@\n token: {marker}\n-          opaque-one\n+          opaque-two\n public: visible"
                safe = context.redact(raw, diff=True)
                self.assertNotIn("opaque", safe)
                self.assertIn("public: visible", safe)
                self.assertEqual(context.changed_lines(safe), ({2}, 2))

    def test_scoped_check_links_and_static_commands(self):
        link = f"https://github.com/{REPO}/actions/runs/42/job/17"
        runs = [
            dict(id=17, head_sha=HEAD, conclusion="success", name="unit", html_url=url)
            for url in (link, link + "?extra", link.replace(REPO, "wrong/project"))
        ]
        checks = review.checks_for(lambda _: {"check_runs": runs}, HEAD, REPO)
        self.assertEqual(checks["head_sha"], HEAD)
        self.assertEqual([r.get("url") for r in checks["runs"]], [link, None, None])
        self.assertIn(link, review.ci_report(checks))
        item = dict(
            file(".github/workflows/test.yml"),
            status="added",
            changes=4,
            patch="@@ -0,0 +1,4 @@\n+jobs:\n+  test:\n+    steps:\n+      - run: python3 -m unittest discover -s tests",
        )
        body, messages, _ = self.run_case([item])
        self.assertIn("Configured commands (execution unverified)", body)
        self.assertIn("python3 -m unittest", messages[1]["content"])
        self.assertIn(HEAD, messages[1]["content"])

    def test_only_step_commands_are_reported(self):
        source = """name: |
  npm test
env:
  NOTE: |
    cargo test
on:
  workflow_dispatch:
    inputs:
      sample:
        default: go test
jobs:
  check:
    steps:
      - name: pytest
        run: npm run test
      - run: |
          # npm test
          python3 -m pytest
          node --test
      - uses: org/action@v1
        with:
          run: go test
"""
        self.assertEqual(
            workflows.run_commands(source), ["npm run test", "python3 -m pytest", "node --test"]
        )
        for fragment in (
            "run: pytest",
            "jobs: [",
            "jobs: {a: {steps: [{run: pytest, run: npm test}]}}",
            "jobs: {a: {steps: [{uses: abc, run: pytest}]}}",
        ):
            self.assertEqual(workflows.run_commands(fragment), [])

    def test_incomplete_workflow_evidence_omits_claims(self):
        path = ".github/workflows/test.yml"
        item = file(path, "  run: npm test")
        body, messages, _ = self.run_case([item])
        self.assertNotIn("Configured commands", body)
        self.assertNotIn("configured_test_commands_unverified", messages[1]["content"])
        budget = context.select([item], 1, 1000)
        source = "jobs:\n  check:\n    steps:\n      - run: npm test"
        example = dict(kind="workflow", path=path, start=1, text=source)
        self.assertEqual(workflows.configured_commands(budget, None, {path: source}), ["npm test"])
        supplement = Supplement(related=[example])
        self.assertEqual(workflows.configured_commands(budget, supplement, {}), ["npm test"])
        supplement.notes.add("Reusable workflow truncated")
        self.assertFalse(workflows.configured_commands(budget, supplement, {}))
        supplement.notes.clear()
        example["start"] = 8
        self.assertFalse(workflows.configured_commands(budget, supplement, {}))
