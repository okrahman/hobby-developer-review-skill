"""Offline hosted review contract. Never send fixtures to a real service."""

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml
from test_review import BASE, CONFIG, HEAD, PR, branch, completion, get

from automation import review

DEFAULTS = {k: v for k, v in CONFIG.items() if k not in ("REVIEW_MODE", "REVIEW_TURNS")}


def finding(label, **overrides):
    return {
        "severity": "Medium",
        "confidence": "Proven",
        "path": "fmt.py",
        "line": 1,
        "failure": label,
        "impact": "wrong output",
        "fix": "correct the result",
        **overrides,
    }


def report(label, **overrides):
    return completion({"findings": [finding(label, **overrides)], "gaps": []})


class HostedTurns(unittest.TestCase):
    def test_workflow_defaults_and_legacy_opt_out(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/review.yml"
        spec = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        inputs = spec["on"]["workflow_call"]["inputs"]
        env = spec["jobs"]["analyze"]["steps"][-1]["env"]
        for key, default in [("review_turns", "3"), ("review_mode", "deep")]:
            self.assertEqual(inputs[key]["default"], default)
            self.assertIn("inputs." + key, env[key.upper()])
        for value, count in [("1", 1), ("2", 0), ("4", 0), ("-1", 0)]:
            with patch.object(review, "request", return_value=completion()) as send:
                body = review.analyze(get, PR, dict(CONFIG, REVIEW_TURNS=value))
                self.assertEqual(send.call_count, count)
                self.assertIn("Quick" if count else "CONFIGURATION_ERROR", body)

    def test_shared_evidence_independent_second_pass_one_final_comment(self):
        responses = [report("first-only"), report("second-only"), report("verified")]
        responses[1]["usage"]["prompt_tokens_details"] = {"cached_tokens": 32}
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(review, "summary") as logs,
            patch.object(review, "request", side_effect=responses) as send,
        ):
            output = Path(folder) / "outputs"
            config = dict(
                DEFAULTS,
                GITHUB_OUTPUT=output,
                MAX_OUTPUT_TOKENS="900",
                MAX_INPUT_TOKENS="12000",
                API_BASE_URL="https://api.openai.com/v1",
            )
            review.run_review(get, config)
            rows = output.read_text().splitlines()
        self.assertEqual(len(rows), 4)
        values = dict(row.split("=", 1) for row in rows)
        self.assertEqual(send.call_count, 3)
        requests = [call.args[2] for call in send.call_args_list]
        a, b, c = [r["messages"] for r in requests]
        for request in requests:
            messages = request["messages"]
            self.assertEqual(messages[:2], a[:2])
            self.assertEqual(request["max_completion_tokens"], 900)
            self.assertLessEqual(
                sum(len(m["content"].encode()) for m in messages), 10800 * 3
            )
        self.assertEqual(json.loads(a[1]["content"])["mode"], "deep")
        self.assertNotEqual(a[2], b[2])
        self.assertNotIn("first-only", json.dumps(b))
        self.assertIn("Independently", b[2]["content"])
        self.assertIn("deduplicate", c[2]["content"])
        api = Mock(side_effect=[[], PR, branch(), PR, branch(), PR, {}])
        review.publish(
            api,
            dict(
                DEFAULTS,
                HEAD_SHA=values["head"],
                BASE_SHA=values["base"],
                BASE_REF_HASH=values["base_ref_hash"],
                COMMENT=values["comment"],
            ),
        )
        self.assertEqual(
            [x.kwargs.get("method") for x in api.call_args_list], [None] * 6 + ["POST"]
        )
        body = api.call_args.kwargs["body"]["body"]
        self.assertIn("verified", body)
        self.assertIn("FIX RECOMMENDED", body)
        self.assertEqual(body.count("Cached:"), 1)
        self.assertIn("Cached: 32", body)
        self.assertIn(
            "**Total** · Input tokens: 300 · Cache reads: unavailable · Cache writes: unavailable"
            " · Output tokens: 120 · Estimated cost unavailable",
            body,
        )
        for label in ("first-only", "second-only"):
            self.assertIn(label, c[2]["content"])
            self.assertNotIn(label, str(logs.call_args_list) + body)

    def test_sol_caches_the_shared_evidence_and_sums_unrounded_pass_costs(self):
        config = dict(DEFAULTS, API_BASE_URL="https://api.openai.com/v1/", MODEL="gpt-6.2-sol")
        response = completion()
        response["usage"] = {
            "prompt_tokens": 100_000,
            "completion_tokens": 40,
            "prompt_tokens_details": {"cached_tokens": 30, "cache_write_tokens": 10},
        }
        with patch.object(review, "request", return_value=response) as send:
            body = review.analyze(get, PR, config)
        self.assertEqual(send.call_count, 3)
        first = send.call_args_list[0].args[2]["messages"]
        for request in send.call_args_list:
            payload = request.args[2]
            self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})
            messages = payload["messages"]
            self.assertEqual(messages[:2], first[:2])
            block, = messages[1]["content"]
            self.assertEqual(block["type"], "text")
            self.assertEqual(block["prompt_cache_breakpoint"], {"mode": "explicit"})
            self.assertIn("patches", json.loads(block["text"]))
            self.assertIsInstance(messages[2]["content"], str)
        # Each pass costs $0.200348. Summing rounded values or repricing 300k
        # tokens as a single long-context request would give the wrong total.
        self.assertIn(
            "**Total** · Input tokens: 300,000 · Cache reads: 90 · Cache writes: 30"
            " · Output tokens: 120 · Estimated cost: $0.6010",
            body,
        )
        self.assertNotIn("assumes zero", body)

    def test_missing_cache_count_labels_only_affected_estimates(self):
        config = dict(DEFAULTS, API_BASE_URL="https://api.openai.com/v1", MODEL="gpt-6.2-sol")
        responses = [completion() for _ in range(3)]
        for response in responses:
            response["usage"]["prompt_tokens_details"] = {"cached_tokens": 0, "cache_write_tokens": 0}
        del responses[1]["usage"]["prompt_tokens_details"]["cache_write_tokens"]
        with patch.object(review, "request", side_effect=responses):
            body = review.analyze(get, PR, config)
        self.assertEqual(body.count("assumes zero for unreported cache counts"), 2)
        self.assertIn(
            "**Total** · Input tokens: 300 · Cache reads: 0 · Cache writes: unavailable"
            " · Output tokens: 120 · Estimated cost: $0.0018 (assumes zero for unreported cache counts)",
            body,
        )

    def test_cache_breakpoint_is_scoped_to_direct_sol_multi_pass(self):
        direct = dict(DEFAULTS, API_BASE_URL="https://api.openai.com/v1", MODEL="gpt-6.2-sol")
        for config in (
            dict(direct, REVIEW_TURNS="1"),
            dict(direct, MODEL="other"),
            dict(direct, API_BASE_URL="https://openrouter.ai/api/v1"),
        ):
            with patch.object(review, "request", return_value=completion()) as send:
                review.analyze(get, PR, config)
            self.assertEqual(send.call_count, int(config.get("REVIEW_TURNS", 3)))
            for request in send.call_args_list:
                payload = request.args[2]
                self.assertNotIn("prompt_cache_options", payload)
                self.assertIsInstance(payload["messages"][1]["content"], str)

    def test_missing_usage_cannot_produce_a_partial_total(self):
        for usage in (None, {"prompt_tokens": 100, "completion_tokens": -1}):
            responses = [completion(), dict(completion(), usage=usage), completion()]
            with patch.object(review, "request", side_effect=responses):
                body = review.analyze(get, PR, DEFAULTS)
            self.assertIn("**Total** · Token usage and estimated cost unavailable", body)
            self.assertNotIn("Input tokens: 200", body)

    def test_draft_reviews_check_eligibility_before_every_pass(self):
        draft = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        config = dict(DEFAULTS, DRAFT_ADVISORY_ENABLED="true")
        for after in (1, 2):
            for stale in (
                dict(draft, draft=False),
                dict(draft, state="closed"),
                dict(draft, head=dict(draft["head"], sha="d" * 40)),
                dict(draft, base=dict(draft["base"], sha="e" * 40)),
                dict(draft, base=dict(draft["base"], ref="other")),
                TimeoutError(),
            ):
                with self.subTest(after=after, stale=stale):
                    # Initial read, quiet period, then two reads per paid pass.
                    live = Mock(side_effect=[draft] * (3 + 2 * after) + [stale])
                    tip = stale["base"]["sha"] if isinstance(stale, dict) else BASE
                    refs = Mock(side_effect=[branch()] * (3 + 2 * after) + [branch(tip)])

                    def fetch(path):
                        if path == "/git/ref/heads/main":
                            return refs()
                        return live() if path == "/pulls/7" else get(path)

                    with (
                        tempfile.TemporaryDirectory() as folder,
                        patch.object(review, "_pause"),
                        patch.object(review, "request", return_value=completion()) as send,
                    ):
                        output = Path(folder) / "outputs"
                        review.run_review(fetch, dict(config, GITHUB_OUTPUT=output))
                        self.assertEqual(send.call_count, after)
                        self.assertFalse(output.exists())

    def test_current_draft_completes_deep_review_and_publishes_once(self):
        draft = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        config = dict(DEFAULTS, DRAFT_ADVISORY_ENABLED="true")
        fetch = Mock(side_effect=lambda path: draft if path == "/pulls/7" else get(path))
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(review, "_pause") as pause,
            patch.object(review, "request", return_value=completion()) as send,
        ):
            output = Path(folder) / "outputs"
            review.run_review(fetch, dict(config, GITHUB_OUTPUT=output))
            pause.assert_called_once_with(review.DRAFT_QUIET_SECONDS)
            self.assertEqual(send.call_count, 3)
            for request in send.call_args_list:
                evidence = json.loads(request.args[2]["messages"][1]["content"])
                self.assertEqual(evidence["mode"], "deep")
                self.assertNotIn("checks", evidence)
            values = dict(row.split("=", 1) for row in output.read_text().splitlines())
        publish_config = dict(
            config,
            HEAD_SHA=values["head"],
            BASE_SHA=values["base"],
            BASE_REF_HASH=values["base_ref_hash"],
            COMMENT=values["comment"],
        )
        moved = dict(draft, base=dict(draft["base"], ref="release"))
        for live, ref_hash in [(moved, values["base_ref_hash"]), (draft, "")]:
            api = Mock(side_effect=[[], live])
            review.publish(api, dict(publish_config, BASE_REF_HASH=ref_hash))
            self.assertEqual(api.call_count, 2)
        api = Mock(side_effect=[[], draft, branch(), draft, branch(), draft, {}])
        review.publish(api, publish_config)
        self.assertEqual([c.kwargs.get("method") for c in api.call_args_list], [None] * 6 + ["POST"])
        body = api.call_args.kwargs["body"]["body"]
        self.assertIn("Pass 3/3", body)
        self.assertNotIn("**CI status**", body)

    def test_ready_pr_change_before_each_call_and_publish(self):
        for stale in [
            dict(PR, draft=True),
            dict(PR, state="closed"),
            dict(PR, head=dict(PR["head"], sha="d" * 40)),
            dict(PR, base=dict(PR["base"], sha="e" * 40)),
            dict(PR, head=dict(PR["head"], repo={"full_name": "fork/project"})),
        ]:
            for after in range(4):
                live = Mock(side_effect=[PR] * (1 + 2 * after) + [stale])
                refs = Mock(side_effect=[branch()] * (1 + 2 * after) + [branch(stale["base"]["sha"])])

                def fetch(path, live=live, **kwargs):
                    if path == "/git/ref/heads/main":
                        return refs()
                    if path.startswith("/issues/7/comments?"):
                        return []
                    return live() if path == "/pulls/7" else get(path)

                with (
                    tempfile.TemporaryDirectory() as folder,
                    patch.object(review, "request", return_value=completion()) as send,
                ):
                    output = Path(folder) / "outputs"
                    review.run_review(fetch, dict(DEFAULTS, GITHUB_OUTPUT=output))
                    self.assertEqual(send.call_count, after)
                    if after < 3:
                        self.assertFalse(output.exists())
                    else:
                        values = dict(
                            row.split("=", 1) for row in output.read_text().splitlines()
                        )
                        api = Mock(side_effect=fetch)
                        review.publish(
                            api,
                            dict(
                                DEFAULTS,
                                HEAD_SHA=HEAD,
                                BASE_SHA=BASE,
                                BASE_REF_HASH=values["base_ref_hash"],
                                COMMENT=values["comment"],
                            ),
                        )
                        self.assertFalse(
                            any(call.kwargs for call in api.call_args_list)
                        )
                    self.assertEqual(live.call_count, 2 + 2 * after)

    def test_unconfirmed_or_retargeted_pull_stops_inference(self):
        for change in (
            TimeoutError(),
            {},
            dict(PR, draft=None),
            dict(PR, base=dict(PR["base"], ref="other")),
        ):
            live = Mock(side_effect=[PR, PR, change])

            def fetch(path, live=live):
                return live() if path == "/pulls/7" else get(path)

            with patch.object(review, "request", return_value=completion()) as send:
                self.assertIsNone(review.analyze(fetch, PR, DEFAULTS))
            self.assertEqual(send.call_count, 1)

    def test_errors_stop_and_cannot_replace_a_completed_review(self):
        for after in range(3):
            for failure in [TimeoutError(), completion({"gaps": []}), {"choices": []}]:
                with patch.object(
                    review,
                    "request",
                    side_effect=[report("partial")] * after + [failure],
                ) as send:
                    body = review.analyze(get, PR, DEFAULTS)
                self.assertEqual(send.call_count, after + 1)
                self.assertIn("INCOMPLETE", body)
                self.assertTrue(body.endswith(review.FALLBACK))
                self.assertNotIn("partial", body)
                existing = {
                    "user": {"login": "github-actions[bot]"},
                    "id": 42,
                    "body": review.MARKER
                    + f"\nprior\n<!-- hobby-run:{'a' * 16}:2:{HEAD}:{BASE} -->",
                }
                api = Mock(side_effect=[[existing], PR, branch()])
                review.publish(
                    api,
                    dict(
                        DEFAULTS,
                        HEAD_SHA=HEAD,
                        BASE_SHA=BASE,
                        BASE_REF_HASH=review.base_ref_hash(PR),
                        COMMENT=base64.b64encode(body.encode()).decode(),
                    ),
                )
                self.assertEqual(api.call_count, 3)

    def test_deadline_shared_and_no_retry(self):
        with patch.object(review.time, "monotonic", return_value=1) as clock:

            def slow(*args, **kwargs):
                clock.return_value += 10
                return completion()

            fetch = Mock(side_effect=get)
            with patch.object(review, "request", side_effect=slow) as send:
                body = review.analyze(fetch, PR, dict(DEFAULTS, MODEL_TIMEOUT_SECONDS=20))
        self.assertEqual(sum(c.args[0] == "/pulls/7" for c in fetch.call_args_list), 4)
        self.assertEqual([c.kwargs["timeout"] for c in send.call_args_list], [20, 10])
        self.assertIn("REQUEST_TIMEOUT", body)
        self.assertTrue(body.endswith(review.FALLBACK))

    def test_deadline_covers_freshness_reads(self):
        with (
            patch.object(review.time, "monotonic", return_value=1) as clock,
            patch.object(review.signal, "setitimer") as timer,
            patch.object(review, "request", return_value=completion()) as send,
        ):
            def fetch(path):
                if path == "/pulls/7":
                    self.assertEqual(timer.call_args.args, (review.signal.ITIMER_REAL, 5))
                    clock.return_value += 1.5
                return get(path)

            body = review.analyze(fetch, PR, dict(DEFAULTS, MODEL_TIMEOUT_SECONDS=5))
        self.assertEqual(timer.call_args.args, (review.signal.ITIMER_REAL, 0))
        self.assertEqual([c.kwargs["timeout"] for c in send.call_args_list], [2])
        self.assertIn("REQUEST_TIMEOUT", body)

    def test_small_input_limit_shares_remaining_space_between_passes(self):
        config = dict(DEFAULTS, MAX_INPUT_TOKENS=6000)
        responses = [report("first"), report("second"), report("verified")]
        with patch.object(review, "request", side_effect=responses) as send:
            body = review.analyze(get, PR, config)
        self.assertEqual(send.call_count, 3)
        for call in send.call_args_list:
            messages = call.args[2]["messages"]
            self.assertLessEqual(sum(len(m["content"].encode()) for m in messages), 16_200)
        self.assertIn("first", messages[-1]["content"])
        self.assertIn("second", messages[-1]["content"])
        self.assertIn("FIX RECOMMENDED", body)
        with patch.object(review, "request") as send:
            body = review.analyze(get, PR, dict(config, MAX_INPUT_TOKENS=100))
        send.assert_not_called()
        self.assertIn("INPUT_BUDGET_TOO_SMALL", body)

    def test_synthesis_prioritizes_serious_findings_and_skips_oversized_rows(self):
        high = finding("important", severity="High")
        for other in (
            finding("x" * 1320, severity="Low"),
            finding("x" * 1100, severity="Low"),
            finding("x" * 1100, severity="High", confidence="Supported"),
            finding("x" * 1100, severity="Critical", confidence="Supported"),
            finding("x" * 1320, severity="Critical"),
        ):
            for order in ([other, high], [high, other]):
                response = completion({"findings": order, "gaps": []})
                with patch.object(
                    review, "request", side_effect=[response, response, completion()]
                ) as send:
                    body = review.analyze(get, PR, dict(DEFAULTS, MAX_INPUT_TOKENS=8000))
                suffix = send.call_args.args[2]["messages"][-1]["content"]
                self.assertEqual(json.loads(suffix.removeprefix(review.SYNTHESIS)), [[high], [high]])
                self.assertEqual(body.count("Candidate findings omitted"), 1)
                self.assertIn("INCOMPLETE", body)

    def test_overlong_candidate_skips_only_that_finding(self):
        high = finding("important", severity="High")
        for field in ("failure", "impact", "fix"):
            with self.subTest(field=field):
                verbose = finding("verbose", severity="Critical", **{field: "x" * 1501})
                boundary = finding("boundary", **{field: "y" * 1500})
                response = completion({"findings": [verbose, high, boundary], "gaps": []})
                with patch.object(
                    review, "request", side_effect=[response, completion(), completion()]
                ) as send:
                    body = review.analyze(get, PR, DEFAULTS)
                self.assertEqual(send.call_count, 3)
                suffix = send.call_args.args[2]["messages"][-1]["content"]
                self.assertEqual(
                    json.loads(suffix.removeprefix(review.SYNTHESIS)), [[high, boundary], []]
                )
                self.assertEqual(body.count("Candidate findings omitted"), 1)
                self.assertIn("INCOMPLETE", body)
                self.assertFalse(body.endswith(review.FALLBACK))

    def test_overlong_candidate_still_requires_valid_fields(self):
        for fix in (None, "  "):
            with patch.object(review, "request", return_value=report("x" * 1501, fix=fix)) as send:
                body = review.analyze(get, PR, DEFAULTS)
            send.assert_called_once()
            self.assertIn("INVALID_REVIEW_SCHEMA", body)

    def test_dropped_candidates_never_turn_into_clear(self):
        for response in [
            report("invalid", line=2),
            report("😊" * 1300),
            completion({"findings": [], "gaps": ["private gap"]}),
        ]:
            with patch.object(
                review, "request", side_effect=[response, completion(), completion()]
            ) as send:
                body = review.analyze(get, PR, dict(DEFAULTS, MAX_INPUT_TOKENS=12000))
            self.assertEqual(send.call_count, 3)
            self.assertIn("INCOMPLETE", body)
            self.assertNotIn("private gap", body)
            self.assertNotIn("😊", send.call_args.args[2]["messages"][-1]["content"])

    def test_preview_projects_all_passes_without_inference(self):
        with (
            patch.object(review, "request") as send,
            patch.object(review, "summary") as logs,
        ):
            body = review.analyze(
                get,
                PR,
                dict(
                    DEFAULTS,
                    MODEL="gpt-6.2-sol",
                    API_BASE_URL="https://api.openai.com/v1",
                    BUDGET_PREVIEW="true",
                ),
            )
        self.assertIsNone(body)
        send.assert_not_called()
        self.assertIn("Projected review (3 requests)", str(logs.call_args_list))
