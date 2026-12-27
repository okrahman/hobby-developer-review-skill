"""Saved windowed jobs that a restart, a late poll or a known no-POST could strand. Offline only."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import test_completion_windows as windows
from test_completion_windows import ALTERNATE, CONFIG, MODEL, pull
from test_providers import completed, http
from test_review import BASE
from test_three_pass import finding

from automation import review
from automation.diagnostics import ReviewFailure
from automation.pass_journal import PassJournal
from automation.providers import Provider

THREE = dict(CONFIG, REVIEW_TURNS="3")
FIRST = {"findings": [finding("first pass result")], "gaps": []}
FALLBACK = ALTERNATE["FALLBACK_MODEL"]


def pending(job, model=MODEL):
    return {"status": "queued", "id": job, "model": model}


class WindowRecovery(unittest.TestCase):
    # Borrow the fixtures without importing the class, which would run its tests twice.
    setUp = windows.Windows.setUp
    claim = windows.Windows.claim
    run_pass = windows.Windows.run_pass
    queue = windows.Windows.queue
    clock = windows.Windows.clock

    def fails(self, category, policy=None, **kwargs):
        with self.assertRaises(ReviewFailure) as caught:
            self.run_pass(policy or self.policy, **kwargs)
        self.assertEqual(caught.exception.category, category)

    def calls(self):
        """Return (job, None) for each GET and (None, model) for each POST, then reset."""
        found = [
            (None, c.args[2]["model"]) if len(c.args) == 3 else (c.args[0].rsplit("/", 1)[1], None)
            for c in self.send.call_args_list
        ]
        self.send.reset_mock()
        return found

    def rows(self, columns, path="first"):
        with closing(sqlite3.connect(self.root / path)) as db:
            return db.execute(f"SELECT {columns} FROM passes ORDER BY turn").fetchall()

    def sql(self, statement, *values, path="first"):
        with closing(sqlite3.connect(self.root / path)) as db, db:
            db.execute(statement, values)

    # e2991f34b1cc46df8c91fa2a

    def stall_before_second_poll(self, times):
        """Time out after rebuilding pass one and before charging pass two."""
        original = PassJournal.poll_state

        def stall(journal, turn):
            state = original(journal, turn)
            if turn == 2 and self.rebuilt:
                self.now += 601
            return state

        def send(url, *args, **kwargs):
            self.rebuilt = url.endswith("/first")
            return completed("first", FIRST, MODEL) if self.rebuilt else pending("second")

        for _ in range(times):
            self.rebuilt = False
            self.send.side_effect = send
            with patch.object(PassJournal, "poll_state", stall):
                self.fails("REQUEST_TIMEOUT", config=THREE, resume=True)
            self.now += 200

    def exhausted(self):
        self.clock()
        self.send.side_effect = [completed("first", FIRST, MODEL), pending("second")]
        with (
            patch.object(Provider, "poll", side_effect=InterruptedError),
            self.assertRaises(ReviewFailure),
        ):
            self.run_pass(self.policy, config=THREE)
        self.calls()
        self.stall_before_second_poll(3)
        self.assertEqual(self.calls(), [("first", None)] * 3)
        self.assertEqual(self.rows("reads, recovery_reads"), [(0, 3), (0, 0)])

    def test_exhausted_rebuild_can_still_reach_a_ready_later_job(self):
        self.exhausted()
        blocking = {"findings": [finding("synthesis result", severity="High")], "gaps": []}
        self.send.side_effect = [
            completed("second", model=MODEL),
            completed("first", FIRST, MODEL),
            completed("second", model=MODEL),
            completed("third", blocking, MODEL),
        ]
        body = self.run_pass(self.policy, config=THREE, resume=True)
        self.assertIn("synthesis result", body)
        self.assertEqual(
            self.calls(), [("second", None), ("first", None), ("second", None), (None, MODEL)]
        )
        self.assertEqual(
            self.rows("reads, recovery_reads, completed"), [(0, 4, 1), (2, 0, 1), (0, 0, 1)]
        )

    def test_probe_never_accepts_an_answer_before_the_earlier_digest_matches(self):
        self.exhausted()
        self.send.side_effect = [completed("second", model=MODEL), completed("first", model=MODEL)]
        self.fails("REVIEW_MISMATCH", config=THREE, resume=True)
        self.assertEqual(self.calls(), [("second", None), ("first", None)])
        self.assertEqual(self.rows("completed, answer_digest IS NULL"), [(1, 0), (0, 1)])
        self.fails("REVIEW_MISMATCH", config=THREE, resume=True)
        self.assertEqual(self.calls(), [])

    def test_pending_probe_stops_before_spending_the_new_rebuild_read(self):
        self.exhausted()
        config = dict(THREE, MODEL_TIMEOUT_SECONDS="600")
        self.send.side_effect = [pending("second")]
        with patch.object(PassJournal, "pending_delay", return_value=600.0):
            self.fails("REQUEST_TIMEOUT", config=config, resume=True)
        self.assertEqual(self.calls(), [("second", None)])
        self.assertEqual(self.rows("reads, recovery_reads"), [(0, 3), (1, 0)])

    def test_probe_checks_owner_and_live_target_first(self):
        self.exhausted()
        owners = []

        def claim(key, owner, resume):
            owners.append(key[1])
            return self.claim(key, owner, resume) and key[1] != "second"

        self.fails(
            "RESPONSE_MISMATCH",
            replace(self.policy, claim_response=claim),
            config=THREE,
            resume=True,
        )
        self.assertEqual(owners, ["first", "second"])
        self.assertIsNone(
            self.run_pass(self.policy, config=THREE, resume=True, live=pull(head="b" * 40))
        )
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.rows("reads, recovery_reads"), [(0, 3), (0, 0)])

    def test_repeated_stalls_stay_bounded_by_the_later_read_cap(self):
        self.exhausted()
        for reads, category, count in ((58, "REQUEST_TIMEOUT", 2), (59, "POLL_LIMIT", 0)):
            self.sql("UPDATE passes SET reads=? WHERE turn=2", reads)
            self.sql("UPDATE passes SET recovery_reads=? WHERE turn=1", reads + 3)
            if count:
                self.stall_before_second_poll(1)
            else:
                self.fails(category, config=THREE, resume=True)
            self.assertEqual(len(self.calls()), count)
        self.sql("UPDATE passes SET reads=0, failures=3 WHERE turn=2")
        self.fails("POLL_LIMIT", config=THREE, resume=True)
        self.assertEqual(self.calls(), [])

    def test_ordinary_background_gets_no_probe(self):
        self.clock()
        config = dict(THREE, MODEL_TIMEOUT_SECONDS="1200")
        self.send.side_effect = [completed("first", FIRST, MODEL), pending("second")]
        with (
            patch.object(Provider, "poll", side_effect=InterruptedError),
            self.assertRaises(ReviewFailure),
        ):
            self.run_pass(None, config=config)
        self.sql("UPDATE passes SET recovery_reads=3 WHERE turn=1")
        self.calls()
        self.fails_ordinary("POLL_LIMIT", config=config, resume=True)
        self.assertEqual(self.calls(), [])

    def fails_ordinary(self, category, **kwargs):
        with self.assertRaisesRegex(ReviewFailure, category):
            self.run_pass(None, **kwargs)

    # a655c6ab49a62b8e40b78c6b

    def test_on_time_completion_is_read_before_the_fixed_expiry(self):
        self.clock()
        for accepted, polled in ((40, 28_820), (580, 29_300)):
            for turns in ("1", "3"):
                with self.subTest(accepted=accepted, turns=turns):
                    path = f"{accepted}-{turns}"
                    config = dict(CONFIG, REVIEW_TURNS=turns)
                    policy = replace(self.policy, primary="8h")
                    start = self.now
                    ready = start + accepted + 28_800

                    def send(url, key, *args, path=path, ready=ready, **kwargs):
                        job = "job" + path if not args else f"job{path}-{len(self.posts)}"
                        if args:
                            self.posts.append(job)
                            return completed(job, model=MODEL)
                        return completed(job, model=MODEL) if self.now >= ready else pending(job)

                    self.posts = []
                    self.queue("job" + path, policy, config=config, path=path)
                    self.send.side_effect = send
                    self.now = start + polled
                    if turns == "3":  # Leave only room to read pass one and buy pass two.
                        self.sql(
                            "UPDATE review SET expires=?", start + 29_400 + 2 * 28_800, path=path
                        )
                    for _ in range(4):
                        try:
                            body = self.run_pass(policy, config=config, path=path, resume=True)
                            break
                        except ReviewFailure as exc:
                            self.assertEqual(exc.category, "REQUEST_TIMEOUT")
                            self.now += 30
                    else:
                        self.fail("the finished job was never read")
                    self.assertIn("CLEAR", body)
                    self.assertLess(self.now, start + 29_400)
                    self.assertEqual(len(self.posts), int(turns) - 1)
                    self.send.side_effect = None

    def test_capped_pending_polls_keep_the_read_cap_and_retry_after(self):
        self.clock()
        policy = replace(self.policy, primary="8h")
        start = self.now
        self.queue("job", policy)
        reads = []

        def send(url, key, **kwargs):
            reads.append(self.now - start)
            return pending("job")

        self.send.side_effect = send
        while self.now < start + 29_400:
            before = self.now
            self.fails("REQUEST_TIMEOUT", policy, resume=True)
            ((wait,),) = self.rows("retry_at")
            self.now = max(before + 1, wait)
        self.assertLessEqual(len(reads), 60)
        self.assertEqual(reads[-2:], [29_400 - 120, 29_400 - 15])

        # An explicit provider wait past expiry is honored, never shortened.
        self.send.side_effect = None
        self.queue("other", policy, path="retry", config=dict(CONFIG, REVIEW_PROJECT_ID="p2"))
        self.now += 28_820
        self.send.reset_mock()
        self.send.side_effect = [http(headers={"Retry-After": "700"})]
        config = dict(CONFIG, REVIEW_PROJECT_ID="p2")
        self.fails("REQUEST_TIMEOUT", policy, path="retry", config=config, resume=True)
        self.now += 460
        self.fails("REQUEST_TIMEOUT", policy, path="retry", config=config, resume=True)
        self.assertEqual(self.calls(), [("other", None)])

    # dd55a294dcce2d2f8ef8470e

    def test_window_lost_before_any_post_is_not_unknown_spend(self):
        self.clock()
        original = PassJournal.reserve

        def slow(journal, *args):
            saved = original(journal, *args)
            self.now += 700
            return saved

        with patch.object(PassJournal, "reserve", slow):
            self.fails("REQUEST_TIMEOUT")
        self.fails("REQUEST_TIMEOUT", resume=True)
        self.assertEqual(self.calls(), [])

    def test_session_end_before_any_post_can_submit_once_later(self):
        self.clock()
        config = dict(CONFIG, MODEL_TIMEOUT_SECONDS="30")
        original = PassJournal.reserve

        def slow(journal, *args):
            saved = original(journal, *args)
            self.now += 31
            return saved

        with patch.object(PassJournal, "reserve", slow):
            self.fails("REQUEST_TIMEOUT", config=config)
        self.assertEqual(self.calls(), [])
        self.send.side_effect = [completed("only", model=MODEL)]
        self.assertIn("CLEAR", self.run_pass(self.policy, config=config, resume=True))
        self.assertEqual(self.calls(), [(None, MODEL)])

    def test_unsent_primary_still_needs_the_longest_window_after_a_restart(self):
        self.clock()
        policy = replace(self.policy, fallback="8h")
        original = PassJournal.reserve

        def stop(journal, *args):
            original(journal, *args)
            raise InterruptedError

        with patch.object(PassJournal, "reserve", stop), self.assertRaises(ReviewFailure):
            self.run_pass(policy, config=ALTERNATE)
        self.now += 601  # The 2h primary fits. The 8h alternate no longer does.
        self.fails("REQUEST_TIMEOUT", policy, config=ALTERNATE, resume=True)
        self.assertEqual(self.calls(), [])

    def rejected_then(self, change, category="REQUEST_TIMEOUT", headers=None, **kwargs):
        """Reject the primary, then apply a change at the next live freshness read."""
        original = review.review_current

        def current(*args):
            if self.send.call_count:
                change()
            return original(*args) and not self.stale

        self.stale = False
        self.send.side_effect = [http(headers=headers)]
        with patch.object(review, "review_current", current):
            if category:
                self.fails(category, config=ALTERNATE, **kwargs)
            else:
                self.assertIsNone(self.run_pass(self.policy, config=ALTERNATE, **kwargs))
        self.assertEqual(self.calls(), [(None, MODEL)])

    def test_window_lost_after_definite_rejection_is_not_unknown_spend(self):
        self.clock()
        self.rejected_then(lambda: self.sleep(601))
        self.fails("REQUEST_TIMEOUT", config=ALTERNATE, resume=True)
        self.assertEqual(self.calls(), [])

    def test_rejected_primary_is_never_posted_again_after_a_restart(self):
        self.clock()

        def stale():
            self.stale = True

        self.rejected_then(stale, None)
        self.send.side_effect = [completed("alternate", model=FALLBACK)]
        self.assertIn("CLEAR", self.run_pass(self.policy, config=ALTERNATE, resume=True))
        self.assertEqual(self.calls(), [(None, FALLBACK)])
        self.assertEqual(self.rows("fallback, response_id"), [(1, "alternate")])

    def test_retry_after_is_kept_when_the_alternate_waits_past_the_session(self):
        self.clock()
        self.send.side_effect = [http(headers={"Retry-After": "900"})]
        config = dict(ALTERNATE, FALLBACK_REVIEW_PROJECT_ID=CONFIG["REVIEW_PROJECT_ID"])
        policy = replace(self.policy, primary="8h")
        self.fails("REQUEST_TIMEOUT", policy, config=config)
        self.fails("REQUEST_TIMEOUT", policy, config=config, resume=True)
        self.assertEqual(self.calls(), [(None, MODEL)])
        self.now += 899 - 600 + 2
        self.send.side_effect = [completed("alternate", model=FALLBACK)]
        self.assertIn("CLEAR", self.run_pass(policy, config=config, resume=True))
        self.assertEqual(self.calls(), [(None, FALLBACK)])

    def test_rejection_with_unknown_wait_keeps_its_own_reason(self):
        self.clock()
        self.send.side_effect = [http(headers={"Retry-After": "soon"})]
        self.fails("INVALID_RETRY_AFTER", config=ALTERNATE)
        self.fails("INVALID_RETRY_AFTER", config=ALTERNATE, resume=True)
        self.assertEqual(self.calls(), [(None, MODEL)])

    def test_every_uncertain_post_still_blocks_the_generation(self):
        self.clock()
        cases = {
            "timeout": [TimeoutError()],
            "disconnect": [OSError()],
            "vague 429": [http(body={"error": {"code": "other"}})],
            "server error": [http(500)],
            "no id": [{"status": "queued", "model": MODEL}],
            "alternate timeout": [http(), TimeoutError()],
            "alternate 429": [http(), http()],
        }
        for name, replies in cases.items():
            with self.subTest(name=name):
                self.send.side_effect = replies
                with self.assertRaises(ReviewFailure):
                    self.run_pass(self.policy, config=ALTERNATE, path=name)
                self.assertEqual(len(self.calls()), len(replies))
                self.fails("UNKNOWN_SPEND", config=ALTERNATE, path=name, resume=True)
                self.assertEqual(self.calls(), [])

    def test_kill_during_the_alternate_post_is_unknown_even_after_a_rejection(self):
        self.clock()
        self.send.side_effect = [http(), KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            self.run_pass(self.policy, config=ALTERNATE)
        self.calls()
        self.fails("UNKNOWN_SPEND", config=ALTERNATE, resume=True)
        self.assertEqual(self.calls(), [])

    def test_ordinary_background_keeps_its_intent_after_a_rejection(self):
        self.clock()
        self.send.side_effect = [http()]
        with patch.object(review, "review_current", side_effect=[True, False]):
            self.assertIsNone(self.run_pass(None, config=ALTERNATE))
        self.calls()
        self.fails_ordinary("UNKNOWN_SPEND", config=ALTERNATE, resume=True)
        self.assertEqual(self.calls(), [])

    # 7db20688e1d57d3a59c1f4ea

    def c3d(self, seconds, base=CONFIG):
        """Settings and draft pull request of the disposable runner at a real date."""
        return {
            "config": dict(
                base,
                DRAFT_ADVISORY_ENABLED="true",
                DRAFT_ADVISORY_EXPECTED_BASE_REF="main",
                C3D_AUTHOR_ID="123",
                C3D_BASE=BASE,
                C3D_STARTUP_DEADLINE=str(int(self.now + seconds)),
            ),
            "pr": self.draft(),
        }

    def draft(self, **changes):
        return dict(pull(), draft=True, user={"id": 123}) | changes

    def real_dates(self):
        self.clock()
        self.now = 1_800_000_000.0

    def test_accepted_first_pass_is_read_after_the_startup_deadline(self):
        self.real_dates()
        run = self.c3d(300)
        self.queue("job", self.policy, **run)
        self.assertEqual(self.calls(), [(None, MODEL)])
        self.now += 3600
        for change in (
            {"head": pull(head="b" * 40)["head"]},
            {"user": {"id": 5}},
            {"draft": False},
        ):
            with self.subTest(change=change):
                live = self.draft(**change)
                self.assertIsNone(self.run_pass(self.policy, resume=True, live=live, **run))
        stranger = replace(self.policy, claim_response=lambda *_: False)
        self.fails("RESPONSE_MISMATCH", stranger, resume=True, **run)
        self.assertEqual(self.calls(), [])
        self.send.side_effect = [completed("job", model=MODEL)]
        self.assertIn("CLEAR", self.run_pass(self.policy, resume=True, **run))
        self.assertEqual(self.calls(), [("job", None)])

    def test_startup_deadline_still_blocks_every_new_first_submission(self):
        self.real_dates()
        self.send.return_value = completed("job", model=MODEL)
        late = self.c3d(10)  # Passes during the quiet period before the first submission.
        self.assertIsNone(self.run_pass(self.policy, **late))
        self.assertIsNone(self.run_pass(self.policy, resume=True, **late))
        self.assertEqual(self.calls(), [])
        # The primary was refused and the deadline passed before the alternate.
        run = self.c3d(300, ALTERNATE)
        real = review.review_current

        def slow(*args):
            if self.send.call_count:
                self.now += 301
            return real(*args)

        self.send.side_effect = [http()]
        with patch.object(review, "review_current", slow):
            self.assertIsNone(self.run_pass(self.policy, path="second", **run))
        self.assertIsNone(self.run_pass(self.policy, path="second", resume=True, **run))
        self.assertEqual(self.calls(), [(None, MODEL)])

    def test_startup_deadline_is_unchanged_without_a_discounted_window(self):
        self.real_dates()
        soonest = replace(self.policy, primary="soonest", fallback="soonest")
        for name, policy in (("ordinary", None), ("soonest", soonest)):
            with self.subTest(name=name):
                run = self.c3d(300, dict(CONFIG, MODEL_TIMEOUT_SECONDS="1200"))
                self.queue(name, policy, path=name, **run)
                self.assertEqual(self.calls(), [(None, MODEL)])
                self.now += 301
                self.send.side_effect = [completed(name, model=MODEL)]
                self.assertIsNone(self.run_pass(policy, path=name, resume=True, **run))
                self.assertEqual(self.calls(), [])
                self.send.side_effect = None
