"""Deterministic reporting and shared test setup use static GitHub data only."""

import base64
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

from test_review import CONFIG, HEAD, PR, comparison, completion, file, get

from automation import context, discovery, review, tickets
from automation.budget import InputBudget
from automation.supplement import Supplement


class StaticEvidence(unittest.TestCase):
    def test_risk_matches_both_names_respects_omissions_and_needs_no_inference(self):
        files = [
            file("db/migrations/001.sql"),
            file(".github/workflows/build.yml"),
            file("pkg/package-lock.json"),
            file("requirements-dev.txt"),
            dict(file("new"), previous_filename="Dockerfile", status="renamed"),
            file("auth/[x]@user.py"),
            file("secrets/auth.py"),
            dict(file("token.py"), previous_filename=".env"),
            file("login.py", "-----BEGIN RSA PRIVATE KEY-----"),
            file("display.py", "payment()"),
        ]
        paths = context.risk_paths(files)
        self.assertEqual(
            paths, sorted([f["filename"] for f in files[:4]] + ["Dockerfile", files[5]["filename"]])
        )
        with patch.object(review, "request") as request:
            decision, body = review.render(
                "quick", HEAD, {"gaps": [], "findings": []}, {}, [], None, risks=paths
            )
        request.assert_not_called()
        self.assertEqual(decision, "CLEAR")
        self.assertIn("Sensitive paths", body)
        self.assertIn(r"auth/\[x\]", body)
        self.assertNotIn("@user", body)
        self.assertNotIn("token.py", body)
        self.assertIn("Dockerfile", body)

    def test_risk_on_an_unavailable_review_and_bounded_output(self):
        files = [dict(file("migrations/001.sql"), patch=None)]

        def fetch(path):
            return comparison(files) if path.startswith("/compare/") else get(path)

        with patch.object(review, "provider") as provider:
            body = review.analyze(fetch, PR, CONFIG)
        provider.assert_not_called()
        self.assertIn("migrations/001.sql", body)
        self.assertTrue(body.endswith(review.FALLBACK))
        paths = [f"auth/{n}/" + "x" * 200 for n in range(299)]
        _, body = review.render(
            "quick", HEAD, {"gaps": [], "findings": []}, {}, [], None, risks=paths
        )
        self.assertIn("more matches", body)
        self.assertLess(len(body.encode()), review.COMMENT_BYTES)

    def setUp(self):
        self.files = [file("pkg/tests/unit/test_date.py"), file("web/src/date.spec.ts")]
        self.setup = [
            "pkg/tests/conftest.py",
            "conftest.py",
            "web/src/setupTests.ts",
            "web/vitest.setup.js",
        ]
        self.tree = (
            self.setup
            + [
                "other/tests/conftest.py",
                "other/tests/setup.js",
                "web/tests/setup.ts",
                "web/node_modules/jest.setup.js",
                "secrets/conftest.py",
            ]
            + [f"tests/test_{n}.py" for n in range(30)]
        )

    def fetch(self, path):
        if path.startswith("/compare/"):
            return comparison(self.files)
        if path.startswith("/git/trees/"):
            return {
                "truncated": False,
                "tree": [
                    {
                        "type": "blob",
                        "mode": "120000" if name == "web/tests/setup.ts" else "100644",
                        "size": 45,
                        "path": name,
                    }
                    for name in self.tree
                ],
            }
        if path.startswith("/contents/") and unquote(path[10:].split("?")[0]) in self.tree:
            self.assertTrue(path.endswith("?ref=" + HEAD))
            source = b"token = 'must-not-cross'\nshared_setup()\n"
            return {
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(source).decode(),
            }
        return get(path)

    def test_setup_reaches_provider_ahead_of_other_tests_and_obeys_opt_out(self):
        for expanded in ("true", "false"):
            with patch.object(review, "request", return_value=completion()) as provider:
                body = review.analyze(
                    self.fetch, dict(PR, changed_files=2), dict(CONFIG, EXPANDED_CONTEXT=expanded)
                )
            self.assertIn("CLEAR", body)
            provider.assert_called_once()
            data = provider.call_args.args[2]["messages"][1]["content"]
            self.assertNotIn("must-not-cross", data)
            if expanded == "false":
                self.assertNotIn("shared_setup", data)
                continue
            items = json.loads(data)["context"]["supplement"]["related"]
            self.assertCountEqual([item["path"] for item in items], self.setup)
            self.assertTrue(all(item["setup"] and item["kind"] == "test" for item in items))
            self.assertEqual(data.count("shared_setup"), 4)

    def test_setup_first_even_with_workflow_pressure_and_tiny_budgets(self):
        fetch = Mock(side_effect=self.fetch)
        files = [file(".github/workflows/test.yml"), *self.files]
        notes = set()
        items = discovery.discover(fetch, PR, files, [], {}, 1, 180, notes)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(items), 1)
        self.assertIn(items[0]["path"], self.setup)
        self.assertLessEqual(tickets.size(items), 180)
        self.assertTrue(notes)

    def test_multiline_setup_credentials_never_reach_provider(self):
        for path, source in (
            ("web/jest.setup.cjs", "process.env.API_KEY ||= `\nfixture-hidden\n`;"),
            ("web/jest.setup.mjs", "const API_KEY = `\nfixture-hidden\n`;"),
            ("web/vitest.setup.ts", "const API_KEY: string = `prefix\nfixture-hidden`;"),
            ("web/jest.setup.js", "process.env.TOKEN =\n `\nfixture-hidden\n`;"),
            ("pkg/tests/conftest.py", 'password = r"""\nfixture-hidden\n"""'),
            ("pkg/tests/conftest.py", 'os.environ["API_KEY"] = (\n    "fixture-hidden"\n)'),
        ):
            with self.subTest(path=path):
                self.tree = [path]

                def fetch(request, path=path, source=source):
                    if request == f"/contents/{path}?ref={HEAD}":
                        return {
                            "type": "file",
                            "encoding": "base64",
                            "content": base64.b64encode(source.encode()).decode(),
                        }
                    return self.fetch(request)

                with (
                    patch.object(review, "provider", return_value=completion()) as provider,
                    patch.object(review, "summary") as summary,
                ):
                    body = review.analyze(fetch, dict(PR, changed_files=2), CONFIG)
                provider.assert_called_once()
                self.assertNotIn(
                    "fixture-hidden", str(provider.call_args) + body + str(summary.call_args_list)
                )
                self.assertIn("**CLEAR**", body)
                self.assertIn("Related source unavailable", body)

    def test_setup_conventions_and_scope(self):
        for name in ("jest.setup.ts", "test/setup.ts", "setup-tests.mjs", "vitest.setup.tsx"):
            self.assertEqual(
                discovery.shared_setup({name, "unrelated/" + name}, {"src/a.test.js"}), [name]
            )
        self.assertEqual(discovery.shared_setup({"conftest.py"}, {"a_test.py"}), ["conftest.py"])
        self.assertEqual(discovery.shared_setup(set(self.setup), {"pkg/date.py"}), [])

    def test_setup_reduces_to_complete_redacted_lines_before_omission(self):
        budget = context.select([file("test_x.py")], 1, 0)
        lines = ["setup_" + str(i) + "()" * 25 for i in range(45)]
        setup = {
            "kind": "test",
            "path": "conftest.py",
            "start": 1,
            "setup": True,
            "text": "\n".join(lines),
        }
        supplement = Supplement(related=[setup])
        limits = InputBudget(300, 0, 0)
        _, data, _ = limits.fit(
            budget,
            "prompt",
            {"supplement": supplement.payload()},
            None,
            supplement,
            self.fail,
        )
        self.assertLessEqual(len(data.encode()) + len("prompt"), 3 * limits.effective)
        (retained,) = json.loads(data)["context"]["supplement"]["related"]
        rows = retained["text"].splitlines()
        self.assertTrue(0 < len(rows) < len(lines))
        self.assertEqual(rows, lines[: len(rows)])
        self.assertEqual(supplement.related, [retained])
