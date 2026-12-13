"""Offline generation and cross-run protocol tests."""

import base64
import copy
import json
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from cryptography.fernet import Fernet
from test_review import CONFIG, EMPTY, PR, completion, get

from automation import providers, review, webhooks
from automation.supplement import Supplement

RESP = dict(CONFIG, API_FORMAT="responses")
BG = dict(RESP, BACKGROUND="true")
BACKUP = dict(
    FALLBACK_API_BASE_URL="https://backup.example/v1",
    FALLBACK_MODEL="backup",
    FALLBACK_REVIEW_API_KEY="other-key",
)
QUEUED = {"status": "queued", "id": "resp_1"}
FAILED = dict(QUEUED, status="failed", error={"code": "server_error"})
ACK = {"accepted": True}


def completed(job="resp_1", data=EMPTY):
    return dict(
        id=job,
        status="completed",
        output=[
            {"type": "reasoning"},
            {
                "type": "message",
                "content": [{"type": "output_text", "text": json.dumps(data)}],
            },
        ],
        usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )


def http(code):
    error = HTTPError("https://example.com", code, "private provider error", {}, None)
    error.close()
    return error


class Providers(unittest.TestCase):
    @patch("automation.review.summary")
    def test_sync_responses(self, summary):
        with patch("automation.review.request", return_value=completed()) as send:
            self.assertIn("CLEAR", review.analyze(get, PR, dict(RESP, **BACKUP)))
        send.assert_called_once()
        url, key, body = send.call_args.args
        self.assertEqual((url, key), (CONFIG["API_BASE_URL"] + "/responses", "fake"))
        self.assertEqual(set(body), {"model", "instructions", "input"})
        self.assertIn("1,000 visible output tokens", body["instructions"])
        self.assertNotIn("background", body)
        self.assertIn("return 2", body["input"])
        self.assertNotIn("return 2", body["instructions"])
        self.assertIn("input_tokens: 10", str(summary.call_args_list))

    def test_invalid_settings_before_generation(self):
        for updates in (
            {"BACKGROUND": "true"},
            {"COMPLETION_MODE": "webhook"},
            {"FALLBACK_MODEL": "m"},
            {"API_FORMAT": "batch"},
            {"API_BASE_URL": "https://user@a.com"},
            {
                "API_FORMAT": "responses",
                "BACKGROUND": "true",
                "COMPLETION_MODE": "webhook",
            },
        ):
            with (
                self.subTest(updates=updates),
                patch("automation.review.request") as send,
            ):
                self.assertIn("INCOMPLETE", review.analyze(get, PR, dict(CONFIG, **updates)))
                send.assert_not_called()

    def test_rejections_and_transport(self):
        for failure in (
            http(429),
            URLError(socket.gaierror()),
            ConnectionRefusedError(),
        ):
            with patch("automation.review.request", side_effect=[failure, completion()]) as send:
                cfg = dict(CONFIG, **BACKUP)
                self.assertIn("CLEAR", review.analyze(get, PR, cfg))
                first, second = send.call_args_list
                self.assertEqual(
                    second.args[:2],
                    ("https://backup.example/v1/chat/completions", "other-key"),
                )
                self.assertEqual(first.args[2]["messages"], second.args[2]["messages"])
                self.assertEqual(set(second.args[2]), {"model", "messages"})

    def test_no_ambiguous_resubmission(self):
        for failure in (
            http(400),
            http(401),
            http(502),
            TimeoutError(),
            URLError(TimeoutError()),
            ConnectionResetError(),
            dict(QUEUED, status="incomplete"),
            dict(QUEUED, status="cancelled"),
            {},
            dict(
                completed(),
                output=[{"type": "message", "content": [{"type": "refusal"}]}],
            ),
        ):
            with patch("automation.review.request", side_effect=[failure]) as send:
                self.assertIn("INCOMPLETE", review.analyze(get, PR, dict(RESP, **BACKUP)))
                send.assert_called_once()

    def test_both_fail(self):
        with patch("automation.review.request", side_effect=[http(429), http(429)]) as send:
            self.assertIn("INCOMPLETE", review.analyze(get, PR, dict(CONFIG, **BACKUP)))
            self.assertEqual(send.call_count, 2)

    @patch("automation.providers.time.sleep")
    def test_poll_retries_only_retrieval(self, sleep):
        responses = [
            QUEUED,
            http(503),
            TimeoutError(),
            dict(QUEUED, status="in_progress"),
            completed(),
        ]
        with patch("automation.review.request", side_effect=responses) as send:
            self.assertIn("CLEAR", review.analyze(get, PR, dict(BG, **BACKUP)))
        first, *others = send.call_args_list
        self.assertTrue(first.args[2]["background"])
        self.assertEqual(set(first.args[2]), {"background", "model", "instructions", "input"})
        for call in others:
            self.assertEqual(call.args, (first.args[0] + "/resp_1", "fake"))
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2, 4, 8])

    @patch("automation.providers.time.sleep")
    def test_cross_format_fallback(self, _):
        with patch(
            "automation.review.request", side_effect=[http(429), QUEUED, completed()]
        ) as send:
            cfg = dict(
                CONFIG,
                **BACKUP,
                FALLBACK_API_FORMAT="responses",
                FALLBACK_BACKGROUND="true",
            )
            self.assertIn("CLEAR", review.analyze(get, PR, cfg))
            first, second, last = send.call_args_list
            self.assertEqual(first.args[2]["messages"][1]["content"], second.args[2]["input"])
            self.assertEqual(
                first.args[2]["messages"][0]["content"], second.args[2]["instructions"]
            )
            self.assertEqual(set(second.args[2]), {"background", "model", "instructions", "input"})
            self.assertEqual(last.args, ("https://backup.example/v1/responses/resp_1", "other-key"))
        with patch("automation.review.request", side_effect=[QUEUED, FAILED, completion()]):
            self.assertIn("CLEAR", review.analyze(get, PR, dict(BG, **BACKUP)))

    def test_provider_exhaustion_does_not_fail_over(self):
        truncated = dict(
            QUEUED, status="incomplete", incomplete_details={"reason": "max_output_tokens"}
        )
        with patch("automation.review.request", return_value=truncated) as send:
            body = review.analyze(get, PR, dict(BG, **BACKUP))
            self.assertIn("OUTPUT_TOKEN_LIMIT", body)
            send.assert_called_once()

    def test_background_preview_skips_registration_and_fallback(self):
        cfg = dict(BG, **BACKUP, BUDGET_PREVIEW="true", COMPLETION_MODE="webhook")
        with (
            patch("automation.review.request") as send,
            patch("automation.webhooks.snapshot") as save,
        ):
            self.assertIsNone(review.analyze(get, PR, cfg))
            send.assert_not_called()
            save.assert_not_called()

    def test_cancel_and_validate_ids(self):
        route = providers.Provider.read(BG)
        send = Mock(return_value=dict(QUEUED, status="cancelled"))
        route.poll(send, "resp_1", time.monotonic())
        self.assertTrue(send.call_args.args[0].endswith("/responses/resp_1/cancel"))
        with self.assertRaises(ValueError):
            route.retrieve(send, "../path", 1)
        with self.assertRaises(ValueError):
            route.retrieve(send, "resp_2", 1)


class Callbacks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name, "output")
        self.blob = Path(tmp.name, "review.enc")
        self.cfg = dict(
            BG,
            COMPLETION_MODE="webhook",
            RUNNER_TEMP=tmp.name,
            GITHUB_OUTPUT=self.output,
            GITHUB_RUN_ID="123",
            REVIEW_STATE_KEY=Fernet.generate_key().decode(),
            WEBHOOK_REGISTRATION_URL="https://receiver.example/register",
            WEBHOOK_REGISTRATION_TOKEN="register-token",
            UPLOADED="success",
        )

    def submit(self, replies=None):
        with patch("automation.review.request", side_effect=replies or [QUEUED]):
            review.run_review(get, self.cfg)
        self.assertEqual(self.output.read_text(), "deferred=true\n")
        self.assertNotIn(b"return 2", self.blob.read_bytes())
        self.output.write_text("")
        return webhooks.restore(self.cfg, providers.configured(self.cfg))["registration"]

    def comment(self):
        return base64.b64decode(self.output.read_text().split("comment=")[1]).decode()

    def test_register_and_complete(self):
        reg = self.submit()
        with patch("automation.review.request", return_value=ACK) as send:
            review.resume_review(get, self.cfg)
            self.assertEqual(
                send.call_args.args,
                ("https://receiver.example/register", "register-token", reg),
            )
            self.assertNotIn("return 2", str(reg))
            self.assertEqual(self.output.read_text(), "")
        with patch("automation.review.request", side_effect=[completed(), ACK]) as send:
            review.resume_review(get, dict(self.cfg, GITHUB_RUN_ID="222"), reg)
            self.assertIn("CLEAR", self.comment())
            self.assertEqual(send.call_args.args[0], "https://receiver.example/claim")
        self.output.write_text("")
        with patch("automation.review.request", side_effect=[completed(), {"accepted": False}]):
            review.resume_review(get, self.cfg, reg)
            self.assertEqual(self.output.read_text(), "")

    def test_private_state_survives(self):
        supplement = Supplement(tickets=[dict(id="L1", criteria={}, title="sensitive")])
        with patch("automation.review.collect", return_value=supplement):
            reg = self.submit()
        data = dict(EMPTY, gaps=["sensitive"])
        with patch("automation.review.request", side_effect=[completed(data=data), ACK]):
            review.resume_review(get, self.cfg, reg)
            self.assertIn("INCOMPLETE", self.comment())
            self.assertNotIn("sensitive", self.comment())

    def test_reject_changed_context(self):
        reg = self.submit()
        with patch("automation.review.request") as send:
            for cfg, event in [
                (dict(self.cfg, GITHUB_REPOSITORY="different/project"), reg),
                (dict(self.cfg, MODEL="changed"), reg),
                (self.cfg, dict(reg, job_id="other")),
                (self.cfg, dict(reg, run_id="42")),
                (self.cfg, dict(reg, attempt=2)),
            ]:
                with self.assertRaises(ValueError):
                    review.resume_review(get, cfg, event)
            pr = copy.deepcopy(PR)
            pr["base"]["sha"] = "b" * 40
            review.resume_review(lambda _: pr, self.cfg, reg)
            self.blob.write_bytes(self.blob.read_bytes()[:-5])
            with self.assertRaises(ValueError):
                review.resume_review(get, self.cfg, reg)
            send.assert_not_called()

    def test_early_and_expired(self):
        reg = self.submit()
        with patch("automation.review.request", return_value=QUEUED) as send:
            review.resume_review(get, self.cfg, reg)
            send.assert_called_once()
            self.assertEqual(self.output.read_text(), "")
        with (
            patch("time.time", return_value=time.time() + 1850),
            patch(
                "automation.review.request",
                side_effect=[QUEUED, ACK, dict(QUEUED, status="cancelled")],
            ) as send,
        ):
            review.resume_review(get, self.cfg, reg)
            self.assertTrue(send.call_args.args[0].endswith("/cancel"))
            self.assertIn("INCOMPLETE", self.comment())

    def test_registration_failure_recovers_same_job(self):
        self.submit()
        with patch("automation.review.request", side_effect=[TimeoutError(), completed()]) as send:
            review.resume_review(get, self.cfg)
            self.assertEqual(len(send.call_args.args), 2)
            self.assertIn("CLEAR", self.comment())

    def test_webhook_to_webhook(self):
        self.cfg.update(
            **BACKUP,
            FALLBACK_API_FORMAT="responses",
            FALLBACK_BACKGROUND="true",
            FALLBACK_COMPLETION_MODE="webhook",
        )
        reg = self.submit()
        self.cfg["GITHUB_RUN_ID"] = "456"
        with patch(
            "automation.review.request",
            side_effect=[FAILED, ACK, dict(QUEUED, id="resp_2")],
        ) as send:
            review.resume_review(get, self.cfg, reg)
            self.assertEqual(send.call_args.args[1], "other-key")
        second = webhooks.restore(self.cfg, providers.configured(self.cfg))["registration"]
        self.assertEqual(second["review_id"], reg["review_id"])
        self.assertEqual((second["run_id"], second["attempt"]), ("456", 2))
        with patch("automation.review.request", side_effect=[completed("resp_2"), ACK]) as send:
            review.resume_review(get, self.cfg, second)
            self.assertIn("CLEAR", self.comment())
            self.assertEqual(send.call_args_list[0].args[1], "other-key")

    def test_sync_fallback_and_replay(self):
        self.cfg.update(BACKUP)
        reg = self.submit()
        with patch("automation.review.request", side_effect=[FAILED, ACK, completion()]):
            review.resume_review(get, self.cfg, reg)
            self.assertIn("CLEAR", self.comment())
        with patch("automation.review.request", side_effect=[FAILED, {"accepted": False}]) as send:
            review.resume_review(get, self.cfg, reg)
            self.assertEqual(send.call_count, 2)

    def test_sync_primary_uses_receiver_only_on_background_fallback(self):
        self.cfg.update(
            **BACKUP,
            API_FORMAT="chat_completions",
            BACKGROUND="false",
            COMPLETION_MODE="poll",
            FALLBACK_API_FORMAT="responses",
            FALLBACK_BACKGROUND="true",
            FALLBACK_COMPLETION_MODE="webhook",
        )
        with patch("automation.review.request", return_value=completion()) as send:
            self.assertIn("CLEAR", review.analyze(get, PR, self.cfg))
            send.assert_called_once()
            self.assertFalse(self.blob.exists())
        reg = self.submit([http(429), QUEUED])
        self.assertEqual((reg["provider_role"], reg["attempt"]), ("fallback", 2))
        with patch("automation.review.request", side_effect=[FAILED, ACK]) as send:
            review.resume_review(get, self.cfg, reg)
            self.assertIn("INCOMPLETE", self.comment())
            self.assertEqual(send.call_count, 2)

    @patch("automation.providers.time.sleep")
    def test_retry_callback_read_and_fail_closed_on_unavailable_claim(self, _):
        self.cfg.update(BACKUP)
        reg = self.submit()
        with patch(
            "automation.review.request", side_effect=[http(503), FAILED, TimeoutError()]
        ) as send:
            review.resume_review(get, self.cfg, reg)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(self.output.read_text(), "")

    def test_reject_expired_snapshot(self):
        reg = self.submit()
        with patch("time.time", return_value=time.time() + 5500), self.assertRaises(ValueError):
            review.resume_review(get, self.cfg, reg)
