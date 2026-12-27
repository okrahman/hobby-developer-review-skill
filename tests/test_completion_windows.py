"""Synthetic background jobs only. The hosted workflow cannot set this gate."""

import base64
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from test_providers import BACKUP, BG, completed, http
from test_review import BASE, HEAD, PR, REPO, branch, comparison, file, get
from test_three_pass import finding

from automation import review
from automation.diagnostics import ReviewFailure
from automation.pass_journal import pass_journal
from automation.providers import Provider, WindowedReview

OPENAI = "https://api.openai.com/v1"
MODEL = "gpt-6.2-sol"
CONFIG = dict(BG, API_BASE_URL=OPENAI, MODEL=MODEL)
ALTERNATE = dict(
    CONFIG,
    **BACKUP,
    FALLBACK_API_FORMAT="responses",
    FALLBACK_BACKGROUND="true",
)
ALTERNATE.update(FALLBACK_API_BASE_URL=OPENAI, FALLBACK_MODEL="gpt-6.1-terra")


def pull(number=7, head=HEAD, repo_id=42):
    repo = {"full_name": REPO, "id": repo_id}
    return dict(
        PR,
        number=number,
        head=dict(PR["head"], repo=repo, sha=head),
        base=dict(PR["base"], repo=repo),
    )


class Windows(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.policy = WindowedReview(repository_id=42, generation=1, claim_response=self.claim)
        self.send = self.enterContext(patch.object(review, "request"))
        self.sleep = self.enterContext(patch("automation.providers.time.sleep"))

    def claim(self, key, owner, resume):
        # Fixture for the supervisor's shared durable ID index. Reopen every time.
        with closing(sqlite3.connect(self.root / "claims.db")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY, owner TEXT)")
            if resume:
                return db.execute("SELECT owner FROM jobs WHERE key=?", (str(key),)).fetchone() == (
                    owner,
                )
            return (
                db.execute("INSERT OR IGNORE INTO jobs VALUES (?,?)", (str(key), owner)).rowcount
                == 1
            )

    def run_pass(self, policy, *, config=CONFIG, pr=None, resume=False, path="first", live=None):
        pr = pr or pull()
        number = pr["number"]

        def fetch(url):
            if url == f"/pulls/{number}":
                return live or pr
            if url.startswith(f"/issues/{number}/comments?"):
                return []
            if url == f"/compare/{pr['base']['sha']}...{pr['head']['sha']}?per_page=1":
                return dict(comparison([file()]), base_commit={"sha": pr["base"]["sha"]})
            return get(url)

        with pass_journal(self.root / path, resume=resume) as journal:
            return review.analyze(fetch, pr, config, journal=journal, windowed=policy)

    def test_exact_request_and_tier_only_for_discounted_windows(self):
        for model in ("gpt-6.3-astra", "gpt-6.2-astra", MODEL, "gpt-6.1-terra", "gpt-6-luna"):
            for window in ("2h", "8h", "soonest"):
                with self.subTest(model=model, window=window):
                    policy = self.policy if window == "2h" else replace(self.policy, primary=window)
                    route = Provider.read(dict(CONFIG, MODEL=model), windowed=policy)
                    send = Mock()
                    route.submit(send, "prompt", "data", "", 512, 15)
                    expected = {
                        "model": model,
                        "instructions": "prompt",
                        "input": [{"role": "user", "content": "data"}],
                        "store": False,
                        "background": True,
                        "max_output_tokens": 512,
                        "background_options": {"completion_window": window},
                    }
                    if window != "soonest":
                        expected["service_tier"] = "default"
                        expected["stream"] = False
                    send.assert_called_once_with(
                        OPENAI + "/responses", "fake", expected, timeout=15
                    )

    def test_existing_config_cannot_enable_windows_or_change_pricing(self):
        for background in ("true", "false"):
            config = dict(
                CONFIG, BACKGROUND=background, COMPLETION_WINDOW="8h", SERVICE_TIER="default"
            )
            route = Provider.read(config)
            self.assertEqual(route.settings, {"API_BASE_URL": OPENAI, "MODEL": MODEL})
            self.send.return_value = completed(model=MODEL)
            result = review.analyze(get, PR, config)
            self.assertIn("CLEAR", result)
            self.assertNotIn("undiscounted", result)
            payload = self.send.call_args.args[2]
            self.assertEqual(payload.get("background"), True if background == "true" else None)
            self.assertNotIn("background_options", payload)
            self.assertNotIn("service_tier", payload)
            self.assertFalse(payload["store"])

    def test_bad_window_route_or_tier_fails_before_any_submission(self):
        for value in (None, "", True, 2, [], "2H", "4h", "8h "):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ReviewFailure, "CONFIGURATION_ERROR"),
            ):
                Provider.read(CONFIG, windowed=replace(self.policy, primary=value))
        for index, override in enumerate(
            (
                {"MODEL": "unsupported"},
                {"API_BASE_URL": OPENAI + ".example"},
                {"API_BASE_URL": "https://proxy.example/v1"},
                {"BACKGROUND": "false"},
                {"API_FORMAT": "chat_completions"},
                {"SERVICE_TIER": "auto"},
                {"SERVICE_TIER": "priority"},
                {"STREAM": "true"},
                {"COMPLETION_WINDOW": "8h"},
                {"FALLBACK_MODEL": "unsupported"},
                {"FALLBACK_SERVICE_TIER": "flex"},
            )
        ):
            with (
                self.subTest(override=override),
                self.assertRaisesRegex(ReviewFailure, "CONFIGURATION_ERROR"),
            ):
                self.run_pass(self.policy, config=dict(ALTERNATE, **override), path=str(index))
        with self.assertRaisesRegex(ReviewFailure, "CONFIGURATION_ERROR"):
            review.analyze(get, PR, CONFIG, windowed=self.policy)
        self.send.assert_not_called()

    def test_three_pass_cache_output_and_inactive_fallback(self):
        config = dict(CONFIG, REVIEW_TURNS="3", MAX_OUTPUT_TOKENS="512")
        self.send.side_effect = [completed(f"p{i}", model=MODEL) for i in range(3)]
        body = self.run_pass(replace(self.policy, fallback="invalid"), config=config)
        self.assertIn("undiscounted Standard", body)
        self.assertEqual(self.send.call_count, 3)
        for call in self.send.call_args_list:
            payload = call.args[2]
            self.assertEqual(payload["prompt_cache_options"], {"mode": "explicit"})
            self.assertEqual(payload["max_output_tokens"], 512)
            self.assertEqual(payload["background_options"], {"completion_window": "2h"})
            self.assertEqual(payload["service_tier"], "default")

    def test_fallback_selects_and_recovers_its_own_route(self):
        for primary, alternate in (("8h", "2h"), ("2h", "8h"), ("2h", "soonest")):
            with self.subTest(primary=primary, alternate=alternate):
                policy = replace(self.policy, primary=primary)
                if alternate != "2h":
                    policy = replace(policy, fallback=alternate)

                def run(choice, resume=True, path=alternate):
                    return self.run_pass(choice, config=ALTERNATE, resume=resume, path=path)

                reply = completed("alt_" + alternate, model=ALTERNATE["FALLBACK_MODEL"])
                self.send.reset_mock()
                self.send.side_effect = [http(), reply]
                self.assertIn("CLEAR", run(policy, False))
                first, second = self.send.call_args_list
                self.assertEqual(
                    first.args[2]["background_options"], {"completion_window": primary}
                )
                self.assertEqual(
                    second.args[2]["background_options"], {"completion_window": alternate}
                )
                self.assertEqual(
                    second.args[2].get("service_tier"),
                    None if alternate == "soonest" else "default",
                )
                self.send.reset_mock()
                for changed in (
                    replace(policy, primary="soonest"),
                    replace(policy, fallback="8h" if alternate == "2h" else "2h"),
                ):
                    with self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"):
                        run(changed)
                self.send.assert_not_called()
                self.send.side_effect = [reply]
                self.assertIn("CLEAR", run(policy))
                self.assertEqual(
                    self.send.call_args.args, (OPENAI + "/responses/" + reply["id"], "other-key")
                )

    def queue(self, job, policy, **kwargs):
        self.send.return_value = {"status": "queued", "model": MODEL, "id": job}
        # Simulate a clean stop between the durable ID save and the first GET.
        with (
            patch.object(Provider, "poll", side_effect=InterruptedError),
            self.assertRaises(ReviewFailure),
        ):
            self.run_pass(policy, **kwargs)

    def test_generation_and_route_cannot_borrow_a_saved_job(self):
        self.queue("job", self.policy)
        self.send.reset_mock()
        other = dict(CONFIG, PR_NUMBER="8")
        for policy, config, pr in (
            (self.policy, other, pull(8)),
            (self.policy, CONFIG, pull(head="b" * 40)),
            (self.policy, CONFIG, dict(pull(), base=dict(pull()["base"], sha="b" * 40))),
            (self.policy, dict(CONFIG, REVIEW_PROJECT_ID="rotated-project"), pull()),
            (replace(self.policy, generation=2), CONFIG, pull()),
            (replace(self.policy, repository_id=50), CONFIG, pull(repo_id=50)),
            (replace(self.policy, primary="8h"), CONFIG, pull()),
            (self.policy, CONFIG, pull(repo_id=50)),
            (None, CONFIG, pull()),
        ):
            with (
                self.subTest(policy=policy),
                self.assertRaisesRegex(ReviewFailure, "REVIEW_MISMATCH"),
            ):
                self.run_pass(policy, config=config, pr=pr, resume=True)
        self.send.assert_not_called()

    def test_recreated_repository_fails_live_check_before_create_or_recovery(self):
        other = pull(repo_id=43)
        self.assertIsNone(self.run_pass(self.policy, path="new", live=other))
        self.send.assert_not_called()
        self.queue("job", self.policy)
        self.send.reset_mock()
        self.assertIsNone(self.run_pass(self.policy, resume=True, live=other))
        self.send.assert_not_called()

    def test_conflicting_or_missing_ownership_blocks_create_result_and_replay(self):
        self.queue("job", self.policy)
        self.send.return_value = completed("job", model=MODEL)
        other = dict(CONFIG, PR_NUMBER="8", REVIEW_PROJECT_ID="another-project")
        with self.assertRaisesRegex(ReviewFailure, "RESPONSE_MISMATCH"):
            self.run_pass(self.policy, config=other, pr=pull(8), path="other")
        self.send.reset_mock()
        with self.assertRaisesRegex(ReviewFailure, "UNKNOWN_SPEND"):
            self.run_pass(self.policy, config=other, pr=pull(8), path="other", resume=True)
        for answer in (False, 1, None):
            with (
                self.subTest(answer=answer),
                self.assertRaisesRegex(ReviewFailure, "RESPONSE_MISMATCH"),
            ):
                self.run_pass(
                    replace(self.policy, claim_response=Mock(return_value=answer)), resume=True
                )
        self.send.assert_not_called()

    def test_swapped_provider_reply_cannot_be_rendered(self):
        self.queue("job", self.policy)
        self.send.return_value = completed("other", model=MODEL)
        with self.assertRaisesRegex(ReviewFailure, "RESPONSE_MISMATCH"):
            self.run_pass(self.policy, resume=True)
        self.send.reset_mock()
        with self.assertRaisesRegex(ReviewFailure, "RESPONSE_MISMATCH"):
            self.run_pass(self.policy, resume=True)
        self.send.assert_not_called()

    def test_two_outstanding_jobs_restart_finish_in_reverse_and_publish_to_original_pr(self):
        # Two different PRs can even have the same head/base pair. No thread
        # pool around analyze (process-wide timer). Both jobs remain pending.
        policies = {7: self.policy, 8: replace(self.policy, primary="8h")}
        configs = {n: dict(CONFIG, PR_NUMBER=str(n)) for n in policies}
        live = {n: pull(n) for n in policies}
        for n in (7, 8):
            self.queue(f"job_{n}", policies[n], config=configs[n], pr=live[n], path=str(n))
        self.assertEqual(
            [
                call.args[2]["background_options"]["completion_window"]
                for call in self.send.call_args_list
            ],
            ["2h", "8h"],
        )
        self.send.reset_mock()
        comments = {}
        writes = []
        updates = []

        def github(path, *, body=None, method=None):
            if path == "/git/ref/heads/main":
                return branch()
            for n in policies:
                if path == f"/pulls/{n}":
                    return live[n]
                if path.startswith(f"/issues/{n}/comments?"):
                    return [comments[n]] if n in comments else []
                if path == f"/issues/comments/{100 + n}" and method == "PATCH":
                    self.assertEqual(body["body"], comments[n]["body"])
                    updates.append(n)
                    return comments[n]
                if path == f"/issues/{n}/comments" and method == "POST":
                    self.assertNotIn(n, comments)
                    writes.append(n)
                    comments[n] = {
                        "id": 100 + n,
                        "body": body["body"],
                        "user": {"login": "github-actions[bot]"},
                    }
                    return comments[n]
            raise AssertionError((path, method))

        def finish(n):
            answer = {"findings": [finding(f"result for PR {n}")], "gaps": []}
            self.send.return_value = completed(f"job_{n}", answer, MODEL)
            text = self.run_pass(
                policies[n], config=configs[n], pr=pull(n), path=str(n), resume=True
            )
            self.assertEqual(self.send.call_args.args, (OPENAI + f"/responses/job_{n}", "fake"))
            return dict(
                configs[n],
                HEAD_SHA=HEAD,
                BASE_SHA=BASE,
                BASE_REF_HASH=review.base_ref_hash(pull(n)),
                GITHUB_WORKFLOW_REF=REPO + "/.github/workflows/ci.yml@refs/heads/main",
                GITHUB_RUN_NUMBER="2",
                COMMENT=base64.b64encode(text.encode()).decode(),
            )

        for n in (8, 7):
            publication = finish(n)
            review.publish(github, publication)
            self.assertIn(f"result for PR {n}", comments[n]["body"])
            self.assertNotIn(f"result for PR {15 - n}", comments[n]["body"])
        self.assertEqual(self.send.call_count, 2)
        # The current publisher can refresh an existing comment on a same-run
        # replay. It must never create another or update the other PR.
        review.publish(github, publication)
        self.assertEqual(len(comments), 2)
        prior_updates = updates.copy()
        # A late duplicate from the older run cannot overwrite a newer result.
        review.publish(github, dict(publication, GITHUB_RUN_NUMBER="1"))
        for changed in (
            dict(pull(), state="closed"),
            dict(pull(), draft=True),
            pull(head="b" * 40),
        ):
            live[7] = changed
            review.publish(github, publication)
        self.assertEqual(updates, prior_updates)
        self.assertEqual(writes, [8, 7])

    def clock(self):
        self.now = 100_000.0

        def advance(seconds):
            self.now += seconds

        self.sleep.side_effect = advance
        self.enterContext(patch("time.time", side_effect=lambda: self.now))
        self.enterContext(patch("time.monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(review, "summary"))
        return self.enterContext(patch("signal.setitimer"))

    def expires(self, path="first"):
        with pass_journal(self.root / path, resume=True) as journal:
            return journal.db.execute("SELECT expires FROM review").fetchone()[0]

    def test_short_session_late_recovery_and_fixed_expiry(self):
        timer = self.clock()
        for window, seconds in (("2h", 7200), ("8h", 28800)):
            with self.subTest(window=window):
                policy = self.policy if window == "2h" else replace(self.policy, primary=window)
                start = self.now
                self.send.reset_mock()
                self.send.return_value = {"status": "queued", "id": window, "model": MODEL}
                with self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"):
                    self.run_pass(policy, path=window)
                self.assertLessEqual(self.now - start, 600)
                self.assertEqual(timer.call_args_list[-2].args[1], 600)
                expiry = self.expires(window)
                self.assertEqual(expiry, start + seconds + 600)
                self.now = start + seconds + 15
                self.send.return_value = completed(window, model=MODEL)
                body = self.run_pass(policy, path=window, resume=True)
                self.assertIn("CLEAR", body)
                self.assertEqual(timer.call_args_list[-2].args[1], 585)
                self.assertEqual(self.expires(window), expiry)
                self.assertEqual(
                    self.send.call_args.args, (OPENAI + "/responses/" + window, "fake")
                )
                self.assertEqual(sum(len(c.args) == 3 for c in self.send.call_args_list), 1)
                self.send.reset_mock()
                self.now = expiry
                with self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"):
                    self.run_pass(policy, path=window, resume=True)
                self.send.assert_not_called()

    def test_ordinary_background_and_soonest_keep_original_expiry(self):
        self.clock()
        for name, policy in (
            ("legacy", None),
            ("soonest", replace(self.policy, primary="soonest")),
        ):
            start = self.now
            self.queue(name, policy, path=name, config=dict(CONFIG, MODEL_TIMEOUT_SECONDS="30"))
            self.assertEqual(self.expires(name), start + 30)
            self.now += 31
            self.send.reset_mock()
            with self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"):
                self.run_pass(
                    policy, config=dict(CONFIG, MODEL_TIMEOUT_SECONDS="30"), path=name, resume=True
                )
            self.send.assert_not_called()

    def test_three_full_windows_with_regular_restarts_do_not_exhaust_recovery(self):
        self.clock()
        start = self.now
        jobs = {}

        def provider(url, key, *args, **kwargs):
            if args:
                job = f"job_{len(jobs) + 1}"
                jobs[job] = self.now
            else:
                job = url.rsplit("/", 1)[1]
                if self.now - jobs[job] >= 7200:
                    return completed(job, model=MODEL)
            return {"status": "queued", "model": MODEL, "id": job}

        self.send.side_effect = provider
        for invocation in range(50):
            try:
                body = self.run_pass(
                    self.policy, config=dict(CONFIG, REVIEW_TURNS="3"), resume=invocation > 0
                )
            except ReviewFailure as exc:
                self.assertEqual(exc.category, "REQUEST_TIMEOUT")
                self.now += 150
            else:
                self.assertIn("CLEAR", body)
                break
        else:
            self.fail("review never completed")
        self.assertEqual(list(jobs), ["job_1", "job_2", "job_3"])
        self.assertGreaterEqual(self.now - start, 3 * 7200)
        self.assertEqual(self.expires(), start + 3 * 7800)
        with pass_journal(self.root / "first", resume=True) as journal:
            rows = journal.db.execute(
                "SELECT reads, recovery_reads FROM passes ORDER BY turn"
            ).fetchall()
        self.assertTrue(all(0 < reads <= 60 for reads, _ in rows))
        self.assertGreater(rows[0][1], 3)
        self.assertEqual(rows[2][1], 0)

    def test_longer_alternate_and_early_wakeup_use_only_accepted_route(self):
        self.clock()
        start = self.now
        policy = replace(self.policy, fallback="8h")
        config = dict(ALTERNATE, MODEL_TIMEOUT_SECONDS="20")
        model = config["FALLBACK_MODEL"]
        pending = {"status": "queued", "id": "alternate", "model": model}
        self.send.side_effect = [http(), pending, pending]
        with self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"):
            self.run_pass(policy, config=config)
        self.assertEqual(self.expires(), start + 28800 + 600)
        self.send.reset_mock()
        with self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"):
            self.run_pass(policy, config=config, resume=True)
        self.send.assert_not_called()
        self.now = start + 28801
        self.send.side_effect = [completed("alternate", model=model)]
        self.assertIn("CLEAR", self.run_pass(policy, config=config, resume=True))
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args, (OPENAI + "/responses/alternate", "other-key"))

    def test_late_restart_can_read_but_cannot_buy_another_window(self):
        self.clock()
        config = dict(CONFIG, REVIEW_TURNS="3")
        self.queue("first", self.policy, config=config)
        self.now = self.expires() - 100
        self.send.reset_mock()
        self.send.return_value = completed("first", model=MODEL)
        with self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"):
            self.run_pass(self.policy, config=config, resume=True)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args, (OPENAI + "/responses/first", "fake"))
        with pass_journal(self.root / "first", resume=True) as journal:
            self.assertEqual(journal.db.execute("SELECT turn FROM passes").fetchall(), [(1,)])

    def test_extended_lifetime_never_retries_unknown_create(self):
        self.clock()
        self.send.side_effect = TimeoutError
        with self.assertRaisesRegex(ReviewFailure, "REQUEST_TIMEOUT"):
            self.run_pass(self.policy)
        self.now += 3600
        with self.assertRaisesRegex(ReviewFailure, "UNKNOWN_SPEND"):
            self.run_pass(self.policy, resume=True)
        self.assertEqual(self.send.call_count, 1)
