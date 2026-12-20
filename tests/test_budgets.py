"""Synthetic PR, evidence and responses. No live provider or ticket calls."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import yaml
from test_review import CONFIG, EMPTY, PR, comparison, completion, file, get

from automation import context, review
from automation.supplement import Supplement

PRIVATE = "private detail that must not escape"


def sized_file(path, chars):
    item = file(path, "")
    overhead = len(item["patch"]) + len(f"modified {path}\n")
    item["patch"] += "x" * (chars - overhead)
    return item


def criteria():
    return Supplement(
        tickets=[
            dict(id=f"L{n}", criteria={f"L{n}.{i}": PRIVATE for i in range(1, count + 1)})
            for n, count in [(1, 6), (2, 4)]
        ]
    )


class Budgets(unittest.TestCase):
    def test_dyson_sized_preview_and_live(self):
        files = [sized_file(f"src/checkpoint/{i}.rs", 9000) for i in range(11)]
        files.append(sized_file("src/checkpoint/retry.rs", 8851))
        pr = dict(PR, changed_files=12)

        def fetch(path):
            if path.startswith("/compare/"):
                return comparison(files)
            return pr if path == "/pulls/7" else get(path)

        with (
            tempfile.TemporaryDirectory() as folder,
            patch("automation.review.collect", return_value=criteria()),
            patch("automation.review.request", return_value=completion()) as send,
            patch("automation.review.summary") as report,
        ):
            output = Path(folder, "output")
            config = dict(CONFIG, GITHUB_OUTPUT=output, BUDGET_PREVIEW="true", REVIEW_API_KEY="")
            del config["MAX_DIFF_CHARS"]
            review.run_review(fetch, config)
            send.assert_not_called()
            self.assertFalse(output.exists())
            preview = str(report.call_args_list)
            for field in [
                "Initial mode: Risk",
                "Selected mode: Risk",
                "no escalation",
                "Full: 12",
                "107,851",
                "100%",
                "3,280 tokens",
                "Inference requests: 0",
                "$0.00",
            ]:
                self.assertIn(field, preview)
            self.assertNotIn(PRIVATE, preview)
            report.reset_mock()
            review.analyze(fetch, pr, CONFIG)
            send.assert_called_once()
            messages = send.call_args.args[2]["messages"]
            self.assertIn("3,280 visible output tokens", messages[0]["content"])
            self.assertEqual(sum(map(len, json.loads(messages[1]["content"])["patches"])), 107851)
            self.assertIn("Submitted diff: 107,851", str(report.call_args_list))

    def test_boundaries_and_floors(self):
        for chars, mode in [
            (20000, "quick"),
            (20001, "quick"),
            (60001, "quick"),
            (100001, "quick"),
            (150001, "quick"),
        ]:
            with self.subTest(chars=chars):
                budget = context.select([sized_file("fmt.py", chars)], 1, 150000)
                self.assertEqual(budget.mode, mode)
                self.assertEqual(bool(budget.gaps), chars > 150000)
        self.assertEqual(context.select([file()], 1, 150000, "release").mode, "release")
        self.assertEqual(
            context.select([file(".env", "x" * 120000), file()], 2, 150000).mode, "quick"
        )

    def test_explicit_limit_and_disable(self):
        files = [sized_file("fmt.py", 100100)]
        budget = context.select(files, 1, 100000)
        self.assertLessEqual(sum(map(len, budget.patches)), 100000)
        self.assertIn("Diff limit reached", budget.gaps)
        self.assertEqual(budget.partial, 1)
        self.assertIn("[partial]", budget.patches[0])
        fixed = context.select(files, 1, 150000, adaptive=False)
        self.assertEqual(fixed.mode, "quick")
        self.assertEqual(fixed.guidance(10), "")

    def test_unknown_coverage(self):
        budget = context.select([file(), file(".env"), dict(file("other"), patch=None)], 4, 150000)
        lines = []
        budget.report(lines.append, 0, True)
        self.assertIn("Omitted: 3", " ".join(lines))
        self.assertIn("Overall coverage partial or unknown", " ".join(lines))

    def test_workflow_preview_contract(self):
        root = Path(__file__).resolve().parents[1]
        w = yaml.load((root / ".github/workflows/review.yml").read_text(), Loader=yaml.BaseLoader)
        inputs = w["on"]["workflow_call"]["inputs"]
        self.assertEqual(inputs["max_diff_chars"]["default"], "0")
        self.assertEqual(inputs["max_output_tokens"]["default"], "0")
        env = w["jobs"]["analyze"]["steps"][-1]["env"]
        self.assertIn("inputs.max_output_tokens", env["MAX_OUTPUT_TOKENS"])
        self.assertEqual(inputs["adaptive_budgets"]["default"], "true")
        self.assertEqual(inputs["budget_preview"]["default"], "false")
        self.assertIn("inputs.budget_preview == false", w["jobs"]["publish"]["if"])
        for path in (root / "examples").glob("*.yml"):
            caller = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            self.assertIn("budget_preview", caller["on"]["workflow_dispatch"]["inputs"])
            self.assertIn(
                "inputs.budget_preview", caller["jobs"]["review"]["with"]["budget_preview"]
            )
            self.assertNotIn("max_output_tokens", path.read_text())


def http(status, code=None):
    return HTTPError(
        "https://example.com",
        status,
        PRIVATE,
        {},
        io.BytesIO(json.dumps({"error": {"code": code, "message": PRIVATE}}).encode()),
    )


class Diagnostics(unittest.TestCase):
    def test_categories_and_redaction(self):
        malformed = completion()
        malformed["choices"][0]["message"]["content"] = PRIVATE
        for reply, category in [
            (http(401), "AUTHENTICATION_FAILED"),
            (http(429), "RATE_LIMITED"),
            (http(503), "PROVIDER_UNAVAILABLE"),
            (URLError(TimeoutError(PRIVATE)), "REQUEST_TIMEOUT"),
            (http(400, "context_length_exceeded"), "CONTEXT_LIMIT"),
            ({"choices": [{"finish_reason": "length"}]}, "OUTPUT_TOKEN_LIMIT"),
            (
                {"choices": [{"finish_reason": "stop", "message": {"refusal": PRIVATE}}]},
                "MODEL_REFUSAL",
            ),
            (malformed, "INVALID_JSON"),
            (completion({"invalid": PRIVATE}), "INVALID_REVIEW_SCHEMA"),
            ({}, "MISSING_RESPONSE"),
            (http(422), "CONFIGURATION_ERROR"),
            (OSError(PRIVATE), "UNKNOWN_ERROR"),
        ]:
            with (
                self.subTest(category=category),
                patch("automation.review.request", side_effect=[reply]) as send,
                patch("automation.review.summary") as summary,
                redirect_stdout(io.StringIO()) as out,
            ):
                body = review.analyze(get, PR, CONFIG)
                send.assert_called_once()
                self.assertIn(category, body)
                self.assertIn(category, str(summary.call_args_list))
                self.assertIn("::warning::", out.getvalue())
                self.assertNotIn(PRIVATE, body + str(summary.call_args_list) + out.getvalue())

    def test_failed_vs_unverified_and_warning(self):
        with (
            patch("automation.review.collect", return_value=criteria()),
            patch(
                "automation.review.request", side_effect=[TimeoutError(), completion(EMPTY)]
            ) as send,
            redirect_stdout(io.StringIO()) as out,
        ):
            failed = review.analyze(get, PR, CONFIG)
            completed = review.analyze(get, PR, CONFIG)
            self.assertEqual(failed.count("Not assessed"), 10)
            self.assertEqual(completed.count("Unverified"), 10)
            self.assertEqual(out.getvalue().count("::warning::"), 2)
            self.assertNotIn(PRIVATE, failed + completed + out.getvalue())
            self.assertEqual(send.call_count, 2)

    def test_positive_limit_and_usage(self):
        result = completion()
        result["usage"]["completion_tokens_details"] = {"reasoning_tokens": 17}
        with (
            patch("automation.review.request", return_value=result) as send,
            patch("automation.review.summary") as summary,
            redirect_stdout(io.StringIO()) as out,
        ):
            body = review.analyze(get, PR, dict(CONFIG, MAX_OUTPUT_TOKENS="512"))
            request = send.call_args.args[2]
            self.assertEqual(request["max_tokens"], 512)
            self.assertNotIn("max_completion_tokens", request)
            self.assertIn("512 visible output tokens", request["messages"][0]["content"])
            self.assertNotIn("Exceed this suggestion", request["messages"][0]["content"])
            self.assertIn("CLEAR", body)
            self.assertNotIn("::warning::", out.getvalue())
            self.assertIn("API output limit: 512 tokens", str(summary.call_args_list))
            self.assertIn("reasoning_tokens: 17", str(summary.call_args_list))
            self.assertIn("Duration:", str(summary.call_args_list))

    def test_output_limit_by_endpoint_independent_of_mode(self):
        for url, field in [
            ("https://api.openai.com/v1/", "max_completion_tokens"),
            ("https://openrouter.ai/api/v1", "max_tokens"),
            ("https://example.com/v1", "max_tokens"),
        ]:
            for value in (None, 0, "8192"):
                cfg = dict(CONFIG, API_BASE_URL=url, ADAPTIVE_BUDGETS="false")
                if value is not None:
                    cfg["MAX_OUTPUT_TOKENS"] = value
                with (
                    self.subTest(url=url, value=value),
                    patch("automation.review.request", return_value=completion()) as send,
                ):
                    self.assertIn("CLEAR", review.analyze(get, PR, cfg))
                    send.assert_called_once()
                    payload = send.call_args.args[2]
                    extras = {k: v for k, v in payload.items() if k not in ("model", "messages")}
                    self.assertEqual(extras, {field: 8192} if value else {})

    def test_invalid_limits_never_send_or_retry_uncapped(self):
        for value in ("-1", "3.5", "private-invalid-value", "20000"):
            cfg = dict(
                CONFIG,
                MAX_OUTPUT_TOKENS=value,
                MAX_INPUT_TOKENS="10000",
                CONTEXT_WINDOW_TOKENS="20000",
            )
            with self.subTest(value=value), patch("automation.review.request") as send:
                body = review.analyze(get, PR, cfg)
                self.assertIn("CONFIGURATION_ERROR", body)
                self.assertNotIn("private-invalid-value", body)
                send.assert_not_called()
        result = {"choices": [{"finish_reason": "length"}]}
        with patch("automation.review.request", return_value=result) as send:
            body = review.analyze(get, PR, dict(CONFIG, MAX_OUTPUT_TOKENS=32))
            self.assertIn("OUTPUT_TOKEN_LIMIT", body)
            send.assert_called_once()

    def test_preview_reports_cap_and_reserves_context(self):
        cfg = dict(
            CONFIG,
            BUDGET_PREVIEW="true",
            MAX_OUTPUT_TOKENS="12000",
            MAX_INPUT_TOKENS="40000",
            CONTEXT_WINDOW_TOKENS="40000",
        )
        with (
            patch("automation.review.request") as send,
            patch("automation.review.summary") as report,
        ):
            self.assertIsNone(review.analyze(get, PR, cfg))
            send.assert_not_called()
            self.assertIn("API output limit: 12,000 tokens", str(report.call_args_list))
            self.assertIn("Effective: 25,200", str(report.call_args_list))
