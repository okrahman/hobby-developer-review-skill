import subprocess
import unittest
from unittest.mock import Mock, call, patch

from scripts.c3d_startup_deadline import TemporaryAPIError, api as github_api, watch


REPO = "example/reviewer"
LABEL = "c3d-" + "a" * 32
RUN = "repos/example/reviewer/actions/runs/7"
JOB = "repos/example/reviewer/actions/jobs/9"
QUEUED = {"id": 9, "run_id": 7, "labels": [LABEL], "status": "queued"}
FIRST_ATTEMPT = {"id": 7, "run_attempt": 1, "status": "in_progress"}


def clock(start):
    def advance(seconds):
        nonlocal start
        start += seconds

    return lambda: start, Mock(side_effect=advance)


class StartupDeadline(unittest.TestCase):
    def watch(self, api, now=lambda: 100, sleep=None):
        return watch(api, REPO, 7, 9, LABEL, 100, now=now, sleep=sleep or Mock())

    def test_cancels_confirmed_queued_job_at_deadline(self):
        api = Mock(side_effect=[QUEUED, QUEUED, FIRST_ATTEMPT, QUEUED, None])
        sleep = Mock()
        self.watch(api, now=Mock(side_effect=[98, 98, 100]), sleep=sleep)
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
        now, sleep = clock(98)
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
        now, sleep = clock(100)
        api = Mock(side_effect=TemporaryAPIError())
        with self.assertRaises(TemporaryAPIError):
            self.watch(api, now=now, sleep=sleep)
        self.assertGreater(api.call_count, 1)
        self.assertLess(now(), 130)
        self.assertTrue(all(attempt == call(JOB) for attempt in api.call_args_list))

    def test_reconciles_an_unconfirmed_cancellation_without_repeating_the_write(self):
        now, sleep = clock(100)
        api = Mock(side_effect=[
            QUEUED, FIRST_ATTEMPT, QUEUED, TemporaryAPIError(), FIRST_ATTEMPT,
            dict(FIRST_ATTEMPT, status="completed"),
        ])
        self.assertIn("unconfirmed cancellation", self.watch(api, now=now, sleep=sleep))
        self.assertEqual(api.call_args_list, [
            call(JOB), call(RUN), call(JOB), call(RUN + "/cancel", method="POST"), call(RUN), call(RUN),
        ])

    def test_cli_status_classifies_transient_errors_and_denied_access(self):
        with patch("scripts.c3d_startup_deadline.subprocess.run") as run:
            run.side_effect = [
                subprocess.TimeoutExpired("gh", 10),
                subprocess.CompletedProcess([], 1, "HTTP/2.0 429 Rate limited\nRetry-After: 9\n\n{}"),
                subprocess.CompletedProcess([], 1, "HTTP/2.0 403 Forbidden\n\n{}"),
            ]
            with self.assertRaises(TemporaryAPIError):
                github_api(JOB)
            with self.assertRaises(TemporaryAPIError) as caught:
                github_api(JOB)
            self.assertEqual(caught.exception.retry_after, 9)
            with self.assertRaises(ValueError):
                github_api(JOB)
