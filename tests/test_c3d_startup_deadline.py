import json
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from scripts.c3d_deadline import MAX_STARTUP_SECONDS
from scripts.c3d_startup_deadline import RECOVERY_SECONDS, TemporaryAPIError, ThrottledAPIError, api as github_api, watch


REPO = "example/reviewer"
LABEL = "c3d-" + "a" * 32
RUN = "repos/example/reviewer/actions/runs/7"
JOB = "repos/example/reviewer/actions/jobs/9"
QUEUED = {"id": 9, "run_id": 7, "labels": [LABEL], "status": "queued"}
FIRST_ATTEMPT = {"id": 7, "run_attempt": 1, "status": "in_progress"}
DEADLINE = 1_800_000_100
SECONDARY_LIMIT = subprocess.CompletedProcess(
    [], 1,
    'HTTP/2.0 403 Forbidden\nX-RateLimit-Remaining: 120\n\n'
    '{"message":"You have exceeded a secondary rate limit. Please wait before retrying."}',
)


def clock(start):
    def advance(seconds):
        nonlocal start
        start += seconds

    return lambda: start, Mock(side_effect=advance)


class StartupDeadline(unittest.TestCase):
    def watch(self, api, now=lambda: DEADLINE, sleep=None):
        return watch(api, REPO, 7, 9, LABEL, DEADLINE, now=now, sleep=sleep or Mock())

    def test_cancels_confirmed_queued_job_at_deadline(self):
        api = Mock(side_effect=[QUEUED, QUEUED, FIRST_ATTEMPT, QUEUED, None])
        now, sleep = clock(DEADLINE - 2)
        self.watch(api, now=now, sleep=sleep)
        sleep.assert_called_once_with(2)
        self.assertEqual(api.call_args_list, [
            call(JOB), call(JOB), call(RUN), call(JOB), call(RUN + "/cancel", method="POST"),
        ])

    def test_rechecks_job_before_cancelling(self):
        for status in ("in_progress", "completed"):
            with self.subTest(status=status):
                api = Mock(side_effect=[QUEUED, FIRST_ATTEMPT, dict(QUEUED, status=status)])
                self.watch(api)
                self.assertEqual(api.call_args_list, [call(JOB), call(RUN), call(JOB)])

    def test_leaves_later_attempt_alone(self):
        api = Mock(side_effect=[QUEUED, dict(FIRST_ATTEMPT, run_attempt=2)])
        self.watch(api)
        self.assertEqual(api.call_args_list, [call(JOB), call(RUN)])

    def test_refuses_a_different_job(self):
        for change in ({"id": 87}, {"run_id": 71}, {"labels": ["other-label"]}):
            with self.subTest(change=change):
                api = Mock(return_value=dict(QUEUED, **change))
                with self.assertRaises(ValueError):
                    self.watch(api)
                api.assert_called_once_with(JOB)

    def test_retries_job_and_run_reads_without_extending_startup_deadline(self):
        now, sleep = clock(DEADLINE - 2)
        api = Mock(side_effect=[
            TemporaryAPIError(), QUEUED, QUEUED, TemporaryAPIError(), FIRST_ATTEMPT, QUEUED, None,
        ])
        self.watch(api, now=now, sleep=sleep)
        self.assertEqual(sleep.call_args_list, [call(1), call(1), call(1)])
        self.assertEqual(api.call_args_list, [
            call(JOB), call(JOB), call(JOB), call(RUN), call(RUN), call(JOB),
            call(RUN + "/cancel", method="POST"),
        ])

    def test_status_retries_stop_without_cancelling_if_github_stays_unreachable(self):
        now, sleep = clock(DEADLINE)
        api = Mock(side_effect=TemporaryAPIError())
        with self.assertRaises(TemporaryAPIError):
            self.watch(api, now=now, sleep=sleep)
        self.assertGreater(api.call_count, 1)
        self.assertLess(now(), DEADLINE + 30)
        self.assertTrue(all(attempt == call(JOB) for attempt in api.call_args_list))

    def test_reconciles_an_unconfirmed_cancellation_without_repeating_the_write(self):
        now, sleep = clock(DEADLINE)
        api = Mock(side_effect=[
            QUEUED, FIRST_ATTEMPT, QUEUED, TemporaryAPIError(), FIRST_ATTEMPT,
            dict(FIRST_ATTEMPT, status="completed"),
        ])
        self.assertIn("unconfirmed cancellation", self.watch(api, now=now, sleep=sleep))
        self.assertEqual(api.call_args_list, [
            call(JOB), call(RUN), call(JOB), call(RUN + "/cancel", method="POST"), call(RUN), call(RUN),
        ])

    def test_unconfirmed_cancellation_reads_stay_inside_the_recovery_window(self):
        now, sleep = clock(DEADLINE)
        script = [QUEUED, FIRST_ATTEMPT, QUEUED, TemporaryAPIError()]
        seen = []

        def api(path, method="GET", timeout=10):
            seen.append((path, now(), timeout))
            item = script.pop(0) if script else FIRST_ATTEMPT
            if isinstance(item, Exception):
                raise item
            return item

        with self.assertRaises(TemporaryAPIError):
            self.watch(api, now=now, sleep=sleep)
        end = DEADLINE + RECOVERY_SECONDS
        reconcile = [(at, cap) for path, at, cap in seen[4:] if path == RUN]
        self.assertTrue(reconcile)
        for at, cap in reconcile:
            self.assertLess(at, end)
            self.assertLessEqual(at + cap, end)

    def test_explicit_throttle_retries_cancellation_after_rechecking_the_target(self):
        now, sleep = clock(DEADLINE)
        api = Mock(side_effect=[
            QUEUED, FIRST_ATTEMPT, QUEUED, ThrottledAPIError(2),
            QUEUED, FIRST_ATTEMPT, QUEUED, None,
        ])
        self.assertIn("accepted the cancellation", self.watch(api, now=now, sleep=sleep))
        sleep.assert_called_once_with(2)
        cancellation = call(RUN + "/cancel", method="POST")
        self.assertEqual(api.call_args_list, [
            call(JOB), call(RUN), call(JOB), cancellation,
            call(JOB), call(RUN), call(JOB), cancellation,
        ])

    def test_throttled_cancel_leaves_a_started_worker_alone(self):
        now, sleep = clock(DEADLINE)
        api = Mock(side_effect=[
            QUEUED, FIRST_ATTEMPT, QUEUED, ThrottledAPIError(2), dict(QUEUED, status="in_progress"),
        ])
        self.watch(api, now=now, sleep=sleep)
        self.assertEqual(api.call_args_list.count(call(RUN + "/cancel", method="POST")), 1)

    def test_throttled_cancel_never_retries_outside_the_recovery_window(self):
        now, sleep = clock(DEADLINE)
        api = Mock(side_effect=[
            QUEUED, FIRST_ATTEMPT, QUEUED, ThrottledAPIError(2),
            QUEUED, FIRST_ATTEMPT, QUEUED, ThrottledAPIError(30),
        ])
        with self.assertRaises(ThrottledAPIError):
            self.watch(api, now=now, sleep=sleep)
        sleep.assert_called_once_with(2)
        self.assertEqual(api.call_args_list.count(call(RUN + "/cancel", method="POST")), 2)

    def test_throttled_cancel_rechecks_the_recovery_window_after_status_reads(self):
        now, sleep = clock(DEADLINE)

        def slow_job():
            sleep(28)
            return QUEUED

        api = Mock(side_effect=[
            QUEUED, FIRST_ATTEMPT, QUEUED, ThrottledAPIError(2),
            QUEUED, FIRST_ATTEMPT, slow_job,
        ])

        def fetch(*args, **kwargs):
            result = api(*args, **kwargs)
            return result() if callable(result) else result

        with self.assertRaises(TimeoutError):
            self.watch(fetch, now=now, sleep=sleep)
        self.assertEqual(api.call_args_list.count(call(RUN + "/cancel", method="POST")), 1)

    def test_watcher_rejects_milliseconds_and_out_of_window_values_without_reading(self):
        api = Mock()
        now = DEADLINE - 10
        for value in (str(DEADLINE * 1000), str(now + MAX_STARTUP_SECONDS + 1), "1.8e9"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                watch(api, REPO, 7, 9, LABEL, value, now=lambda: now)
        api.assert_not_called()

    def test_cli_status_classifies_transient_errors_and_denied_access(self):
        with patch("scripts.c3d_startup_deadline.subprocess.run") as run:
            run.side_effect = [
                subprocess.TimeoutExpired("gh", 10),
                subprocess.CompletedProcess([], 1, "HTTP/2.0 429 Rate limited\nRetry-After: 9\n\n{}"),
                subprocess.CompletedProcess([], 1, "HTTP/2.0 403 Forbidden\n\n{}"),
            ]
            with self.assertRaises(TemporaryAPIError):
                github_api(JOB)
            with self.assertRaises(ThrottledAPIError) as caught:
                github_api(JOB)
            self.assertEqual(caught.exception.retry_after, 9)
            with self.assertRaises(ValueError):
                github_api(JOB)

    def test_interrupted_http_200_status_reads_retry_then_cancel_a_stalled_job(self):
        def response(status, body=None, exit_code=0):
            return subprocess.CompletedProcess([], exit_code, f"HTTP/2.0 {status}\n\n{body or ''}")

        failures = (
            response("200 OK", json.dumps(QUEUED), exit_code=1),
            response("200 OK", '{"id":'),
        )
        for interrupted in failures:
            with self.subTest(interrupted=interrupted), patch(
                "scripts.c3d_startup_deadline.subprocess.run"
            ) as run:
                now, sleep = clock(DEADLINE)
                run.side_effect = [
                    interrupted,
                    response("200 OK", json.dumps(QUEUED)),
                    response("200 OK", json.dumps(FIRST_ATTEMPT)),
                    response("200 OK", json.dumps(QUEUED)),
                    response("202 Accepted"),
                ]
                self.assertIn("accepted the cancellation", self.watch(github_api, now=now, sleep=sleep))
                sleep.assert_called_once_with(1)
                calls = [item.args[0][-2:] for item in run.call_args_list]
                self.assertEqual(calls, [
                    ["GET", JOB], ["GET", JOB], ["GET", RUN], ["GET", JOB], ["POST", RUN + "/cancel"],
                ])

    def test_secondary_rate_limit_without_retry_after_backs_off_for_one_minute(self):
        now, sleep = clock(DEADLINE - 90)
        started = json.dumps(dict(QUEUED, status="in_progress"))
        with patch("scripts.c3d_startup_deadline.subprocess.run") as run:
            run.side_effect = [
                SECONDARY_LIMIT,
                subprocess.CompletedProcess([], 0, "HTTP/2.0 200 OK\n\n" + started),
            ]
            self.watch(github_api, now=now, sleep=sleep)
        sleep.assert_called_once_with(60)
        self.assertEqual([item.args[0][-2:] for item in run.call_args_list], [["GET", JOB], ["GET", JOB]])

    def test_secondary_rate_limit_without_retry_after_respects_the_recovery_window(self):
        now, sleep = clock(DEADLINE)
        with patch("scripts.c3d_startup_deadline.subprocess.run", return_value=SECONDARY_LIMIT) as run:
            with self.assertRaises(ThrottledAPIError):
                self.watch(github_api, now=now, sleep=sleep)
        sleep.assert_not_called()
        run.assert_called_once()

    def test_unrelated_forbidden_responses_are_rejected_without_retry(self):
        for body in (
            '{"message":"Resource not accessible by integration"}',
            '{"documentation_url":"https://example.org/secondary rate limit"}',
            '{"message":',
        ):
            with self.subTest(body=body):
                response = subprocess.CompletedProcess([], 1, "HTTP/2.0 403 Forbidden\n\n" + body)
                sleep = Mock()
                with patch("scripts.c3d_startup_deadline.subprocess.run", return_value=response) as run:
                    with self.assertRaises(ValueError):
                        self.watch(github_api, now=lambda: DEADLINE - 90, sleep=sleep)
                sleep.assert_not_called()
                run.assert_called_once()
