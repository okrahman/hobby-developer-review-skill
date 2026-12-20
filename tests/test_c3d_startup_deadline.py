import unittest
from unittest.mock import Mock, call

from scripts.c3d_startup_deadline import watch


REPO = "example/reviewer"
LABEL = "c3d-" + "a" * 32
RUN = "repos/example/reviewer/actions/runs/7"
JOB = "repos/example/reviewer/actions/jobs/9"
QUEUED = {"id": 9, "run_id": 7, "labels": [LABEL], "status": "queued"}
FIRST_ATTEMPT = {"id": 7, "run_attempt": 1, "status": "in_progress"}


class StartupDeadline(unittest.TestCase):
    def watch(self, api, now=lambda: 100, sleep=None):
        return watch(api, REPO, 7, 9, LABEL, 100, now=now, sleep=sleep or Mock())

    def test_cancels_confirmed_queued_job_at_deadline(self):
        api = Mock(side_effect=[QUEUED, QUEUED, FIRST_ATTEMPT, QUEUED, None])
        sleep = Mock()
        self.watch(api, now=Mock(side_effect=[98, 100]), sleep=sleep)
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
