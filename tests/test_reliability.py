"""Offline checks for review evidence, replay handling and caller wiring."""

import base64
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml
from test_review import BASE, CONFIG, EMPTY, HEAD, PR, REPO, branch, comparison, completion, file, get

from automation import review, tickets, workflows

ROOT = Path(__file__).resolve().parents[1]
CALLER = ".github/workflows/ci.yml"
LOCAL = ".github/workflows/job.yaml"
REMOTE = f"org/tools/{LOCAL}@{BASE}"


def source(text):
    return dict(type="file", encoding="base64", content=base64.b64encode(text.encode()).decode())


def run(result, **kw):
    return dict(head_sha=HEAD, name="test", conclusion=result, **kw)


class Checks(unittest.TestCase):
    def test_normalized_evidence_matches_comment(self):
        runs = [
            run(k)
            for k in (
                "success",
                "failure",
                "cancelled",
                "neutral",
                "timed_out",
                "action_required",
                "stale",
                "startup_failure",
                "unknown",
            )
        ]
        runs += [
            run(None, status="in_progress"),
            run(None, status="queued"),
            run("skipped"),
            dict(run("failure"), head_sha=BASE),
        ]

        def fetch(path):
            return {"check_runs": runs} if "/check-runs" in path else get(path)

        with patch("automation.review.request", return_value=completion()) as send:
            body = review.analyze(fetch, PR, CONFIG)
        checks = json.loads(send.call_args.args[2]["messages"][1]["content"])["checks"]
        self.assertIn(review.ci_report(checks), body)
        self.assertIn("12 sampled", body)
        self.assertIn("Pending: 2", body)
        for label in review.CHECK_LABELS.values():
            if label != "Pending":
                self.assertIn(f"- {label}: 1", body)
        self.assertIn("CLEAR", body)

    def test_empty_unavailable_and_truncated(self):
        for page, expected in [
            ({"check_runs": []}, "No checks found"),
            ({"check_runs": None}, "unavailable"),
            ({"check_runs": [run("success")] * 34}, "30 sampled head checks · Sample truncated"),
            ({"check_runs": [run("neutral")], "total_count": 102}, "Sample truncated"),
        ]:
            checks = review.checks_for(lambda _: page, HEAD)
            self.assertIn(expected, review.ci_report(checks))
        self.assertIsNone(review.checks_for(Mock(side_effect=OSError()), HEAD))


class WorkflowContext(unittest.TestCase):
    def read(self, refs, allowed="", limit=8, chars=24000, content="jobs: {}", public=None):
        jobs = {f"job{i}": {"uses": ref} for i, ref in enumerate(refs)}
        jobs["steps"] = {"steps": [{"uses": REMOTE}]}
        self.local = Mock(
            side_effect=lambda path: source(
                json.dumps({"jobs": jobs}) if CALLER in path else content
            )
        )
        self.public = public or Mock(return_value=source(content))
        self.notes = set()
        items, spent = workflows.workflows(
            self.local, self.public, PR, [file(CALLER)], allowed, limit, chars, self.notes
        )
        self.assertLessEqual(tickets.size(items), chars)
        self.assertEqual(spent, self.local.call_count + self.public.call_count)
        self.assertLessEqual(spent, limit)
        return items

    def test_head_and_no_recursion(self):
        text = f"jobs:\n  next:\n    uses: {REMOTE}"
        items = self.read(["./" + LOCAL, "./" + LOCAL], "org/tools", content=text)
        self.assertEqual(len(items), 1)
        self.assertEqual(self.local.call_args.args[0], f"/contents/{LOCAL}?ref={HEAD}")
        self.public.assert_not_called()

    def test_anonymous_external_read(self):
        items = self.read([REMOTE], " other/project,ORG/tools ", content="token: private-value")
        req, timeout, limit = self.public.call_args.args
        self.assertEqual(
            req.full_url, f"https://api.github.com/repos/org/tools/contents/{LOCAL}?ref={BASE}"
        )
        self.assertFalse(req.has_header("Authorization"))
        self.assertEqual((timeout, limit), (6, 1_500_000))
        self.assertNotIn("private-value", str(items))
        self.assertEqual(self.local.call_count, 1)

    def test_release_workflow_budget(self):
        from automation.supplement import LIMITS

        _, _, chars, reads = LIMITS["release"]
        content = "jobs: {}\n" + "# details\n" * 900
        refs = [f"./.github/workflows/job{i}.yml" for i in range(15)]
        items = self.read(refs, limit=reads, chars=chars, content=content)
        self.assertGreater(len(items), 11)
        self.assertEqual(items[0]["text"], content.rstrip())
        self.assertIn("Reusable workflow truncated", self.notes)
        self.assertFalse(self.read([REMOTE], "org/tools", content="token: *unknown"))

    def test_excluded_sources(self):
        self.assertFalse(self.read([REMOTE]))
        self.public.assert_not_called()
        refs = [
            REMOTE.replace(BASE, "main"),
            REMOTE[:-1],
            REMOTE.replace("org/tools", "org/other"),
            REMOTE.replace("job.yaml", "../job.yaml"),
            REMOTE + "?x",
            f"{REPO}/{LOCAL}@{BASE}",
        ]
        self.assertFalse(self.read(refs, "org/tools"))
        self.public.assert_not_called()
        self.assertEqual(self.local.call_count, 1)
        self.assertIn("Workflow reference excluded or unpinned", self.notes)

    def test_unavailable_redaction_and_budgets(self):
        self.assertFalse(self.read([REMOTE], "org/tools", public=Mock(side_effect=OSError())))
        self.assertIn("Reusable workflow unavailable", self.notes)
        self.assertFalse(self.read(["./" + LOCAL], content="-----BEGIN " + "PRIVATE KEY-----"))
        self.assertFalse(self.read(["./" + LOCAL], limit=1))
        self.assertIn("Workflow read limit reached", self.notes)
        self.assertTrue(
            self.read(["./" + LOCAL], chars=300, content="jobs:\n" + "  example: true\n" * 200)
        )
        self.assertIn("Reusable workflow truncated", self.notes)

    def test_expanded_opt_out_and_summary(self):
        def fetch(path):
            if path.startswith("/compare/"):
                return comparison([file(CALLER)])
            if CALLER in path:
                return source(f"jobs:\n  reusable:\n    uses: {REMOTE}")
            if "/git/trees" in path:
                return {"tree": [], "truncated": False}
            return get(path)

        cfg = dict(CONFIG, WORKFLOW_REPOSITORY_ALLOWLIST="org/tools")
        with (
            patch("automation.review.read_json", return_value=source("jobs: {}")) as public,
            patch("automation.review.request", return_value=completion()) as send,
        ):
            review.analyze(fetch, PR, dict(cfg, EXPANDED_CONTEXT="false"))
            public.assert_not_called()
            body = review.analyze(fetch, PR, cfg)
            public.assert_called_once()
            self.assertIn("Reusable workflows: 1", body)
            self.assertIn(REMOTE, send.call_args.args[2]["messages"][1]["content"])


class Publishing(unittest.TestCase):
    def setUp(self):
        _, body = review.render("quick", HEAD, EMPTY, {}, [], None)
        self.cfg = dict(
            CONFIG,
            COMMENT=base64.b64encode(body.encode()).decode(),
            HEAD_SHA=HEAD,
            BASE_SHA=BASE,
            BASE_REF_HASH=review.base_ref_hash(PR),
            GITHUB_WORKFLOW_REF=f"{REPO}/{CALLER}@refs/pull/7/merge",
            GITHUB_RUN_NUMBER="22",
        )

    def published_comment(self, pr=PR):
        api = Mock(side_effect=[[], pr, branch(pr["base"]["sha"]), pr, branch(pr["base"]["sha"]), pr, {}])
        config = dict(self.cfg, HEAD_SHA=pr["head"]["sha"], BASE_SHA=pr["base"]["sha"])
        review.publish(api, config)
        body = api.call_args.kwargs["body"]["body"]
        return dict(id=77, user=dict(login="github-actions[bot]"), body=body)

    def attempt(self, number, response, existing=None, **overrides):
        with patch("automation.review.request", side_effect=[response]) as send:
            body = review.analyze(get, PR, CONFIG)
        send.assert_called_once()
        config = dict(
            self.cfg,
            COMMENT=base64.b64encode(body.encode()).decode(),
            GITHUB_RUN_NUMBER=str(number),
            **overrides,
        )
        api = Mock(side_effect=[[existing] if existing else [], PR, branch(), PR, branch(), PR, {}])
        review.publish(api, config)
        if api.call_count == 3:
            return None
        return dict(
            id=77, user={"login": "github-actions[bot]"}, body=api.call_args.kwargs["body"]["body"]
        )

    def test_delayed_completion_beats_newer_failure(self):
        failed = self.attempt(22, TimeoutError())
        self.assertIn("REQUEST_TIMEOUT", failed["body"])
        self.assertNotIn("<!-- hobby-run:", failed["body"])
        completed = self.attempt(21, completion(), failed)
        self.assertIn("CLEAR", completed["body"])
        self.assertIn(f":21:{HEAD}:{BASE} -->", completed["body"])
        self.assertNotIn("hobby-failure:", completed["body"])
        self.assertIsNone(self.attempt(20, completion(), completed))

    def test_failures_never_displace_completed_assessments(self):
        for gaps in ([], ["unverified change"]):
            completed = self.attempt(21, completion(dict(EMPTY, gaps=gaps)))
            self.assertIn("INCOMPLETE" if gaps else "CLEAR", completed["body"])
            with patch("automation.review.summary") as report:
                self.assertIsNone(self.attempt(22, TimeoutError(), completed))
                self.assertIn("REQUEST_TIMEOUT", str(report.call_args_list))
                self.assertIn("Kept the completed review", str(report.call_args_list))
            self.assertIsNone(self.attempt(21, {}, completed))
            self.assertIsNone(
                self.attempt(
                    5,
                    TimeoutError(),
                    completed,
                    GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/b.yml@refs/heads/main",
                )
            )
            self.assertIsNone(self.attempt(20, completion(), completed))

    def test_failures_ordered_separately_and_scoped_to_commit_pair(self):
        failed = self.attempt(22, TimeoutError())
        self.assertIsNone(self.attempt(21, {}, failed))
        newer = self.attempt(23, {}, failed)
        self.assertIn("MISSING_RESPONSE", newer["body"])
        self.assertNotIn("REQUEST_TIMEOUT", newer["body"])
        self.assertIn("CLEAR", self.attempt(23, completion(), newer)["body"])
        for ref in ("head", "base"):
            previous = dict(PR, **{ref: dict(PR[ref], sha="d" * 40)})
            refreshed = self.attempt(20, TimeoutError(), self.published_comment(previous))
            self.assertIn("REQUEST_TIMEOUT", refreshed["body"])
            self.assertNotIn("<!-- hobby-run:", refreshed["body"])

    def test_replay_cannot_replace_newer_result_for_same_commits(self):
        bot = self.published_comment()
        api = Mock(side_effect=[[bot], PR, branch()])
        review.publish(api, dict(self.cfg, GITHUB_RUN_NUMBER="21"))
        self.assertEqual(api.call_count, 3)
        api = Mock(side_effect=[[bot], PR, branch(), PR, branch(), PR, {}])
        review.publish(api, dict(self.cfg, GITHUB_RUN_NUMBER="23"))
        self.assertEqual(api.call_args.args[0], "/issues/comments/77")
        self.assertEqual(api.call_args.kwargs["method"], "PATCH")

    def test_review_preserves_run_order_across_callers(self):
        first = self.published_comment()
        first_marker = first["body"].splitlines()[-1]
        second_config = dict(
            self.cfg,
            GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/other.yml@refs/heads/main",
            GITHUB_RUN_NUMBER="5",
        )
        api = Mock(side_effect=[[first], PR, branch(), PR, branch(), PR, {}])
        review.publish(api, second_config)
        self.assertEqual(api.call_args.args, ("/issues/comments/77",))
        self.assertEqual(api.call_args.kwargs["method"], "PATCH")
        shared_body = api.call_args.kwargs["body"]["body"]
        self.assertIn(first_marker, shared_body)
        shared = dict(first, body=shared_body)
        second_marker = next(
            line for line in shared_body.splitlines() if f":5:{HEAD}:{BASE} -->" in line
        )

        api = Mock(side_effect=[[shared], PR, branch()])
        review.publish(api, dict(self.cfg, GITHUB_RUN_NUMBER="21"))
        self.assertEqual(api.call_count, 3)

        api = Mock(side_effect=[[shared], PR, branch(), PR, branch(), PR, {}])
        review.publish(api, dict(self.cfg, GITHUB_RUN_NUMBER="23"))
        self.assertEqual(api.call_args.args, ("/issues/comments/77",))
        self.assertEqual(api.call_args.kwargs["method"], "PATCH")
        updated = api.call_args.kwargs["body"]["body"]
        self.assertIn(second_marker, updated)
        self.assertIn(f":23:{HEAD}:{BASE} -->", updated)
        self.assertNotIn(first_marker, updated)
        self.assertEqual(updated.count("<!-- hobby-run:"), 2)

    def test_replay_replaces_newer_result_for_an_old_head_or_base(self):
        for changed_ref in ("head", "base"):
            with self.subTest(changed_ref=changed_ref):
                old_pr = dict(PR, **{changed_ref: dict(PR[changed_ref], sha="d" * 40)})
                bot = self.published_comment(old_pr)
                api = Mock(side_effect=[[bot], PR, branch(), PR, branch(), PR, {}])
                review.publish(api, dict(self.cfg, GITHUB_RUN_NUMBER="21"))
                self.assertEqual(api.call_args.args, ("/issues/comments/77",))
                self.assertEqual(api.call_args.kwargs["method"], "PATCH")
                body = api.call_args.kwargs["body"]["body"]
                self.assertIn(f":21:{HEAD}:{BASE} -->", body)
                self.assertEqual(body.count("<!-- hobby-run:"), 1)

    def test_legacy_review_survives_failure_unless_heading_proves_it_is_stale(self):
        legacy = self.published_comment()
        body = legacy["body"].split("\n\n<!-- hobby-run:")[0]
        stale = body.replace(HEAD[:12], "d" * 12)
        for previous in (
            body,
            body.replace("\n", "\r\n"),
            body.replace(HEAD[:12], "unknown"),
            review.MARKER + "\nOlder format\n" + stale,
        ):
            with self.subTest(previous=previous), patch("automation.review.summary") as report:
                existing = dict(legacy, body=previous)
                self.assertIsNone(self.attempt(30, TimeoutError(), existing))
                self.assertIn("REQUEST_TIMEOUT", str(report.call_args_list))
                self.assertIn("Kept the legacy review", str(report.call_args_list))
                result = self.attempt(31, completion(), existing)
                self.assertIn(f":31:{HEAD}:{BASE} -->", result["body"])
        result = self.attempt(32, TimeoutError(), dict(legacy, body=stale))
        self.assertIn("REQUEST_TIMEOUT", result["body"])
        self.assertIn("hobby-failure:", result["body"])

    def test_replay_replaces_legacy_marker_without_commit_pair(self):
        bot = self.published_comment()
        bot["body"] = bot["body"].replace(f":22:{HEAD}:{BASE} -->", ":22 -->")
        api = Mock(side_effect=[[bot], PR, branch(), PR, branch(), PR, {}])
        review.publish(api, dict(self.cfg, GITHUB_RUN_NUMBER="21"))
        self.assertEqual(api.call_args.args, ("/issues/comments/77",))
        self.assertEqual(api.call_args.kwargs["method"], "PATCH")
        self.assertIn(f":21:{HEAD}:{BASE} -->", api.call_args.kwargs["body"]["body"])

    def test_refresh_both_shas_and_eligibility(self):
        for changed in (
            dict(PR, draft=True),
            dict(PR, state="closed"),
            dict(PR, head=dict(PR["head"], sha=BASE)),
            dict(PR, base=dict(PR["base"], sha=HEAD)),
        ):
            api = Mock(side_effect=[[], changed, branch(HEAD)])
            review.publish(api, self.cfg)
            self.assertEqual(api.call_count, 3 if changed["base"]["sha"] == HEAD else 2)

    def test_draft_publication_requires_confirmed_draft(self):
        pr = dict(PR, draft=True, base=dict(PR["base"], ref="main"))
        cfg = dict(self.cfg, DRAFT_ADVISORY_ENABLED="true", BASE_REF_HASH=review.base_ref_hash(pr))
        for draft in ("false", "true", 1, False):
            with self.subTest(draft=draft):
                api = Mock(side_effect=[[], dict(pr, draft=draft)])
                review.publish(api, cfg)
                self.assertEqual(api.call_count, 2)

        api = Mock(side_effect=[[], pr, branch(pr["base"]["sha"]), pr, branch(pr["base"]["sha"]), pr, {}])
        review.publish(api, cfg)
        self.assertEqual(api.call_args.kwargs["method"], "POST")

    def test_templates_and_workflow_contract(self):
        def load(path):
            return yaml.load(path.read_text(), Loader=yaml.BaseLoader)

        reusable = load(ROOT / ".github/workflows/review.yml")
        contract = reusable["on"]["workflow_call"]
        self.assertEqual(contract["inputs"]["expanded_context"]["default"], "true")
        self.assertEqual(contract["inputs"]["allow_private_prose"]["default"], "true")
        self.assertIn("ALLOW_PRIVATE_PROSE", str(reusable["jobs"]["analyze"]))
        analyze = reusable["jobs"]["analyze"]
        publish = reusable["jobs"]["publish"]
        for job in (analyze, publish):
            self.assertEqual(job["permissions"]["contents"], "read")
        self.assertEqual(analyze["outputs"]["base_ref_hash"], "${{ steps.review.outputs.base_ref_hash }}")
        self.assertEqual(
            publish["steps"][-1]["env"]["BASE_REF_HASH"],
            "${{ needs.analyze.outputs.base_ref_hash }}",
        )
        groups = publish["concurrency"]
        self.assertEqual(groups["queue"], "max")
        for path in (ROOT / "examples").glob("*.yml"):
            caller = load(path)
            job = caller["jobs"]["review"]
            self.assertEqual(job["with"]["expanded_context"], "true")
            self.assertTrue(job["uses"].endswith("@v2.3.0"))
            for key, field in (("inputs", "with"), ("secrets", "secrets")):
                self.assertLessEqual(job[field].keys(), contract[key].keys())
                for name, spec in contract[key].items():
                    if spec.get("required") == "true":
                        self.assertIn(name, job[field])
            if "restricted" in path.name:
                for login in (
                    "github.actor",
                    "github.triggering_actor",
                    "github.event.pull_request.user.login",
                ):
                    self.assertIn(login, job["if"])
                self.assertNotIn("concurrency", caller)
                continue
            for workflow in (caller, reusable):
                concurrency = workflow["concurrency"]
                for key in (
                    "github.run_attempt == '1'",
                    "github.run_id",
                    "github.event.pull_request.number",
                ):
                    self.assertIn(key, concurrency["group"])
                self.assertIn("github.run_attempt == '1'", concurrency["cancel-in-progress"])
            self.assertNotEqual(caller["concurrency"]["group"], reusable["concurrency"]["group"])
