"""Offline release scenarios with synthetic data."""

import base64
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from test_budgets import http, sized_file
from test_input_budget import ReviewCase
from test_review import BASE, CONFIG, HEAD, PR, completion, file, get

from automation import context, models, recovery, review
from automation.budget import InputBudget
from automation.supplement import Supplement

SOL = dict(API_BASE_URL="https://api.openai.com/v1", MODEL="gpt-6.2-sol")


class FullReview(ReviewCase):
    def test_hermes_shape(self):
        files = [
            sized_file(f"src/f{i}.py", n) for i, n in enumerate([7000, 42300, 17800, 102, 97246])
        ]
        files[0] = sized_file(".github/workflows/example.yml", 7000)
        files[-1] = sized_file("test.py", 97246)
        body, messages, summary = self.run_case(files, MAX_DIFF_CHARS=0, **SOL)
        self.assertIn("Full: 5", body)
        self.assertIn("164,448", summary)
        self.assertIn("100%", body)
        self.assertIn("Release", body)
        self.assertIn("Estimated cost: $0.0006", body)
        self.assertIn("Timeout: 600s", body)
        self.assertEqual(len(json.loads(messages[1]["content"])["patches"]), 5)
        _, messages, summary = self.run_case(files, MAX_DIFF_CHARS=0, BUDGET_PREVIEW="true", **SOL)
        self.assertFalse(messages)
        self.assertIn("Projected review", summary)

    def test_priority_and_omitted_criteria(self):
        ticket = dict(id="G1", criteria={"G1.1": "a" * 30000})
        with patch("automation.review.collect", return_value=Supplement(tickets=[ticket])):
            body, messages, _ = self.run_case([file()], MAX_INPUT_TOKENS=9000)
        self.assertIn("Unverified", body)
        self.assertIn("INCOMPLETE", body)
        self.assertIn("Full: 1", body)
        self.assertNotIn("a" * 1000, messages[1]["content"])

    def test_escalation(self):
        for mode, line, expected in [
            ("release", 1, True),
            ("risk", 5, False),
            ("deep", 1, False),
            ([], 1, False),
        ]:
            result = dict(
                findings=[],
                gaps=[],
                recommended_mode=mode,
                escalation_reason=dict(path="fmt.py", line=line, reason="migration changes"),
            )
            with patch("automation.review.request", return_value=completion(result)) as send:
                body = review.analyze(get, PR, CONFIG)
            self.assertEqual("Quick → Release" in body, expected)
            self.assertIn("CLEAR", body)
            send.assert_called_once()

    def test_deadline(self):
        with patch("automation.review.time.monotonic", return_value=1) as clock:

            def slow(*args, **kwargs):
                self.assertEqual(kwargs["timeout"], 600)
                clock.return_value = 121
                return completion()

            with (
                patch("automation.review.request", side_effect=slow),
                patch("automation.review.signal.setitimer") as timer,
            ):
                body = review.analyze(get, PR, CONFIG)
                self.assertIn("Duration: 120.0s", body)
                self.assertEqual(timer.call_args_list[0].args[1], 600)
                self.assertEqual(timer.call_args_list[-1].args[1], 0)
        for error, code in [
            (TimeoutError(), "REQUEST_TIMEOUT"),
            (http(504), "PROVIDER_TIMEOUT"),
        ]:
            with patch("automation.review.request", side_effect=error) as send:
                body = review.analyze(get, PR, CONFIG)
            self.assertIn(code, body)
            self.assertIn("Cost unavailable", body)
            send.assert_called_once()
        for n in (0, 1201):
            self.assertFalse(self.run_case([file()], MODEL_TIMEOUT_SECONDS=n)[1])

    def test_capacity_cost_and_privacy(self):
        self.assertEqual(InputBudget.load(SOL).effective, 829800)
        self.assertEqual(InputBudget.load(dict(CONTEXT_WINDOW_TOKENS=60000)).effective, 46627)
        model = models.lookup(SOL)
        self.assertEqual(model.estimate(272000, 1000), Decimal("0.554"))
        self.assertEqual(model.estimate(272001, 1000), Decimal("1.103004"))
        usage = dict(
            prompt_tokens=100000,
            completion_tokens=10000,
            prompt_tokens_details=dict(cached_tokens=20000, cache_write_tokens=10000),
            completion_tokens_details=dict(reasoning_tokens=2000),
            cost=2.1137,
        )
        self.assertIn("$0.2670", models.usage_report(SOL, usage, print))
        self.assertIn("unavailable", models.usage_report(SOL, dict(usage, prompt_tokens=1), print))
        cfg = dict(CONFIG, API_BASE_URL="https://openrouter.ai/api/v1")
        with (
            patch("automation.review.summary") as log,
            patch(
                "automation.review.request",
                return_value=dict(completion(), usage=usage),
            ),
        ):
            body = review.analyze(get, PR, cfg)
        self.assertIn("2.1137", str(log.call_args_list))
        self.assertNotIn("2.1137", body)
        self.assertIn("Estimated cost unavailable", body)

    def test_skip_oversized_row_and_restore_criteria(self):
        item = dict(file(), patch="@@ -0,0 +1,2 @@\n+" + "x" * 60000 + "\n+short")
        ticket = dict(id="G1", criteria={"G1.1": "Keep this criterion"})
        with patch("automation.review.collect", return_value=Supplement(tickets=[ticket])):
            body, messages, _ = self.run_case([item], MAX_INPUT_TOKENS=9000)
        data = json.loads(messages[1]["content"])
        self.assertIn("+short", data["patches"][0])
        self.assertEqual(context.changed_lines(data["patches"][0])[0], {2})
        self.assertIn("Keep this criterion", messages[1]["content"])
        self.assertIn("Partial: 1", body)
        self.assertIn("INCOMPLETE", body)

    def test_partial(self):
        item = dict(
            file(),
            patch="@@ -0,0 +20,100 @@\n" + "\n".join(["+abc"] * 100),
            changes=100,
        )
        budget = context.select([item], 1, 110)
        lines = budget.locations["fmt.py"]
        self.assertEqual(min(lines), 20)
        self.assertEqual(len(lines), budget.patches[0].count("+abc"))
        self.assertIn("Diff limit reached", budget.gaps)


class Recovery(unittest.TestCase):
    def test_blobs(self):
        merge = "d" * 40

        def fetch(path):
            if path == f"/compare/{BASE}...{HEAD}?per_page=1":
                return dict(merge_base_commit=dict(sha=merge))
            if path.startswith("/git/trees/"):
                ref = path.split("/")[3].split("?")[0]
                self.assertIn(ref, (merge, HEAD))
                data = blobs[ref]
                return dict(
                    tree=[
                        dict(
                            path=name,
                            sha=ref,
                            mode="100644",
                            type="blob",
                            size=len(data),
                        )
                        for name in ("fmt.py", "old.py")
                    ]
                )
            ref = path.split("/")[-1]
            return dict(
                sha=ref,
                encoding="base64",
                content=base64.b64encode(blobs[ref]).decode(),
            )

        for status in ("added", "removed", "modified", "renamed"):
            blobs = {merge: b"before\n", HEAD: b"after\n"}
            item = dict(
                file(),
                patch=None,
                status=status,
                changes=1 if status in ("added", "removed") else 2,
            )
            if status == "renamed":
                item["previous_filename"] = "old.py"
            recovery.recover([item], PR, fetch)
            self.assertTrue(item["reconstructed"])
            budget = context.select([item], 1, 0)
            self.assertFalse(budget.gaps)
            self.assertEqual(budget.locations["fmt.py"], set() if status == "removed" else {1})
        for name, data in [
            (".env", b"secret"),
            ("fmt.py", b"\0"),
            ("fmt.py", b"x" * (2**20 + 1)),
            ("fmt.py", b"-----BEGIN " + b"PRIVATE KEY-----"),
        ]:
            blobs[HEAD] = data
            item = dict(file(name), patch=None)
            recovery.recover([item], PR, fetch)
            self.assertIsNone(item["patch"])
