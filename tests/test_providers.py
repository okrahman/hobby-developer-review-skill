"""No network access. Exercise the real reviewer with synthetic provider boundaries."""

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import yaml
from test_review import CONFIG, EMPTY, PR, completion, get
from test_three_pass import finding

from automation import review
from automation.diagnostics import ReviewFailure
from automation.pass_journal import PassJournal, digest, pass_journal

RESP = dict(CONFIG, API_FORMAT="responses")
BG = dict(RESP, BACKGROUND="true", REVIEW_PROJECT_ID="project-a")
BACKUP = {
    "FALLBACK_ENABLED": "true",
    "FALLBACK_REVIEW_PROJECT_ID": "project-b",
    "FALLBACK_API_BASE_URL": "https://backup.example/v1",
    "FALLBACK_MODEL": "backup",
    "FALLBACK_REVIEW_API_KEY": "other-key",
}
QUEUED = {"status": "queued", "id": "resp_1", "model": "demo"}


def completed(job="resp_1", data=EMPTY, model="demo"):
    text = json.dumps(data)
    return {
        "id": job,
        "model": model,
        "status": "completed",
        "output": [
            {"type": "reasoning"},
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": s} for s in (text[:6], text[6:])],
            },
        ],
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "input_tokens_details": {"cached_tokens": 3},
        },
    }


def http(status=429, body=None, headers=None):
    if body is None:
        body = {"error": {"code": "rate_limit_exceeded", "message": "private detail"}}
    return HTTPError(
        "https://example.com",
        status,
        "private detail",
        headers or {},
        io.BytesIO(json.dumps(body).encode()),
    )


class Providers(unittest.TestCase):
    def setUp(self):
        self.sleep = patch("automation.providers.time.sleep").start()
        self.logs = patch.object(review, "summary").start()
        self.addCleanup(patch.stopall)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "pass.db"

    def analyze(self, config=BG, *, resume=False):
        with pass_journal(self.path, resume=resume) as journal:
            return review.analyze(get, PR, config, journal=journal)

    def rows(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(
                "SELECT turn, fallback, response_id FROM passes ORDER BY turn"
            ).fetchall()

    def test_reuse_refused_before_get_in_hosted_background_and_immediate_modes(self):
        for cfg, last in ((BG, QUEUED), (RESP, completed()), (BG, completed())):
            with (
                self.subTest(last=last["status"], cfg=cfg),
                patch.object(
                    review, "request", side_effect=[completed(), completed("b"), last, completed()]
                ) as send,
            ):
                body = review.analyze(get, PR, dict(cfg, REVIEW_TURNS="3"))
                self.assertEqual(send.call_count, 3)
                self.assertIn("RESPONSE_MISMATCH", body)
                self.assertTrue(body.endswith(review.FALLBACK))

    def test_alternate_id_scope_is_endpoint_even_with_different_project_or_model(self):
        for endpoint, project, shared in (
            (CONFIG["API_BASE_URL"], "project-a", True),
            ("https://EXAMPLE.com:443/api/v1/", "other", True),
            ("https://other.example/v1", "project-a", False),
        ):
            cfg = dict(
                BG,
                **BACKUP,
                FALLBACK_API_FORMAT="responses",
                FALLBACK_BACKGROUND="true",
                REVIEW_TURNS="3",
            )
            cfg.update(FALLBACK_API_BASE_URL=endpoint, FALLBACK_REVIEW_PROJECT_ID=project)
            replies = [completed(), http(), completed(model="backup"), completed("c")]
            with (
                self.subTest(project=project, endpoint=endpoint),
                patch.object(review, "request", side_effect=replies) as send,
            ):
                body = review.analyze(get, PR, cfg)
                self.assertIn("RESPONSE_MISMATCH" if shared else "**CLEAR**", body)
                self.assertEqual(send.call_count, 3 if shared else 4)

    def test_existing_shared_endpoint_collision_stops_before_any_recovery(self):
        cfg = dict(
            BG,
            **BACKUP,
            FALLBACK_API_FORMAT="responses",
            FALLBACK_BACKGROUND="true",
            REVIEW_TURNS="3",
        )
        cfg["FALLBACK_API_BASE_URL"] = cfg["API_BASE_URL"]
        script = [completed(), http(), completed("b", model="backup"), completed("c")]
        with patch.object(review, "request", side_effect=script):
            self.analyze(cfg)
        # Earlier journals allowed an alternate on the same endpoint to reuse a primary ID.
        with pass_journal(self.path, resume=True) as journal, journal.db:
            journal.db.execute("UPDATE passes SET response_id='resp_1' WHERE turn=2")
        self.assert_terminal(cfg, "RESPONSE_MISMATCH")

    def test_ambiguous_rate_limit_shapes_never_authorize_another_post(self):
        for extra in (
            {"details": {"response_id": "a", "status": "queued"}},
            {"details": [{"meta": {"job": "a"}}]},
            {"accepted": True},
            {"request_id": "a"},
            {"message": {"id": "a"}},
            {"type": "accepted"},
            {"param": [{"output": []}]},
        ):
            error = {"code": "rate_limit_exceeded", **extra}
            with (
                self.subTest(extra=extra),
                patch.object(
                    review, "request", side_effect=[http(429, {"error": error}), completion()]
                ) as send,
            ):
                body = review.analyze(get, PR, dict(BG, **BACKUP))
                send.assert_called_once()
                self.assertIn("RATE_LIMITED", body)

    def test_explicit_final_only_and_legacy_unphased_output(self):
        answer = completed(data={"findings": [finding("actual", severity="High")], "gaps": []})
        message = answer["output"][1]
        final = dict(message, phase="final_answer")
        commentary = dict(completed()["output"][1], phase="commentary")
        prose = dict(commentary, content=[{"type": "output_text", "text": "working"}])
        for items, expected in (
            ([prose, final], "**BLOCK**"),
            ([commentary, final], "**BLOCK**"),
            ([message], "**BLOCK**"),
            ([dict(message, phase=None)], "**BLOCK**"),
            ([commentary], "MISSING_RESPONSE"),
            ([dict(message, phase="unknown")], "INVALID_REVIEW_SCHEMA"),
            ([dict(message, phase=[])], "INVALID_REVIEW_SCHEMA"),
            ([dict(message, phase={})], "INVALID_REVIEW_SCHEMA"),
            ([message, dict(commentary, phase="final_answer")], "INVALID_REVIEW_SCHEMA"),
        ):
            with (
                self.subTest(expected=expected),
                patch.object(review, "request", return_value=dict(answer, output=items)),
            ):
                body = review.analyze(get, PR, BG)
                self.assertIn(expected, body)
                self.assertNotIn("**CLEAR**", body)

    def test_final_render_failures_are_terminal_before_completion(self):
        for polled in (True, False):
            for category, gaps in (
                ("INVALID_REVIEW_SCHEMA", ["\ud800"]),
                ("OVERSIZED_REVIEW", ["x" * 1400] * 40),
            ):
                with self.subTest(polled=polled, category=category):
                    self.path = self.path.with_name(f"{polled}-{category}.db")
                    replies = [QUEUED] if polled else []
                    replies.append(completed(data=dict(EMPTY, gaps=gaps)))
                    with (
                        patch.object(review, "request", side_effect=replies),
                        self.assertRaisesRegex(ReviewFailure, category),
                    ):
                        self.analyze()
                    with pass_journal(self.path, resume=True) as journal:
                        self.assertEqual(
                            journal.db.execute(
                                "SELECT response_id,reads,in_flight,completed,read_error FROM passes"
                            ).fetchone(),
                            ("resp_1", int(polled), 0, 0, category),
                        )
                    self.assert_terminal(BG, category)

    def test_rotating_credentials_cannot_skip_project_wait_or_extend_deadline(self):
        for code in (401, 403):
            with self.subTest(code=code):
                self.path = self.path.with_name(f"{code}.db")
                with (
                    patch.object(
                        review,
                        "request",
                        side_effect=[QUEUED, http(code, {}, {"Retry-After": "1200"})],
                    ),
                    self.assertRaisesRegex(ReviewFailure, "AUTHENTICATION_FAILED"),
                ):
                    self.analyze()
                with (
                    patch.object(review, "request", return_value=completed()) as send,
                    self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"),
                ):
                    self.analyze(dict(BG, REVIEW_API_KEY="rotated"), resume=True)
                send.assert_not_called()
                with pass_journal(self.path, resume=True) as journal:
                    self.assertEqual(
                        journal.db.execute(
                            "SELECT reads,in_flight,read_error FROM passes"
                        ).fetchone(),
                        (1, 0, "AUTHENTICATION_FAILED"),
                    )
                    self.assertGreater(journal.route_wait(0), 1190)

    def test_authentication_wait_survives_restart_and_covers_previous_pass(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        script = [completed(), dict(QUEUED, id="b"), http(403, {}, {"Retry-After": "90"})]
        with (
            patch("automation.pass_journal.time.time", return_value=100),
            patch.object(review, "request", side_effect=script),
            self.assertRaisesRegex(ReviewFailure, "AUTHENTICATION_FAILED"),
        ):
            self.analyze(cfg)
        with (
            patch("automation.pass_journal.time.time", return_value=120),
            patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt) as wait,
            patch.object(review, "request") as send,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(dict(cfg, REVIEW_API_KEY="rotated"), resume=True)
        wait.assert_called_once_with(70)
        send.assert_not_called()
        with (
            patch("automation.pass_journal.time.time", return_value=190),
            patch.object(
                review, "request", side_effect=[completed(), completed("b"), completed("c")]
            ) as send,
        ):
            self.assertIn(
                "**CLEAR**", self.analyze(dict(cfg, REVIEW_API_KEY="rotated"), resume=True)
            )
        self.assertEqual([len(c.args) for c in send.call_args_list], [2, 2, 3])

    def test_exhausted_second_pass_stops_before_replaying_first(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        replies = [completed(), dict(QUEUED, id="b"), http(503), http(503), http(503)]
        with (
            patch.object(review, "request", side_effect=replies),
            self.assertRaisesRegex(ReviewFailure, "PROVIDER_UNAVAILABLE"),
        ):
            self.analyze(cfg)
        self.assert_terminal(cfg, "POLL_LIMIT")

    def test_workflow_defaults_and_secret_scope(self):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/review.yml"
        spec = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)
        contract = spec["on"]["workflow_call"]
        for name in ("background", "fallback_enabled", "fallback_background"):
            self.assertEqual(contract["inputs"][name]["default"], "false")
            self.assertEqual(contract["inputs"][name]["type"], "boolean")
        self.assertEqual(contract["inputs"]["api_format"]["default"], "chat_completions")
        self.assertEqual(contract["secrets"]["FALLBACK_REVIEW_API_KEY"]["required"], "false")
        for job in spec["jobs"].values():
            for step in job["steps"]:
                env = step.get("env", {})
                if "REVIEW_API_KEY" in env:
                    self.assertIn("inputs.background", env["BACKGROUND"])
                    self.assertIn(
                        "inputs.fallback_enabled && !inputs.budget_preview",
                        env["FALLBACK_REVIEW_API_KEY"],
                    )
                else:
                    self.assertNotIn("FALLBACK_REVIEW_API_KEY", str(step))
        self.assertNotIn("webhook", workflow.read_text())

    def test_sync_responses_and_dormant_fallback(self):
        config = dict(RESP, **BACKUP)
        del config["FALLBACK_ENABLED"]
        with patch.object(review, "request", return_value=completed()) as send:
            body = review.analyze(get, PR, config)
        self.assertIn("CLEAR", body)
        self.assertIn("Cached: 3", body)
        url, key, payload = send.call_args.args
        self.assertEqual((url, key), (CONFIG["API_BASE_URL"] + "/responses", "fake"))
        self.assertEqual(set(payload), {"model", "instructions", "input", "store"})
        self.assertFalse(payload["store"])
        self.assertIn("return 2", payload["input"][0]["content"])
        with patch.object(review, "request", side_effect=http()) as send:
            self.assertIn("RATE_LIMITED", review.analyze(get, PR, config))
            send.assert_called_once()

    def test_preview_and_bad_config_never_submit(self):
        for overrides in (
            {"BACKGROUND": "true"},
            {"BACKGROUND": "on"},
            {"API_FORMAT": "bad"},
            {"FALLBACK_ENABLED": "true"},
            {"FALLBACK_ENABLED": "1"},
            dict(BACKUP, FALLBACK_API_BASE_URL="http://example.com"),
            dict(BACKUP, FALLBACK_BACKGROUND="true"),
            dict(BACKUP, FALLBACK_REVIEW_API_KEY=""),
            dict(BG, **BACKUP, BUDGET_PREVIEW="true", REVIEW_API_KEY=""),
        ):
            with self.subTest(overrides=overrides), patch.object(review, "request") as send:
                result = review.analyze(get, PR, dict(CONFIG, **overrides))
                if overrides.get("BUDGET_PREVIEW"):
                    self.assertIsNone(result)
                else:
                    self.assertIn("CONFIGURATION_ERROR", result)
                send.assert_not_called()

    def test_only_explicit_rate_rejection_can_fall_back_once(self):
        cfg = dict(BG, **BACKUP, MAX_OUTPUT_TOKENS="512")
        with patch.object(review, "request", side_effect=[http(), completion()]) as send:
            body = review.analyze(get, PR, cfg)
        self.assertIn("CLEAR", body)
        self.assertIn("Fallback provider used", body)
        primary, backup = send.call_args_list
        self.assertEqual(
            backup.args[:2], ("https://backup.example/v1/chat/completions", "other-key")
        )
        self.assertEqual(primary.args[2]["input"], backup.args[2]["messages"][1:])
        self.assertEqual(primary.args[2]["max_output_tokens"], 512)
        self.assertEqual(backup.args[2]["max_tokens"], 512)
        with patch.object(review, "request", side_effect=[http(), http()]) as send:
            self.assertIn("RATE_LIMITED", review.analyze(get, PR, cfg))
            self.assertEqual(send.call_count, 2)
        with (
            patch.object(review, "review_current", side_effect=[True, False]),
            patch.object(review, "request", side_effect=http()) as send,
        ):
            self.assertIsNone(review.analyze(get, PR, cfg))
            send.assert_called_once()

    def test_ambiguous_or_accepted_never_fail_over(self):
        for reply in (
            http(400),
            http(401),
            http(500),
            http(503),
            http(429, {}),
            http(429, dict(QUEUED, error={"code": "rate_limit_exceeded"})),
            TimeoutError(),
            ConnectionResetError(),
            URLError(TimeoutError()),
            {},
            dict(QUEUED, id="../other"),
            dict(QUEUED, model="foreign"),
            dict(QUEUED, status="failed", error={"code": "server_error"}),
            dict(QUEUED, status="incomplete"),
            dict(QUEUED, status="cancelled"),
            dict(QUEUED, status="unknown"),
            dict(completed(), error={}),
            dict(completed(), incomplete_details={"reason": "max_output_tokens"}),
            dict(completed(), output=[{"type": "function_call"}]),
            dict(completed(), output=[]),
            completed(data={"gaps": []}),
        ):
            with (
                self.subTest(reply=reply),
                patch.object(review, "request", side_effect=[reply]) as send,
            ):
                result = review.analyze(get, PR, dict(BG, **BACKUP))
                self.assertTrue(result.endswith(review.FALLBACK))
                self.assertNotIn("private detail", result + str(self.logs.call_args_list))
                send.assert_called_once()

    def test_reject_partial_or_refused_text(self):
        for field in (
            {"role": "user"},
            {"status": "in_progress"},
            {"content": [{"type": "refusal", "refusal": "private detail"}]},
            {"content": [{"type": "output_text", "text": "{"}]},
        ):
            result = completed()
            result["output"][1].update(field)
            with patch.object(review, "request", return_value=result) as send:
                self.assertTrue(review.analyze(get, PR, BG).endswith(review.FALLBACK))
                send.assert_called_once()

    def test_only_get_retries_are_bounded(self):
        replies = [
            QUEUED,
            http(headers={"Retry-After": "13"}),
            TimeoutError(),
            dict(QUEUED, status="in_progress"),
            completed(),
        ]
        with patch.object(review, "request", side_effect=replies) as send:
            self.assertIn("CLEAR", review.analyze(get, PR, dict(BG, **BACKUP)))
        self.assertEqual(self.sleep.call_args_list[1].args, (13,))
        for call in send.call_args_list[1:]:
            self.assertEqual(call.args, (CONFIG["API_BASE_URL"] + "/responses/resp_1", "fake"))
            self.assertLessEqual(call.kwargs["timeout"], 10)
        for failures in (
            [http(503), TimeoutError(), http(502)],
            [QUEUED] * 60,
            [http(404)],
            [http(headers={"Retry-After": "601"})],
            [completed("wrong")],
            [completed(model="other")],
        ):
            with patch.object(review, "request", side_effect=[QUEUED, *failures]) as send:
                self.assertTrue(
                    review.analyze(get, PR, dict(BG, **BACKUP)).endswith(review.FALLBACK)
                )
                self.assertEqual(send.call_count, len(failures) + 1)
                self.assertTrue(all(len(call.args) == 2 for call in send.call_args_list[1:]))

    def test_resume_three_pass_synthesis_and_cache_without_duplicate_create(self):
        model = "gpt-6.2-sol"
        cfg = dict(BG, REVIEW_TURNS="3", MODEL=model, API_BASE_URL="https://api.openai.com/v1")
        a = completed("resp_1", {"gaps": [], "findings": [finding("only-first")]}, model)
        b = completed("resp_2", model=model)
        c = completed("resp_3", model=model)
        queued = dict(QUEUED, id="resp_2", model=model)
        with (
            patch.object(review, "request", side_effect=[a, queued, queued]) as first,
            patch("automation.providers.time.sleep", side_effect=[None, KeyboardInterrupt()]),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)
        self.assertEqual(self.rows(), [(1, 0, "resp_1"), (2, 0, "resp_2")])
        with patch.object(review, "request", side_effect=[a, b, c]) as restart:
            body = self.analyze(cfg, resume=True)
        self.assertIn("CLEAR", body)
        self.assertIn("Cache reads: 9", body)
        calls = first.call_args_list + restart.call_args_list
        self.assertEqual(
            [c.args[0].split("/")[-1] for c in calls if len(c.args) == 2],
            ["resp_2", "resp_1", "resp_2"],
        )
        one, two, three = [c.args[2] for c in calls if len(c.args) == 3]
        for payload in (one, two, three):
            self.assertTrue(payload["background"])
            self.assertFalse(payload["store"])
            self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})
            self.assertEqual(payload["input"][0], one["input"][0])
            (block,) = payload["input"][0]["content"]
            self.assertEqual(block["type"], "input_text")
            self.assertEqual(block["prompt_cache_breakpoint"], {"mode": "explicit"})
        self.assertNotIn("only-first", str(two))
        self.assertIn("only-first", str(three))
        self.assertEqual(self.rows()[-1], (3, 0, "resp_3"))
        self.assertNotIn("resp_2", body + str(self.logs.call_args_list))
        self.assertNotIn(b"return 2", self.path.read_bytes())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_missing_ack_and_write_failure_hold_after_restart(self):
        with patch.object(review, "request", side_effect=TimeoutError()) as send:
            with self.assertRaises(ReviewFailure):
                self.analyze()
            with self.assertRaisesRegex(ReviewFailure, "UNKNOWN_SPEND"):
                self.analyze(resume=True)
            send.assert_called_once()
        self.assertEqual(self.rows(), [(1, 0, None)])

    def test_failed_id_commit_or_lost_journal_never_grants_another_create(self):
        with patch.object(review, "request", return_value=completed()) as send:
            with self.assertRaises(sqlite3.OperationalError):
                self.analyze(resume=True)
            with (
                patch(
                    "automation.pass_journal.PassJournal.accepted",
                    side_effect=sqlite3.OperationalError(),
                ),
                self.assertRaisesRegex(ReviewFailure, "JOURNAL_ERROR"),
            ):
                self.analyze()
            with self.assertRaises(FileExistsError):
                self.analyze()
            with self.assertRaisesRegex(ReviewFailure, "UNKNOWN_SPEND"):
                self.analyze(resume=True)
            send.assert_called_once()

    def test_resumed_fallback_id_uses_alternate_only_and_expires(self):
        cfg = dict(BG, **BACKUP, FALLBACK_API_FORMAT="responses", FALLBACK_BACKGROUND="true")
        with (
            patch.object(
                review,
                "request",
                side_effect=[http(), dict(QUEUED, model="backup")],
            ),
            patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)
        self.assertEqual(self.rows(), [(1, 1, "resp_1")])
        with patch.object(review, "request", side_effect=http(404)) as send:
            with self.assertRaises(ReviewFailure):
                self.analyze(cfg, resume=True)
            self.assertEqual(
                send.call_args.args, ("https://backup.example/v1/responses/resp_1", "other-key")
            )
            send.assert_called_once()

    def test_restart_cannot_change_identity_evidence_or_deadline(self):
        with patch.object(review, "request", return_value=completed()):
            self.analyze()
        with patch.object(review, "request") as send:
            for override in (
                {"MODEL": "other"},
                {"MAX_OUTPUT_TOKENS": "300"},
                {"REVIEW_TURNS": "3"},
                {"API_BASE_URL": "https://other.example/v1"},
                {"MODEL_TIMEOUT_SECONDS": "900"},
            ):
                with self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"):
                    self.analyze(dict(BG, **override), resume=True)
            with (
                patch("automation.pass_journal.time.time", return_value=10**10),
                self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"),
            ):
                self.analyze(resume=True)
            send.assert_not_called()

    def test_later_unknown_spend_preempts_all_recovery(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        with (
            patch.object(review, "request", side_effect=[completed(), TimeoutError()]),
            self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"),
        ):
            self.analyze(cfg)
        self.assertEqual(self.rows(), [(1, 0, "resp_1"), (2, 0, None)])
        self.assert_terminal(cfg, "UNKNOWN_SPEND")

    def assert_terminal(self, cfg, category):
        with patch.object(review, "request", return_value=completed()) as send:
            for _ in range(5):
                with self.assertRaisesRegex(ReviewFailure, f"^{category}$"):
                    self.analyze(cfg, resume=True)
            send.assert_not_called()
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute("SELECT sum(recovery_reads) FROM passes").fetchone(), (0,)
            )

    def test_invalid_later_completion_is_durable_for_post_and_get(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        for polled in (False, True):
            for category, part in (
                ("INVALID_JSON", {"type": "output_text", "text": "{"}),
                ("MODEL_REFUSAL", {"type": "refusal", "refusal": "private detail"}),
                ("INVALID_REVIEW_SCHEMA", {"type": "output_text", "text": "{}"}),
            ):
                with self.subTest(polled=polled, category=category):
                    self.path = self.path.with_name(f"{category}-{polled}.db")
                    invalid = completed("b")
                    invalid["output"][1]["content"] = [part]
                    replies = [completed()]
                    if polled:
                        replies.append(dict(QUEUED, id="b"))
                    with (
                        patch.object(review, "request", side_effect=[*replies, invalid]),
                        self.assertRaisesRegex(ReviewFailure, category),
                    ):
                        self.analyze(cfg)
                    with pass_journal(self.path, resume=True) as journal:
                        self.assertEqual(
                            journal.db.execute(
                                "SELECT response_id,reads,in_flight,completed,read_error FROM passes WHERE turn=2"
                            ).fetchone(),
                            ("b", int(polled), 0, 0, category),
                        )
                    self.assert_terminal(cfg, category)

    def interrupt_second_pass(self, cfg, *, fallback=False, seconds=35):
        replies = [completed()]
        if fallback:
            replies.append(http())
        replies.extend(
            [
                dict(QUEUED, id="b", model="backup" if fallback else "demo"),
                http(headers={"Retry-After": str(seconds)}) if seconds else http(503),
            ]
        )
        with (
            patch.object(review, "request", side_effect=replies),
            patch("automation.providers.time.sleep", side_effect=[None, KeyboardInterrupt]),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)

    def test_later_retry_after_precedes_earlier_recovery_charge(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        self.interrupt_second_pass(cfg)
        with (
            patch.object(review, "request", return_value=completed()) as send,
            patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg, resume=True)
        send.assert_not_called()
        self.assertGreater(wait.call_args.args[0], 33)
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute(
                    "SELECT reads,recovery_reads,in_flight FROM passes ORDER BY turn"
                ).fetchall(),
                [(0, 0, 0), (1, 0, 0)],
            )

    def test_resume_waits_only_remaining_provider_delay_then_finishes(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        now = 100

        def advance(seconds):
            nonlocal now
            now += seconds

        with patch("automation.pass_journal.time.time", side_effect=lambda: now):
            self.interrupt_second_pass(cfg)
            advance(10)
            with (
                patch.object(
                    review, "request", side_effect=[completed(), completed("b"), completed("c")]
                ) as send,
                patch("automation.providers.time.sleep", side_effect=advance) as wait,
            ):
                self.assertIn("CLEAR", self.analyze(cfg, resume=True))
            wait.assert_called_once_with(25)
            self.assertEqual([len(c.args) for c in send.call_args_list], [2, 2, 3])

    def test_provider_wait_does_not_extend_deadline(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        self.interrupt_second_pass(cfg)
        with pass_journal(self.path, resume=True) as journal, journal.db:
            journal.db.execute("UPDATE review SET expires=?", (time.time() + 15,))
        with (
            patch.object(review, "request", return_value=completed()) as send,
            self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"),
        ):
            self.analyze(cfg, resume=True)
        send.assert_not_called()

    def test_scope_of_explicit_and_local_delays(self):
        for label, fallback, seconds, shared in (
            ("ordinary", False, 0, False),
            ("short", False, 1, True),
            ("other-provider", True, 35, False),
            ("other-project", True, 35, False),
            ("same-project", True, 35, True),
        ):
            with (
                self.subTest(label=label),
                patch("automation.pass_journal.time.time", return_value=100),
            ):
                self.path = self.path.with_name(label + ".db")
                cfg = dict(
                    BG,
                    REVIEW_TURNS="3",
                    **BACKUP,
                    FALLBACK_API_FORMAT="responses",
                    FALLBACK_BACKGROUND="true",
                )
                if label != "other-provider":
                    cfg["FALLBACK_API_BASE_URL"] = cfg["API_BASE_URL"]
                if label != "other-project":
                    cfg["FALLBACK_REVIEW_PROJECT_ID"] = cfg["REVIEW_PROJECT_ID"]
                self.interrupt_second_pass(cfg, fallback=fallback, seconds=seconds)
                with (
                    patch.object(review, "request", return_value=completed()) as send,
                    patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt) as wait,
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.analyze(cfg, resume=True)
                self.assertEqual(send.call_count, 0 if shared else 1)
                if shared:
                    self.assertEqual(wait.call_args.args, (seconds,))

    def test_interrupted_cooldown_commit_keeps_the_charge_and_unknown_marker(self):
        with pass_journal(self.path, resume=False) as journal:
            journal.start("generation", 600)
            journal.reserve(1, "evidence")
            journal.accepted(1, 0, "a")
            journal.before_read(1)
            journal.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON cooldowns
                               BEGIN SELECT RAISE(ABORT,'write failed'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                journal.after_read(1, 1, 43, retry_after=43)
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute("SELECT reads,in_flight,failures FROM passes").fetchone(),
                (1, 1, 0),
            )
            with self.assertRaisesRegex(ReviewFailure, "UNRESOLVED_READ"):
                journal.start("generation", 600)

    def test_v3_upgrade_honors_outstanding_error_wait(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        # A legacy unfinished pass can still wait and recover its first answer.
        with (
            patch.object(
                review, "request", side_effect=[QUEUED, http(headers={"Retry-After": "35"})]
            ),
            patch("automation.providers.time.sleep", side_effect=[None, KeyboardInterrupt]),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)
        with pass_journal(self.path, resume=True) as journal, journal.db:
            journal.db.execute("ALTER TABLE passes DROP COLUMN answer_digest")
            journal.db.execute("DROP TABLE cooldowns")
            journal.db.execute("PRAGMA user_version = 3")
            original = journal.db.execute("SELECT * FROM passes ORDER BY turn").fetchall()
        with (
            patch.object(review, "request") as send,
            patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg, resume=True)
        send.assert_not_called()
        self.assertGreater(wait.call_args.args[0], 33)
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute("SELECT * FROM passes ORDER BY turn").fetchall(),
                [(*row, None) for row in original],
            )

    def test_rejected_primary_wait_before_next_create_keeps_intent_absent(self):
        cfg = dict(
            BG,
            REVIEW_TURNS="3",
            **BACKUP,
            FALLBACK_API_FORMAT="responses",
            FALLBACK_BACKGROUND="true",
        )
        with (
            patch.object(
                review,
                "request",
                side_effect=[http(headers={"Retry-After": "31"}), completed(model="backup")],
            ) as send,
            patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.rows(), [(1, 1, "resp_1")])
        with (
            patch.object(review, "request", return_value=completed(model="backup")) as send,
            patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg, resume=True)
        send.assert_called_once()
        self.assertEqual(len(send.call_args.args), 2)
        self.assertEqual(self.rows(), [(1, 1, "resp_1")])

    def test_final_pass_invalid_schema_does_not_spend_recovery(self):
        with (
            patch.object(
                review, "request", side_effect=[QUEUED, completed(data=dict(EMPTY, limitations=42))]
            ),
            self.assertRaisesRegex(ReviewFailure, "INVALID_REVIEW_SCHEMA"),
        ):
            self.analyze()
        self.assert_terminal(BG, "INVALID_REVIEW_SCHEMA")

    def test_interruption_during_immediate_validation_preserves_the_id(self):
        with (
            patch.object(review, "request", return_value=completed()),
            patch.object(review.providers.Provider, "parse", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze()
        self.assertEqual(self.rows(), [(1, 0, "resp_1")])
        with patch.object(review, "request", return_value=completed()) as send:
            self.assertIn("CLEAR", self.analyze(resume=True))
            send.assert_called_once()
            self.assertEqual(len(send.call_args.args), 2)

    def test_failed_reads_and_retry_after_survive_restart(self):
        with (
            patch.object(
                review,
                "request",
                side_effect=[
                    QUEUED,
                    http(503),
                    http(headers={"Retry-After": "24"}),
                ],
            ),
            patch("automation.providers.time.sleep", side_effect=[None, None, KeyboardInterrupt()]),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze()
        self.sleep.reset_mock()
        with (
            patch.object(review, "request", side_effect=http(503)) as read,
            self.assertRaisesRegex(ReviewFailure, "PROVIDER_UNAVAILABLE"),
        ):
            self.analyze(resume=True)
        self.assertEqual(read.call_count, 1)
        self.assertGreater(self.sleep.call_args.args[0], 22)
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "POLL_LIMIT"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()

    def test_second_supervisor_cannot_resubmit_an_inflight_pass(self):
        def submit(*args, **kwargs):
            self.assertEqual(self.rows(), [(1, 0, None)])
            with self.assertRaisesRegex(ReviewFailure, "POLL_BUSY"):
                self.analyze(resume=True)
            return completed()

        with patch.object(review, "request", side_effect=submit) as send:
            self.assertIn("CLEAR", self.analyze())
            send.assert_called_once()

    def test_duplicate_keys_do_not_authorize_fallback(self):
        for raw in (
            b'{"error":{"id":"accepted"},"error":{"code":"rate_limit_exceeded"}}',
            b'{"error":{"code":"other","code":"rate_limit_exceeded"}}',
            b'{"error":{"code":"rate_limit_exceeded","extra":{"a":1,"a":2}}}',
        ):
            rejection = HTTPError("https://example.com", 429, "", {}, io.BytesIO(raw))
            with (
                self.subTest(raw=raw),
                patch.object(review, "request", side_effect=[rejection, completion()]) as send,
            ):
                body = review.analyze(get, PR, dict(BG, **BACKUP))
                send.assert_called_once()
                self.assertIn("RATE_LIMITED", body)

    def test_partial_rejection_does_not_authorize_fallback(self):
        rejection = http()
        rejection.fp.length = 1
        with patch.object(review, "request", side_effect=[rejection, completion()]) as send:
            self.assertIn("RATE_LIMITED", review.analyze(get, PR, dict(BG, **BACKUP)))
            send.assert_called_once()

    def test_provider_local_ids_resume_on_the_correct_route(self):
        cfg = dict(
            BG,
            **BACKUP,
            FALLBACK_API_FORMAT="responses",
            FALLBACK_BACKGROUND="true",
            REVIEW_TURNS="3",
        )
        primary = completed()
        backup = completed(model="backup")
        last = completed("resp_3")
        with patch.object(review, "request", side_effect=[primary, http(), backup, last]):
            self.assertIn("CLEAR", self.analyze(cfg))
        self.assertEqual(self.rows(), [(1, 0, "resp_1"), (2, 1, "resp_1"), (3, 0, "resp_3")])
        with patch.object(review, "request", side_effect=[primary, backup, last]) as reads:
            self.assertIn("CLEAR", self.analyze(cfg, resume=True))
        self.assertEqual([c.args[1] for c in reads.call_args_list], ["fake", "other-key", "fake"])
        self.assertTrue(all(len(c.args) == 2 for c in reads.call_args_list))
        with (
            pass_journal(self.path, resume=True) as journal,
            self.assertRaises(sqlite3.IntegrityError),
        ):
            journal.db.execute("UPDATE passes SET response_id='resp_1' WHERE turn=3")

    def test_legacy_unbound_journal_is_preserved_for_reconciliation(self):
        db = sqlite3.connect(self.path)
        try:
            db.executescript("""
                CREATE TABLE review(id INTEGER PRIMARY KEY, binding TEXT, expires REAL);
                CREATE TABLE passes(turn INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL,
                  fallback INTEGER DEFAULT 0, response_id TEXT UNIQUE, reads INTEGER DEFAULT 0,
                  failures INTEGER DEFAULT 0, retry_at REAL DEFAULT 0);
                INSERT INTO review VALUES(1, 'old', 1234);
                INSERT INTO passes VALUES(1,'first',0,'resp_1',5,2,123);
                INSERT INTO passes VALUES(2,'ambiguous',1,NULL,0,0,0);
            """)
        finally:
            db.close()
        before = self.path.read_bytes()
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "JOURNAL_VERSION"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()
        self.assertEqual(before, self.path.read_bytes())

    def test_project_binding_requires_both_ids_and_accepts_rotated_keys(self):
        cfg = dict(BG, **BACKUP, FALLBACK_API_FORMAT="responses", FALLBACK_BACKGROUND="true")
        with patch.object(review, "request", return_value=completed()):
            self.analyze(cfg)
        for field in ("REVIEW_PROJECT_ID", "FALLBACK_REVIEW_PROJECT_ID"):
            for value in (None, "", " ", "different"):
                with (
                    self.subTest(field=field, value=value),
                    patch.object(review, "request", return_value=completed()) as send,
                    self.assertRaises(ReviewFailure),
                ):
                    self.analyze(dict(cfg, **{field: value}), resume=True)
                send.assert_not_called()
        rotated = dict(cfg, REVIEW_API_KEY="rotated-key", FALLBACK_REVIEW_API_KEY="new-key")
        with patch.object(review, "request", return_value=completed()) as send:
            self.assertIn("CLEAR", self.analyze(rotated, resume=True))
            self.assertEqual(
                send.call_args.args, (CONFIG["API_BASE_URL"] + "/responses/resp_1", "rotated-key")
            )
        self.assertNotIn(b"rotated-key", self.path.read_bytes())

    def test_generation_binds_request_before_first_intent(self):
        with (
            patch.object(PassJournal, "reserve", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze()
        self.assertEqual(self.rows(), [])
        original = review.InputBudget.fit

        def changed(self, *args, **kwargs):
            budget, data, capacity = original(self, *args, **kwargs)
            return budget, data + " ", capacity

        for target, replacement, cfg in (
            ("automation.review.instructions", lambda *_: "changed", BG),
            ("automation.review.InputBudget.fit", changed, BG),
            ("automation.review.InputBudget.fit", original, dict(BG, MAX_OUTPUT_TOKENS=500)),
        ):
            with (
                self.subTest(target=target),
                patch(target, replacement),
                patch.object(review, "request", return_value=completed()) as send,
                self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"),
            ):
                self.analyze(cfg, resume=True)
            send.assert_not_called()
            self.assertEqual(self.rows(), [])
        with patch.object(review, "request", return_value=completed()) as send:
            self.assertIn("CLEAR", self.analyze(resume=True))
            send.assert_called_once()

    def test_saved_synthesis_still_binds_candidates(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        with patch.object(
            review, "request", side_effect=[completed(), completed("b"), completed("c")]
        ):
            self.analyze(cfg)
        changed = completed(data={"gaps": [], "findings": [finding("changed")]})
        with (
            patch.object(review, "request", side_effect=[changed, completed("b")]) as reads,
            self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"),
        ):
            self.analyze(cfg, resume=True)
        self.assertEqual([len(c.args) for c in reads.call_args_list], [2])

    def test_changed_gap_or_unverifiable_finding_stops_before_later_submission(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        original = PassJournal.reserve

        def stop_before_second(journal, turn, evidence):
            if turn == 2:
                raise KeyboardInterrupt
            return original(journal, turn, evidence)

        for label, data in (
            ("gap", {"findings": [], "gaps": ["unseen coverage"]}),
            ("citation", {"findings": [finding("outside patch", line=999)], "gaps": []}),
        ):
            with self.subTest(label=label):
                self.path = self.path.with_name(label + ".db")
                with (
                    patch.object(PassJournal, "reserve", stop_before_second),
                    patch.object(review, "request", return_value=completed(data=data)),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self.analyze(cfg)
                with (
                    patch.object(
                        review, "candidate_findings", wraps=review.candidate_findings
                    ) as use,
                    patch.object(
                        review, "request", side_effect=[completed(), completed("b"), completed("c")]
                    ) as send,
                    self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"),
                ):
                    self.analyze(cfg, resume=True)
                use.assert_not_called()
                self.assertEqual([len(c.args) for c in send.call_args_list], [2])
                self.assertEqual(self.rows(), [(1, 0, "resp_1")])
                with patch.object(review, "request") as restart:
                    with self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"):
                        self.analyze(cfg, resume=True)
                    restart.assert_not_called()

    def test_changed_synthesis_cannot_replace_block_or_overwrite_original_digest(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        answer = {"findings": [finding("private blocker", severity="High")], "gaps": []}
        for polled in (False, True):
            with self.subTest(polled=polled):
                self.path = self.path.with_name(f"final-{polled}.db")
                first = [completed(), completed("b")]
                script = (
                    first + ([dict(QUEUED, id="c")] if polled else []) + [completed("c", answer)]
                )
                with patch.object(review, "request", side_effect=script):
                    self.assertIn("**BLOCK**", self.analyze(cfg))
                self.assertNotIn(b"private blocker", self.path.read_bytes())
                with (
                    patch.object(review, "request", side_effect=first + [completed("c")]) as send,
                    patch.object(review, "render", wraps=review.render) as render,
                    self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"),
                ):
                    self.analyze(cfg, resume=True)
                render.assert_not_called()
                self.assertEqual([len(c.args) for c in send.call_args_list], [2, 2, 2])
                with pass_journal(self.path, resume=True) as journal:
                    row = journal.db.execute(
                        "SELECT completed, recovery_reads, in_flight, read_error, answer_digest "
                        "FROM passes WHERE turn=3"
                    ).fetchone()
                self.assertEqual(row, (1, 1, 0, "REVIEW_MISMATCH", digest(answer)))
                with patch.object(review, "request") as restart:
                    with self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"):
                        self.analyze(cfg, resume=True)
                    restart.assert_not_called()

    def test_same_answer_recovers_despite_json_order_and_usage_changes(self):
        data = {"findings": [], "gaps": ["private gap"]}
        with patch.object(review, "request", return_value=completed(data=data)):
            self.assertIn("**INCOMPLETE**", self.analyze())
        reordered = completed(data=dict(reversed(list(data.items()))))
        reordered["usage"]["input_tokens"] += 10
        with patch.object(review, "request", return_value=reordered) as send:
            for _ in range(3):
                self.assertIn("**INCOMPLETE**", self.analyze(resume=True))
            with self.assertRaisesRegex(ReviewFailure, "POLL_LIMIT"):
                self.analyze(resume=True)
        self.assertEqual([len(c.args) for c in send.call_args_list], [2, 2, 2])
        self.assertNotIn(b"private gap", self.path.read_bytes())

    def test_completion_digest_and_success_rollback_together(self):
        for polled in (False, True):
            with self.subTest(polled=polled):
                self.path = self.path.with_name(f"rollback-{polled}.db")
                with pass_journal(self.path, resume=False) as journal:
                    journal.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON passes
                        WHEN NEW.answer_digest IS NOT NULL
                        BEGIN SELECT RAISE(ABORT,'write failed'); END""")
                    replies = [QUEUED, completed()] if polled else [completed()]
                    with (
                        patch.object(review, "request", side_effect=replies),
                        self.assertRaisesRegex(ReviewFailure, "JOURNAL_ERROR"),
                    ):
                        review.analyze(get, PR, BG, journal=journal)
                with pass_journal(self.path, resume=True) as journal:
                    row = journal.db.execute(
                        "SELECT response_id,completed,answer_digest,in_flight FROM passes"
                    ).fetchone()
                    self.assertEqual(row, ("resp_1", 0, None, int(polled)))

    def test_old_completion_without_digest_refuses_before_any_recovery(self):
        for version in (2, 3, 4):
            with self.subTest(version=version):
                self.path = self.path.with_name(f"legacy-{version}.db")
                with patch.object(review, "request", return_value=completed()):
                    self.analyze()
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("ALTER TABLE passes DROP COLUMN answer_digest")
                    if version < 4:
                        db.execute("DROP TABLE cooldowns")
                    if version == 2:
                        db.execute("ALTER TABLE passes DROP COLUMN read_error")
                    db.execute(f"PRAGMA user_version = {version}")
                self.assert_terminal(BG, "JOURNAL_VERSION")
                self.assertEqual(self.rows(), [(1, 0, "resp_1")])

    def test_replayed_id_is_claimed_before_alternate_submission_on_same_endpoint(self):
        cfg = dict(
            BG,
            **BACKUP,
            FALLBACK_API_FORMAT="responses",
            FALLBACK_BACKGROUND="true",
            REVIEW_TURNS="3",
        )
        cfg["FALLBACK_API_BASE_URL"] = cfg["API_BASE_URL"]
        with (
            patch.object(review, "request", side_effect=[QUEUED]),
            patch("automation.providers.time.sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)
        with (
            patch.object(
                review, "request", side_effect=[completed(), http(), completed(model="backup")]
            ) as send,
            self.assertRaisesRegex(ReviewFailure, "RESPONSE_MISMATCH"),
        ):
            self.analyze(cfg, resume=True)
        self.assertEqual([len(c.args) for c in send.call_args_list], [2, 3, 3])
        self.assert_terminal(cfg, "UNKNOWN_SPEND")

    def test_infinite_auth_wait_does_not_erase_a_completed_answer(self):
        with patch.object(review, "request", return_value=completed()):
            self.analyze()
        with (
            patch.object(
                review, "request", side_effect=http(401, headers={"Retry-After": "9" * 400})
            ),
            self.assertRaisesRegex(ReviewFailure, "INVALID_RETRY_AFTER"),
        ):
            self.analyze(resume=True)
        with pass_journal(self.path, resume=True) as journal:
            row = journal.db.execute(
                "SELECT answer_digest, recovery_reads, in_flight, read_error FROM passes"
            ).fetchone()
            self.assertEqual(row, (digest(EMPTY), 1, 0, "INVALID_RETRY_AFTER"))
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "INVALID_RETRY_AFTER"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()

    def test_partial_gets_use_durable_read_budget(self):
        with (
            patch.object(
                review,
                "request",
                side_effect=[QUEUED] + [IncompleteRead(b"private") for _ in range(3)],
            ) as send,
            self.assertRaisesRegex(ReviewFailure, "PROVIDER_UNAVAILABLE"),
        ):
            self.analyze()
        self.assertEqual([len(c.args) for c in send.call_args_list], [3, 2, 2, 2])
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute("SELECT reads, failures FROM passes").fetchone(), (3, 3)
            )
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "POLL_LIMIT"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()

    def test_http_reader_retries_truncated_get_but_never_post(self):
        def reply(body):
            response = MagicMock()
            response.__enter__.return_value = response
            if isinstance(body, Exception):
                response.read.side_effect = body
            else:
                response.read.return_value = json.dumps(body).encode()
            return response

        with patch.object(review, "build_opener") as opener:
            send = opener.return_value.open
            truncated = reply(completed())
            truncated.length = 7  # Bounded reads can stop short without raising.
            send.side_effect = [
                reply(QUEUED),
                reply(IncompleteRead(b'{"id":')),
                truncated,
                reply(completed()),
            ]
            self.assertIn("CLEAR", review.analyze(get, PR, dict(BG, **BACKUP)))
            self.assertEqual(
                [c.args[0].get_method() for c in send.call_args_list], ["POST", "GET", "GET", "GET"]
            )
            send.reset_mock()
            send.side_effect = [reply(IncompleteRead(b"private"))]
            self.assertTrue(review.analyze(get, PR, dict(BG, **BACKUP)).endswith(review.FALLBACK))
            send.assert_called_once()

    def test_owner_covers_start_recovery_and_new_paid_pass(self):
        rival = """
import sys
from pathlib import Path
from automation.pass_journal import pass_journal
from automation.diagnostics import ReviewFailure
try:
    with pass_journal(Path(sys.argv[1]), resume=True) as other:
        other.start("wrong", 600)
except ReviewFailure as exc:
    assert exc.category == "POLL_BUSY", exc.category
else:
    raise AssertionError("rival acquired journal")
"""

        def compete():
            subprocess.run([sys.executable, "-c", rival, str(self.path)], check=True, timeout=8)

        def reply(*args, **kwargs):
            compete()
            return next(replies)

        cfg = dict(BG, REVIEW_TURNS="3")

        def interrupt_poll(delay):
            if delay >= 2:  # subprocess.wait also uses short sleeps.
                raise KeyboardInterrupt

        replies = iter([completed(), dict(QUEUED, id="b")])
        with (
            patch.object(review, "request", side_effect=reply) as initial,
            patch("automation.providers.time.sleep", side_effect=interrupt_poll),
            self.assertRaises(KeyboardInterrupt),
            pass_journal(self.path, resume=False) as journal,
        ):
            compete()
            review.analyze(get, PR, cfg, journal=journal)
        self.assertEqual(initial.call_count, 2)
        replies = iter([completed(), completed("b"), completed("c")])
        with patch.object(review, "request", side_effect=reply) as send:
            self.assertIn("CLEAR", self.analyze(cfg, resume=True))
            self.assertEqual([len(c.args) for c in send.call_args_list], [2, 2, 3])

    def test_successful_provider_envelopes_use_strict_json_only_for_inference(self):
        def reply(raw):
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = raw
            return response

        good = json.dumps(completed()).encode()
        chat = json.dumps(completion()).encode()
        malformed = (
            (BG, b'{"\\u0069d":"wrong",' + good[1:]),
            (BG, b'{"status":"failed",' + good[1:]),
            (BG, good.replace(b'"input_tokens":', b'"input_tokens":0,"input_tokens":')),
            (RESP, b'{"private":Infinity,' + good[1:]),
            (CONFIG, b'{"choices":[],' + chat[1:]),
            (CONFIG, b'{"nested":[NaN],' + chat[1:]),
        )
        with patch.object(review, "build_opener") as opener:
            send = opener.return_value.open
            for cfg, raw in malformed:
                with self.subTest(raw=raw[:24]):
                    send.reset_mock()
                    send.side_effect = [reply(raw)]
                    body = review.analyze(get, PR, dict(cfg, **BACKUP))
                    self.assertIn("INVALID_JSON", body)
                    self.assertTrue(body.endswith(review.FALLBACK))
                    send.assert_called_once()
            send.side_effect = [reply(b'{"id":1,"id":2}')]
            self.assertEqual(review.request("https://api.github.com/repos/test", "fake"), {"id": 2})

    def test_ambiguous_successful_post_is_never_replayed_or_failed_over(self):
        raw = b'{"id":"duplicate",' + json.dumps(completed()).encode()[1:]
        cfg = dict(BG, **BACKUP, FALLBACK_API_FORMAT="responses", FALLBACK_BACKGROUND="true")
        with patch.object(review, "build_opener") as opener:
            send = opener.return_value.open
            send.return_value.__enter__.return_value.read.return_value = raw
            with self.assertRaisesRegex(ReviewFailure, "INVALID_JSON"):
                self.analyze(cfg)
            with self.assertRaisesRegex(ReviewFailure, "UNKNOWN_SPEND"):
                self.analyze(cfg, resume=True)
            send.assert_called_once()

    def test_known_auth_failure_retains_charge_and_allows_rotated_key(self):
        with (
            patch.object(review, "request", side_effect=[QUEUED, http(401, {})]) as send,
            self.assertRaisesRegex(ReviewFailure, "AUTHENTICATION_FAILED"),
        ):
            self.analyze()
        self.assertEqual([len(c.args) for c in send.call_args_list], [3, 2])
        with pass_journal(self.path, resume=True) as journal:
            query = "SELECT reads,in_flight,read_error,response_id FROM passes"
            self.assertEqual(
                journal.db.execute(query).fetchone(), (1, 0, "AUTHENTICATION_FAILED", "resp_1")
            )
            original = journal.db.execute("SELECT expires FROM review").fetchone()
        with patch.object(review, "request", return_value=completed()) as send:
            with self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"):
                self.analyze(dict(BG, REVIEW_PROJECT_ID="other"), resume=True)
            send.assert_not_called()
            self.assertIn("CLEAR", self.analyze(dict(BG, REVIEW_API_KEY="rotated"), resume=True))
            send.assert_called_once()
            self.assertEqual(
                send.call_args.args, (CONFIG["API_BASE_URL"] + "/responses/resp_1", "rotated")
            )
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(journal.db.execute(query).fetchone(), (2, 0, None, "resp_1"))
            self.assertEqual(journal.db.execute("SELECT expires FROM review").fetchone(), original)

    def test_missing_response_is_terminal_before_replaying_earlier_pass(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        with patch.object(
            review, "request", side_effect=[completed(), dict(QUEUED, id="b"), http(404, {})]
        ) as send:
            for resume in (False, True):
                with self.assertRaisesRegex(ReviewFailure, "MISSING_RESPONSE"):
                    self.analyze(cfg, resume=resume)
            self.assertEqual(send.call_count, 3)
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute(
                    "SELECT reads,in_flight,read_error FROM passes WHERE turn=2"
                ).fetchone(),
                (1, 0, "MISSING_RESPONSE"),
            )

    def test_invalid_get_envelope_is_terminal_and_never_reaches_render(self):
        with patch.object(review, "build_opener") as opener:
            send = opener.return_value.open
            first, second = MagicMock(), MagicMock()
            first.__enter__.return_value.read.return_value = json.dumps(QUEUED).encode()
            second.__enter__.return_value.read.return_value = (
                b'{"x":-Infinity,' + json.dumps(completed()).encode()[1:]
            )
            send.side_effect = [first, second]
            for resume in (False, True):
                with self.assertRaisesRegex(ReviewFailure, "INVALID_JSON"):
                    self.analyze(resume=resume)
            self.assertEqual(send.call_count, 2)

    def test_auth_error_cannot_refresh_recovery_limits_or_trigger_fallback(self):
        cfg = dict(BG, **BACKUP, FALLBACK_API_FORMAT="responses", FALLBACK_BACKGROUND="true")
        with patch.object(review, "request", return_value=completed()):
            self.analyze(cfg)
        for code in (401, 403, 401):
            with (
                patch.object(review, "request", side_effect=http(code, {})) as send,
                self.assertRaisesRegex(ReviewFailure, "AUTHENTICATION_FAILED"),
            ):
                self.analyze(cfg, resume=True)
            send.assert_called_once()
            self.assertEqual(
                send.call_args.args, (CONFIG["API_BASE_URL"] + "/responses/resp_1", "fake")
            )
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "POLL_LIMIT"),
        ):
            self.analyze(dict(cfg, REVIEW_API_KEY="rotated"), resume=True)
        send.assert_not_called()
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute("SELECT reads,recovery_reads,in_flight FROM passes").fetchone(),
                (0, 3, 0),
            )

    def test_lost_error_commit_holds_the_read(self):
        with (
            patch.object(review, "request", side_effect=[QUEUED, http(404, {})]),
            patch.object(PassJournal, "after_read", side_effect=sqlite3.OperationalError()),
            self.assertRaisesRegex(ReviewFailure, "JOURNAL_ERROR"),
        ):
            self.analyze()
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "UNRESOLVED_READ"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute("SELECT reads,in_flight,read_error FROM passes").fetchone(),
                (1, 1, None),
            )

    def test_saved_error_cannot_supply_arbitrary_diagnostic_text(self):
        with patch.object(review, "request", return_value=completed()):
            self.analyze()
        with pass_journal(self.path, resume=True) as journal, journal.db:
            journal.db.execute("UPDATE passes SET read_error='private detail'")
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "^JOURNAL_ERROR$"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()

    def test_v2_upgrade_preserves_saved_state_and_interrupted_read(self):
        with pass_journal(self.path, resume=False) as journal:
            journal.start("identity", 600)
            journal.reserve(1, "evidence")
            journal.accepted(1, 0, "resp_1")
            journal.before_read(1)
            journal.after_read(1, 1, 31)
            journal.before_read(1)
            journal.db.execute("DROP TABLE cooldowns")
            journal.db.execute("ALTER TABLE passes DROP COLUMN answer_digest")
            journal.db.execute("ALTER TABLE passes DROP COLUMN read_error")
            journal.db.execute("PRAGMA user_version = 2")
            saved = journal.db.execute("SELECT * FROM passes").fetchone()
            review_row = journal.db.execute("SELECT * FROM review").fetchone()
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(journal.db.execute("PRAGMA user_version").fetchone(), (5,))
            self.assertEqual(
                journal.db.execute("SELECT * FROM passes").fetchone(), (*saved, None, None)
            )
            self.assertEqual(journal.db.execute("SELECT * FROM review").fetchone(), review_row)
            with self.assertRaisesRegex(ReviewFailure, "UNRESOLVED_READ"):
                journal.start("identity", 600)

    def test_poll_lock_covers_retry_commit_across_processes(self):
        # The competing process must never enter send(), even just before commit.
        rival = """
import sys, time
from pathlib import Path
from automation.pass_journal import pass_journal
from automation.providers import Provider
from automation.diagnostics import ReviewFailure
route = Provider("https://example.com/api/v1", "demo", "fake", True, True, 1)
def send(*args, **kwargs):
    raise AssertionError("concurrent read")
try:
    with pass_journal(Path(sys.argv[1]), resume=True) as journal:
        route.poll(send, "resp_1", time.monotonic()+30, 1, journal, resume=True)
except ReviewFailure as exc:
    assert exc.category == "POLL_BUSY"
else:
    raise AssertionError("expected busy")
"""

        def interrupt_cooldown(delay):
            # The subprocess wait loop also sleeps, but only the poller waits 31s.
            if delay >= 31:
                raise KeyboardInterrupt

        def compete(method):
            def probe(journal, *args, **kwargs):
                subprocess.run([sys.executable, "-c", rival, str(self.path)], check=True, timeout=8)
                return method(journal, *args, **kwargs)

            return probe

        with (
            patch.object(PassJournal, "poll_state", compete(PassJournal.poll_state)),
            patch.object(PassJournal, "after_read", compete(PassJournal.after_read)),
            patch.object(
                review,
                "request",
                side_effect=[QUEUED, http(headers={"Retry-After": "31"})],
            ),
            patch("automation.providers.time.sleep", side_effect=interrupt_cooldown),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze()
        self.sleep.reset_mock()
        with patch.object(review, "request", return_value=completed()):
            self.assertIn("CLEAR", self.analyze(resume=True))
        self.assertGreater(self.sleep.call_args.args[0], 29)

    def test_completed_at_read_limit_can_rebuild_under_original_deadline(self):
        cfg = dict(BG, REVIEW_TURNS="3", MODEL_TIMEOUT_SECONDS="1200")
        a = completed(data={"findings": [finding("saved first")], "gaps": []})
        b, c = completed("b"), completed("c")
        # Complete pass one at its last permitted GET. Stop after saving pass two's handle.
        with (
            patch.object(
                review, "request", side_effect=[QUEUED] * 60 + [a, dict(QUEUED, id="b")]
            ) as first,
            patch(
                "automation.providers.time.sleep", side_effect=[None] * 60 + [KeyboardInterrupt()]
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)
        self.assertEqual(first.call_count, 62)
        self.assertEqual(self.rows(), [(1, 0, "resp_1"), (2, 0, "b")])
        with patch.object(review, "request", side_effect=[a, b, c]) as restart:
            self.assertIn("CLEAR", self.analyze(cfg, resume=True))
        self.assertEqual([len(x.args) for x in restart.call_args_list], [2, 2, 3])
        self.assertIn("saved first", str(restart.call_args.args[2]))
        for _ in range(2):
            with patch.object(review, "request", side_effect=[a, b, c]) as reads:
                self.assertIn("CLEAR", self.analyze(cfg, resume=True))
            self.assertEqual([len(x.args) for x in reads.call_args_list], [2, 2, 2])
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "POLL_LIMIT"),
        ):
            self.analyze(cfg, resume=True)
        send.assert_not_called()
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(
                journal.db.execute(
                    "SELECT reads, recovery_reads FROM passes WHERE turn=1"
                ).fetchone(),
                (60, 3),
            )

    def test_unfinished_read_limit_has_no_recovery_allowance(self):
        with (
            patch.object(review, "request", side_effect=[QUEUED] * 61),
            self.assertRaisesRegex(ReviewFailure, "POLL_LIMIT"),
        ):
            self.analyze()
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "POLL_LIMIT"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()

    def test_uncommitted_get_outcome_holds_the_whole_generation(self):
        cfg = dict(BG, REVIEW_TURNS="3")
        with (
            patch.object(
                review,
                "request",
                side_effect=[
                    completed(),
                    dict(QUEUED, id="b"),
                    http(headers={"Retry-After": "43"}),
                ],
            ),
            patch.object(PassJournal, "after_read", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(cfg)
        with (
            patch.object(review, "request", return_value=completed()) as send,
            self.assertRaisesRegex(ReviewFailure, "UNRESOLVED_READ"),
        ):
            self.analyze(cfg, resume=True)
        send.assert_not_called()

    def test_crash_inside_recovery_get_is_not_retry_permission(self):
        with patch.object(review, "request", return_value=completed()):
            self.analyze()
        with (
            patch.object(review, "request", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.analyze(resume=True)
        with (
            patch.object(review, "request", return_value=completed()) as send,
            self.assertRaisesRegex(ReviewFailure, "UNRESOLVED_READ"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()

    def test_provider_shape_failures_have_fixed_diagnostics(self):
        route = review.providers.Provider.read(BG)
        for details in ("private", [], 1, {"reason": []}):
            with (
                self.subTest(details=details),
                self.assertRaisesRegex(ReviewFailure, "INVALID_REVIEW_SCHEMA"),
            ):
                route.retrieve(
                    MagicMock(
                        return_value=dict(QUEUED, status="incomplete", incomplete_details=details)
                    ),
                    "resp_1",
                    1,
                )
        message = completed()["output"][1]
        for output in (
            None,
            "x",
            {},
            [None],
            [1],
            [{}],
            [dict(message, content="x")],
            [dict(message, content=[None])],
            [dict(message, content=[{}])],
            [dict(message, content=[{"type": "output_text"}])],
        ):
            with (
                self.subTest(output=output),
                self.assertRaisesRegex(ReviewFailure, "INVALID_REVIEW_SCHEMA"),
            ):
                route.parse(dict(completed(), output=output), lambda _: None)

    def test_duplicate_assistant_fields_cannot_hide_findings_or_gaps(self):
        for text in (
            '{"findings":[{}],"findings":[],"gaps":[]}',
            '{"findings":[],"gaps":["lost"],"gaps":[]}',
            '{"findings":[],"gaps":[],"nested":{"x":1,"x":2}}',
        ):
            answer = completed()
            answer["output"][1]["content"] = [{"type": "output_text", "text": text}]
            chat = completion()
            chat["choices"][0]["message"]["content"] = text
            for cfg, reply in ((BG, answer), (CONFIG, chat)):
                with (
                    self.subTest(text=text, cfg=cfg["MODEL"]),
                    patch.object(review, "request", return_value=reply) as send,
                ):
                    body = review.analyze(get, PR, dict(cfg, REVIEW_TURNS="3"))
                    self.assertIn("INVALID_JSON", body)
                    self.assertNotIn("**CLEAR**", body)
                    send.assert_called_once()

    def test_nonstandard_rejection_numbers_never_authorize_fallback(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            error = http(body={"error": {"code": "rate_limit_exceeded", "nested": [value]}})
            with (
                self.subTest(value=value),
                patch.object(review, "request", side_effect=[error, completion()]) as send,
            ):
                self.assertIn("RATE_LIMITED", review.analyze(get, PR, dict(BG, **BACKUP)))
                send.assert_called_once()

    def test_disconnect_before_headers_only_retries_get(self):
        def reply(value):
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps(value).encode()
            return response

        with patch.object(review, "build_opener") as opener:
            send = opener.return_value.open
            send.side_effect = [reply(QUEUED), RemoteDisconnected(), reply(completed())]
            self.assertIn("CLEAR", review.analyze(get, PR, dict(BG, **BACKUP)))
            self.assertEqual(
                [c.args[0].get_method() for c in send.call_args_list], ["POST", "GET", "GET"]
            )
            send.reset_mock()
            send.side_effect = [reply(QUEUED)] + [RemoteDisconnected() for _ in range(3)]
            self.assertIn("PROVIDER_UNAVAILABLE", review.analyze(get, PR, BG))
            self.assertEqual(send.call_count, 4)
            send.reset_mock()
            send.side_effect = [RemoteDisconnected()]
            cfg = dict(BG, **BACKUP, FALLBACK_API_FORMAT="responses", FALLBACK_BACKGROUND="true")
            with self.assertRaises(ReviewFailure):
                self.analyze(cfg)
            with self.assertRaisesRegex(ReviewFailure, "UNKNOWN_SPEND"):
                self.analyze(cfg, resume=True)
            send.assert_called_once()

    def test_version_one_cannot_prove_last_read_was_resolved(self):
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE passes(turn INTEGER PRIMARY KEY, fingerprint TEXT, fallback INTEGER,
                  response_id TEXT, reads INTEGER, failures INTEGER, retry_at REAL,
                  UNIQUE(fallback,response_id));
                INSERT INTO passes VALUES(1,'original',0,'resp_1',60,2,123);
                PRAGMA user_version=1;
            """)
        db.close()
        before = self.path.read_bytes()
        with (
            patch.object(review, "request") as send,
            self.assertRaisesRegex(ReviewFailure, "JOURNAL_VERSION"),
        ):
            self.analyze(resume=True)
        send.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_get_reservation_and_outcome_are_durable_across_failed_commits(self):
        with pass_journal(self.path, resume=False) as journal:
            journal.start("identity", 600)
            journal.reserve(1, "evidence")
            journal.accepted(1, 0, "resp_1")
            journal.before_read(1)
            query = "SELECT reads, in_flight, failures, retry_at FROM passes"
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as other:
                self.assertEqual(other.execute(query).fetchone(), (1, 1, 0, 0))
            journal.db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON passes
                               BEGIN SELECT RAISE(ABORT,'write failed'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                journal.after_read(1, 1, 31)
        with pass_journal(self.path, resume=True) as journal:
            self.assertEqual(journal.db.execute(query).fetchone(), (1, 1, 0, 0))
            with self.assertRaisesRegex(ReviewFailure, "UNRESOLVED_READ"):
                journal.poll_state(1)

    def test_chat_message_and_content_shape_failures_are_categorized(self):
        route = review.providers.Provider.read(CONFIG)
        for choices in (
            {"bad": 1},
            [None],
            [{"finish_reason": "stop", "message": "bad"}],
            [{"finish_reason": "stop", "message": {"content": ["bad"]}}],
        ):
            with (
                self.subTest(choices=choices),
                self.assertRaisesRegex(ReviewFailure, "INVALID_REVIEW_SCHEMA"),
            ):
                route.parse({"choices": choices}, lambda _: None)
