"""Offline fixtures. All issue, repository, and provider responses are synthetic."""

import base64
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from test_review import CONFIG, HEAD, PR, REPO, completion, file, get

from automation import discovery, review, supplement, tickets

CONFIG_ALL = dict(
    CONFIG,
    REVIEW_GITHUB_ISSUES_ENABLED="true",
    LINEAR_ENABLED="true",
    LINEAR_TEAM_KEYS="ABC, xyz",
    LINEAR_API_KEY="private-fixture",
    GH_TOKEN="github-fixture",
    REVIEW_MODE="risk",
)
LINKS = dict(PR, title="Fixes #42", body="ABC-13, XYZ-2, #44")
PRIVATE = "Do not lose the midnight notification"
SECRET = "Sensitive launch date"


def native():
    nodes = [
        dict(repository=dict(nameWithOwner=repo), number=n)
        for repo, n in [(REPO, 42), (REPO, 43), ("someone/else", 2)]
    ]
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "closingIssuesReferences": {"nodes": nodes, "pageInfo": {"hasNextPage": False}}
                }
            }
        }
    }


def linear(identifier):
    return {
        "data": {
            "issue": {
                "identifier": identifier,
                "title": SECRET,
                "description": "## Requirements\n- " + PRIVATE,
            }
        }
    }


def issue_get(path):
    if path.startswith("/issues/"):
        return {
            "number": int(path.split("/")[-1]),
            "title": "Receipt",
            "body": "## Acceptance criteria\n1. Keep the header\n- [ ] Preserve dates",
        }
    return get(path)


def graphql(url, token, body, **kw):
    if url == tickets.GITHUB_GRAPHQL:
        return native()
    if url == tickets.LINEAR_GRAPHQL:
        return linear(body["variables"]["id"])
    raise AssertionError(url)


class TicketTests(unittest.TestCase):
    def test_explicit_links(self):
        pr = dict(
            PR,
            title="#7 Fixes #12. Other/proj#11, example/project#3, ABC-1.",
            body="https://github.com/Example/project/issues/22#note\n"
            "https://github.com/other/repo/issues/33 "
            "https://linear.app/work/issue/XYZ-2/hello?x=abc-12 "
            "https://example.org/ABC-87 ignore DEF-4 #12",
            head=dict(PR["head"], ref="codex/abc-32-retry"),
        )
        github, linear_refs = tickets.references(pr, REPO, {"ABC", "XYZ"})
        self.assertCountEqual(github, [12, 3, 22])
        self.assertCountEqual(linear_refs, ["ABC-32", "XYZ-2", "ABC-1"])

    def test_mixed_sources_once(self):
        send = Mock(side_effect=graphql)
        fetch = Mock(side_effect=issue_get)
        notes = set()
        result = tickets.retrieve(fetch, send, CONFIG_ALL, LINKS, 5, 15000, notes)
        self.assertEqual([t["id"] for t in result], ["G42", "L1", "G44", "L2", "G43"])
        self.assertEqual(send.call_count, 3)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(send.call_args_list[0].args[1], "github-fixture")
        for call in send.call_args_list[1:]:
            self.assertEqual(call.args[:2], (tickets.LINEAR_GRAPHQL, "private-fixture"))
            self.assertNotIn("mutation", call.args[2]["query"])
        self.assertNotIn("ABC-13", json.dumps(result))
        self.assertEqual(notes, set())

    def test_no_credential_or_team(self):
        for change in (
            {"LINEAR_TEAM_KEYS": ""},
            {"LINEAR_API_KEY": ""},
            {"LINEAR_TEAM_KEYS": "OTHER"},
        ):
            send = Mock()
            config = dict(CONFIG_ALL, REVIEW_GITHUB_ISSUES_ENABLED="false", **change)
            self.assertEqual(tickets.retrieve(get, send, config, LINKS, 2, 5000, set()), [])
            send.assert_not_called()

    def test_bad_lookups_do_not_prevent_review(self):
        for error in [
            TimeoutError("private error"),
            ValueError(),
            {},
            {"errors": [{}]},
            linear("OTHER-2"),
        ]:
            with self.subTest(error=type(error)):
                send = Mock(side_effect=[error, error])
                notes = set()
                result = tickets.retrieve(issue_get, send, CONFIG_ALL, LINKS, 2, 5000, notes)
                self.assertEqual([t["id"] for t in result], ["G42"])
                self.assertIn("Linear ticket unavailable", notes)
                self.assertIn("Native GitHub issue links unavailable", notes)

    def test_reject_pr_as_issue_and_failed_requests(self):
        for value in [{"number": 42, "pull_request": {}}, OSError("rate limited"), None]:
            notes = set()
            result = tickets.retrieve(
                Mock(side_effect=[value]), graphql, CONFIG_ALL, LINKS, 1, 2000, notes
            )
            self.assertFalse(result)
            self.assertIn("GitHub issue unavailable", notes)

    def test_budget_and_explicit_criteria(self):
        long_body = "Leading prose " * 2000 + "\n## Acceptance criteria\n- A test\n"
        for count, chars, _, _ in supplement.LIMITS.values():
            notes = set()

            def huge(path):
                return dict(issue_get(path), body=long_body)

            items = tickets.retrieve(huge, graphql, CONFIG_ALL, LINKS, count, chars, notes)
            self.assertEqual(len(items), count)
            self.assertLessEqual(tickets.size(items), chars)
            self.assertIn("Ticket context truncated", notes)
            self.assertEqual(items[0]["criteria"], {"G42.1": "A test"})
        body = (
            "Ordinary prose\n- Just a note\n```\n- [ ] sample\n```\n"
            "**Acceptance Criteria:**\n1. First\n* Second\n## Notes\n- Third\n- [x] Fourth"
        )
        self.assertEqual(list(tickets.requirements(body)), ["First", "Second", "Fourth"])
        item = tickets.pack(
            "G1", "contact a@example.com", "Background text, +1 555 555 0100", 900, set()
        )
        self.assertEqual(item["criteria"], {})
        self.assertNotIn("example.com", str(item))
        self.assertNotIn("555", str(item))

    @patch("automation.review.build_opener")
    def test_response_limit_and_linear_header(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b"12345"
        with self.assertRaises(ValueError):
            review.request(tickets.LINEAR_GRAPHQL, "fixture", {}, max_bytes=4)
        response.read.assert_called_once_with(5)
        sent = opener.return_value.open.call_args.args[0]
        self.assertEqual(sent.get_header("Authorization"), "fixture")


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.sources = {
            "tests/test_fmt.py": "assert normalize('')",
            "tests/integration/test_fmt_run.py": "normalize('')",
            "helpers.py": "def helper(): pass",
            "main.py": "normalize('value')",
            "README.md": "Using fmt",
            "RUNBOOK.md": "How to run fmt",
            ".env.py": "private",
            "secrets/source.py": "private",
            "fmt.py": "already present",
            "vendor/fmt.py": "skip",
            "other/linked.py": "symlink",
        }
        self.code = "from helpers import helper\n+def normalize(value):\n+    return helper(value)"

    def get(self, path):
        if path == f"/git/trees/{HEAD}?recursive=1":
            return {
                "truncated": False,
                "tree": [
                    {
                        "type": "blob",
                        "mode": "120000" if name.endswith("linked.py") else "100644",
                        "size": len(text),
                        "path": name,
                    }
                    for name, text in self.sources.items()
                ],
            }
        self.assertTrue(path.endswith("?ref=" + HEAD))
        text = self.sources[path.split("?", 1)[0][len("/contents/") :]]
        return {
            "type": "file",
            "encoding": "base64",
            "content": base64.b64encode(text.encode()).decode(),
        }

    def test_other_files_and_limits(self):
        for _, _, chars, limit in supplement.LIMITS.values():
            fetch = Mock(side_effect=self.get)
            items = discovery.discover(fetch, PR, [file()], [self.code], {}, limit, chars, set())
            self.assertLessEqual(tickets.size(items), chars)
            self.assertLessEqual(fetch.call_count, limit + 1)
            self.assertEqual(fetch.call_count, len(set(c.args[0] for c in fetch.call_args_list)))
        self.assertCountEqual(
            [i["kind"] for i in items], ["test", "test", "caller", "dependency", "doc", "doc"]
        )
        self.assertFalse(any("private" in item["text"] for item in items))

    def test_truncation_and_unavailable_tree(self):
        for answer in [ValueError(), {"tree": [], "truncated": True}, {"bad": "shape"}]:
            notes = set()
            items = discovery.discover(Mock(side_effect=[answer]), PR, [], [], {}, 2, 4000, notes)
            self.assertFalse(items)
            self.assertTrue(notes)


class ReportingTests(unittest.TestCase):
    def setUp(self):
        self.extra = supplement.Supplement(
            tickets=[tickets.pack("L1", SECRET, "- [ ] " + PRIVATE, 1000, set())],
            related=[dict(kind="test", path="test_fmt.py", start=30, text="test()\nassert good")],
        )
        self.row = dict(id="L1.1", status="Satisfied", path="fmt.py", line=1)

    def render(self, entries):
        return review.render(
            "risk",
            HEAD,
            dict(findings=[], gaps=[], assessments=entries),
            {"fmt.py": {1}},
            [],
            None,
            self.extra,
        )[1]

    def test_status_and_citations(self):
        for status in supplement.STATUSES:
            body = self.render([dict(self.row, status=status)])
            self.assertIn("| Criterion 1 | " + status + " |", body)
            self.assertNotIn(PRIVATE, body)
        self.assertIn("Satisfied", self.render([dict(self.row, path="test_fmt.py", line=31)]))
        for rows in [
            [],
            [dict(self.row, id="L1.2")],
            [self.row, self.row],
            [dict(self.row, line=0)],
            [dict(self.row, path="test_fmt.py", line=32)],
            [dict(self.row, status="Yes")],
        ]:
            self.assertIn("Unverified", self.render(rows))
            self.assertIn("INCOMPLETE", self.render(rows))

    @patch("automation.review.summary")
    def test_linear_finding_prose_default(self, summary):
        finding = dict(
            severity="Medium",
            confidence="Proven",
            path="fmt.py",
            line=1,
            failure="Midnight delivery fails for ABC-13.",
            impact=PRIVATE,
            fix="Retry the notification. token: hidden",
            category="retry",
        )

        def send(url, token, body, **kw):
            if url.endswith("/chat/completions"):
                return completion(
                    dict(
                        findings=[finding],
                        assessments=[self.row],
                        gaps=[SECRET],
                        limitations=[SECRET],
                    )
                )
            return graphql(url, token, body, **kw)

        with patch("automation.review.request", side_effect=send) as network:
            body = review.analyze(issue_get, LINKS, CONFIG_ALL)
        self.assertEqual(
            sum(c.args[0].endswith("/chat/completions") for c in network.call_args_list), 1
        )
        self.assertIn("FIX RECOMMENDED", body)
        self.assertIn("Midnight delivery fails", body)
        self.assertIn(PRIVATE, body)
        self.assertIn("Suggested fix** — Retry the notification", body)
        self.assertNotIn(PRIVATE, str(summary.call_args_list))
        for text in ("ABC-13", "hidden", SECRET, "fixed categories"):
            self.assertNotIn(text, body)

    @patch("automation.review.summary")
    def test_full_pipeline_one_model_call_no_private_output(self, summary):
        private = f"{PRIVATE} {SECRET} ABC-13 https://linear.app/example/issue/ABC-13"

        def send(url, token, body, **kw):
            if url.endswith("/chat/completions"):
                self.assertEqual(token, CONFIG_ALL["REVIEW_API_KEY"])
                self.assertIn(PRIVATE, body["messages"][1]["content"])
                self.assertNotIn("private-fixture", str(body))
                return completion(
                    dict(
                        assessments=[self.row],
                        gaps=[private],
                        findings=[
                            dict(
                                severity="High",
                                confidence="Proven",
                                path="fmt.py",
                                line=1,
                                impact=private,
                                fix=private,
                                failure=private,
                                category=private,
                            )
                        ],
                    )
                )
            return graphql(url, token, body, **kw)

        with patch("automation.review.request", side_effect=send) as network:
            body = review.analyze(issue_get, LINKS, dict(CONFIG_ALL, ALLOW_PRIVATE_PROSE="false"))
        self.assertEqual(network.call_count, 4)
        self.assertEqual(sum(c.args[0].endswith("/chat/completions") for c in network.call_args_list), 1)
        self.assertIn("GitHub issue #42", body)
        self.assertIn("Keep the header", body)
        self.assertIn("BLOCK", body)
        self.assertIn("Criterion 1 | Satisfied", body)
        for value in [PRIVATE, SECRET, "ABC-13", "linear.app", "private-fixture"]:
            self.assertNotIn(value, body + str(summary.call_args_list))
        self.assertIn("Ticket characters", str(summary.call_args_list))

    @patch("automation.review.summary")
    def test_review_without_linear_reference(self, summary):
        pr = dict(
            PR,
            title="Update formatting",
            body="Keep the output readable.",
            head=dict(PR["head"], ref="codex/update-formatting"),
        )

        def get_fixture(path):
            return pr if path == "/pulls/7" else get(path)

        with TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            config = dict(
                CONFIG,
                LINEAR_ENABLED="true",
                LINEAR_TEAM_KEYS="OMA",
                LINEAR_API_KEY="linear-fixture",
                GITHUB_OUTPUT=output,
            )
            with patch("automation.review.request", return_value=completion()) as request:
                review.run_review(get_fixture, config)
            comments = [
                base64.b64decode(line.removeprefix("comment=")).decode()
                for line in output.read_text().splitlines()
                if line.startswith("comment=")
            ]

        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], CONFIG["API_BASE_URL"] + "/chat/completions")
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0].startswith(review.MARKER))
        self.assertIn("**CLEAR**", comments[0])
        self.assertIn("Linear tickets: 0", comments[0])
        summary.assert_called()

    def test_optional_gap_vs_material_gap(self):
        for gaps, expected in [([], "CLEAR"), (["Missing behavior contract"], "INCOMPLETE")]:
            with patch(
                "automation.review.request",
                side_effect=[OSError(), completion(dict(findings=[], gaps=gaps))],
            ):
                body = review.analyze(get, PR, dict(CONFIG_ALL, LINEAR_ENABLED="false"))
            self.assertIn(expected, body)
            self.assertIn("Native GitHub issue links unavailable", body)

    @patch("automation.review.request")
    def test_openai_uses_provider_defaults(self, send):
        send.return_value = completion()
        cfg = dict(CONFIG, API_BASE_URL="https://api.openai.com/v1/", MODEL="fixture-llm")
        self.assertIn("CLEAR", review.analyze(get, PR, cfg))
        send.assert_called_once()
        endpoint, token, data = send.call_args.args
        self.assertEqual(endpoint, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(token, cfg["REVIEW_API_KEY"])
        self.assertEqual(set(data), {"model", "messages"})
        self.assertNotIn("max_tokens", data)

    def test_independent_opt_ins(self):
        config = dict(CONFIG_ALL, REVIEW_GITHUB_ISSUES_ENABLED="false")
        with patch(
            "automation.review.request", side_effect=[linear("ABC-13"), completion()]
        ) as send:
            body = review.analyze(get, dict(PR, title="ABC-13"), config)
            self.assertIn("Linear ticket 1", body)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0].args[0], tickets.LINEAR_GRAPHQL)

        def only_code(path):
            return {"tree": [], "truncated": False} if "/git/trees/" in path else get(path)

        with patch("automation.review.request", return_value=completion()) as send:
            body = review.analyze(only_code, LINKS, dict(CONFIG, EXPANDED_CONTEXT="true"))
            self.assertIn("CLEAR", body)
            send.assert_called_once()
            self.assertNotIn("ABC-13", str(send.call_args))

    def test_disabled_isolation(self):
        with patch("automation.review.request", return_value=completion()) as send:
            review.analyze(get, LINKS, dict(CONFIG, EXPANDED_CONTEXT="false"))
        send.assert_called_once()
        self.assertNotIn("ABC-13", str(send.call_args))
        self.assertNotIn("supplement", send.call_args.args[2]["messages"][1]["content"])
