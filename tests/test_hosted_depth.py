"""Exercise discovery, input fitting and rendered evidence without live services."""

import json
import unittest
from unittest.mock import Mock, patch

from test_review import CONFIG, EMPTY, HEAD, PR, comparison, completion, file, get
from test_reliability import CALLER, source

from automation import context, dependencies, discovery, review, tickets, workflows
from automation.supplement import EXCERPTS, LIMITS, Supplement


class HostedDepth(unittest.TestCase):
    def test_windows_filter_before_counting_and_preserve_lines(self):
        rows = [f"line {n}" for n in range(1, 181)]

        def fetch(path):
            return source("\n".join(rows)) if "AGENTS" not in path else get(path)

        locations = {f"{n}.md": {1} for n in range(7)}
        locations.update({f"{n}.py": {27, 30, 133} for n in range(8)})
        for expanded, count, width in [(True, 6, 50), (False, 3, 22)]:
            read = Mock(side_effect=fetch)
            extra = context.extra_context(read, PR, locations, expanded=expanded)
            self.assertEqual(read.call_count, 1 + count)
            del extra["base_guidance_excerpt"]
            self.assertEqual(len(extra), count * (2 if expanded else 1))
            seen = set()
            for key, value in extra.items():
                name, start = key.split(" from L")
                lines = value.splitlines()
                self.assertEqual(lines[0], f"line {start}")
                self.assertLessEqual(len(lines), width)
                self.assertFalse(seen.intersection((name, line) for line in lines))
                seen.update((name, line) for line in lines)

    def test_default_discovers_head_definitions_once_and_never_sends_raw_cache(self):
        main = "from .lib import first as run, second\nrun()\nsecond()"
        lib = (
            "from .other import cycle\npassword = 'never-display'\ndef first(): return cycle()\n"
            + "\n" * 70
            + "def second(): return 2"
        )

        def fetch(path):
            if path.startswith("/compare/"):
                return comparison([dict(file("pkg/main.py"), patch="@@ -2 +2 @@\n-old()\n+run()")])
            if "/git/trees/" in path:
                self.assertIn(HEAD, path)
                return dict(
                    truncated=False,
                    tree=[dict(type="blob", mode="100644", size=100, path="pkg/lib.py")],
                )
            if "/contents/pkg/" in path:
                self.assertTrue(path.endswith("?ref=" + HEAD))
                return source(main if "main.py" in path else lib)
            return get(path)

        for expanded in (None, "true", "false"):
            read = Mock(side_effect=fetch)
            cfg = dict(CONFIG, REVIEW_MODE="risk")
            if expanded is not None:
                cfg["EXPANDED_CONTEXT"] = expanded
            with (
                patch.object(review, "request", return_value=completion()) as send,
                patch.object(review, "summary") as log,
            ):
                body = review.analyze(read, PR, cfg)
            send.assert_called_once()
            data = send.call_args.args[2]["messages"][1]["content"]
            self.assertNotIn("never-display", data + body + str(log.call_args_list))
            self.assertNotIn("other.py", str(read.call_args_list))
            if expanded == "false":
                self.assertNotIn("/git/trees/", str(read.call_args_list))
                self.assertNotIn("supplement", data)
                continue
            self.assertEqual(str(read.call_args_list).count("/contents/pkg/lib.py"), 1)
            items = json.loads(data)["context"]["supplement"]["related"]
            self.assertEqual(len(items), 2)
            self.assertIn("def first", items[0]["text"])
            self.assertIn("def second", items[1]["text"])
            self.assertIn("Included: 1", str(log.call_args_list))
            self.assertIn("Model request:", str(log.call_args_list))

    def test_relative_imports_ambiguity_and_cycles(self):
        sources = {
            "app/ui/main.ts": ("import { apply as run } from '../lib';\nrun()", {2}),
            "app/widget.jsx": ("import Button from './button';\n<Button />", {2}),
            "pkg/main.py": ("import pkg.worker as work\nwork.run()", {2}),
        }
        eligible = {"app/lib.ts", "app/button/index.jsx", "pkg/worker.py"}
        refs = dependencies.references(sources, eligible)
        self.assertEqual(set(refs), eligible)
        self.assertEqual(
            dependencies.definitions(
                "app/lib.ts", "// hi\nexport function apply() {}", refs["app/lib.ts"]
            ),
            [(1, 51)],
        )
        self.assertTrue(
            dependencies.definitions(
                "app/button/index.jsx",
                "export default function Button() {}",
                refs["app/button/index.jsx"],
            )
        )
        self.assertNotIn("app/lib.ts", dependencies.references(sources, eligible | {"app/lib.js"}))
        for code in ["from .worker import *", "importlib.import_module('worker')", "def broken("]:
            self.assertEqual(dependencies.references({"pkg/main.py": (code, {1})}, eligible), {})
        self.assertEqual(
            dependencies.definitions("worker.py", "def run(): pass\ndef run(): pass", ["run"]), []
        )

    def test_mode_caps_include_failed_reads_and_redaction(self):
        def fetch(path):
            if "/git/trees/" in path:
                return dict(
                    truncated=False,
                    tree=[
                        dict(type="blob", mode="100644", size=99, path=f"{prefix}{i}.py")
                        for prefix in ("test_fmt", "fmt")
                        for i in range(20)
                    ],
                )
            if "fmt0.py" in path:
                raise OSError()
            if "fmt1.py" in path:
                return source("-----BEGIN " + "PRIVATE KEY-----\nhidden")
            return source("fmt()\n" * 200)

        for mode, (_, _, chars, reads) in LIMITS.items():
            read = Mock(side_effect=fetch)
            stats = {}
            items = discovery.discover(
                read,
                PR,
                [file()],
                ["fmt()"],
                {},
                reads,
                chars,
                set(),
                caps=EXCERPTS[mode],
                stats=stats,
            )
            self.assertLessEqual(tickets.size(items), chars)
            self.assertLessEqual(read.call_count, reads + 1)
            self.assertEqual(stats["reads"], read.call_count - 1)
            self.assertNotIn("hidden", str(items))
            self.assertLessEqual(sum(i["kind"] == "caller" for i in items), EXCERPTS[mode][0])
            self.assertLessEqual(sum(i["kind"] == "test" for i in items), EXCERPTS[mode][1])

    def test_tight_budget_drops_background_before_dependencies(self):
        items = [
            dict(kind="doc", path="README.md", start=1, text="x" * 3800),
            dict(kind="test", path="test_lib.py", start=1, text="test()"),
            dict(kind="dependency", path="lib.py", start=1, text="def run(): pass", direct=True),
        ]

        def mocked_discovery(*args, stats, **kwargs):
            stats.update(reads=3, resolved=1)
            return list(items)

        def analyze(**config):
            with (
                patch("automation.supplement.discover", side_effect=mocked_discovery),
                patch.object(review, "request", return_value=completion()) as send,
                patch.object(review, "summary") as summary,
            ):
                review.analyze(get, PR, dict(CONFIG, REVIEW_MODE="risk", **config))
            send.assert_called_once()
            return send.call_args.args[2]["messages"], str(summary.call_args_list)

        full, _ = analyze()
        maximum = (sum(len(m["content"].encode()) for m in full) - 1800) * 10 // 27
        reduced, report = analyze(MAX_INPUT_TOKENS=maximum)
        payload = json.loads(reduced[1]["content"])
        self.assertEqual(
            [item["kind"] for item in payload["context"]["supplement"]["related"]],
            ["dependency", "test"],
        )
        self.assertEqual(len(payload["patches"]), 1)
        self.assertIn("Excerpts trimmed: 1", report)
        self.assertIn("Docs: 0", report)

    def test_no_external_or_ticket_requests_by_default(self):
        remote = f"jobs:\n  build:\n    uses: other/tools/{CALLER}@{HEAD}"

        def fetch(path):
            if path.startswith("/compare/"):
                return comparison([file(CALLER)])
            if CALLER in path:
                return source(remote)
            return get(path)

        with (
            patch.object(review, "request", return_value=completion()) as send,
            patch.object(review, "read_json") as public,
        ):
            body = review.analyze(fetch, dict(PR, title="Fixes #42 and OMA-11"), CONFIG)
        self.assertIn("Workflow reference excluded", body)
        public.assert_not_called()
        send.assert_called_once()
        self.assertTrue(send.call_args.args[0].endswith("/chat/completions"))

    def test_soft_deadline_preserves_available_evidence_and_preview(self):
        for preview in (False, True):
            now = [0]

            def fetch(path):
                if "/contents/fmt.py" in path:
                    now[0] = 61
                    return source("retained()")
                self.assertNotIn("/git/trees/", path)
                return get(path)

            with (
                patch("automation.review.time.monotonic", side_effect=lambda: now[0]),
                patch.object(review, "request", return_value=completion()) as send,
                patch.object(review, "summary") as summary,
            ):
                body = review.analyze(fetch, PR, dict(CONFIG, BUDGET_PREVIEW=preview))
            self.assertIn("discovery reached 60 seconds", str(summary.call_args_list))
            self.assertIn("Context discovery: 61.0s", str(summary.call_args_list))
            if preview:
                send.assert_not_called()
                self.assertIsNone(body)
            else:
                send.assert_called_once()
                self.assertIn("retained()", str(send.call_args))
                self.assertIn("**CLEAR**", body)

    def test_limitations_and_private_assessments(self):
        result = dict(EMPTY, limitations=["Optional runbook missing"])
        for gaps, expected in [([], "CLEAR"), (["Unverified retry behavior"], "INCOMPLETE")]:
            verdict, body = review.render("risk", HEAD, dict(result, gaps=gaps), {}, [], None)
            self.assertEqual(verdict, expected)
            self.assertIn("Informational limitations", body)
        extra = Supplement(
            tickets=[dict(id="L1", criteria={"L1.1": "private"})],
            related=[dict(path="lib.py", start=n, kind="dependency", text="code") for n in (5, 42)],
        )
        for line in [5, 42, 20]:
            response = dict(
                result, assessments=[dict(id="L1.1", status="Satisfied", path="lib.py", line=line)]
            )
            verdict, body = review.render("risk", HEAD, response, {}, [], None, extra)
            self.assertEqual(verdict, "INCOMPLETE" if line == 20 else "CLEAR")
            self.assertNotIn("runbook", body)
        with self.assertRaises(ValueError):
            review.render("risk", HEAD, dict(result, limitations="bad"), {}, [], None)

    def test_shell_precedence_and_unsupported_interpreters(self):
        workflow = """defaults:
  run:
    shell: python
jobs:
  python:
    steps:
      - run: |
          import pytest
          pytest
      - shell: bash
        run: npm test
  shell:
    defaults:
      run:
        shell: sh
    steps:
      - run: go test
      - shell: python
        run: pytest
      - shell: custom {0}
        run: cargo test
      - shell: ${{ matrix.shell }}
        run: node --test
"""
        self.assertEqual(workflows.run_commands(workflow), ["npm test", "go test"])

    def test_truncated_patch_and_pinned_snapshot(self):
        text = "jobs:\n  build:\n    steps:\n      - run: npm test"
        added = dict(
            file(CALLER),
            status="added",
            changes=5,
            patch="@@ -0,0 +1,4 @@\n+" + text.replace("\n", "\n+"),
        )
        budget = context.select([added], 1, 10000)
        self.assertTrue(budget.exclusions)
        self.assertFalse(workflows.configured_commands(budget, None, {}))
        modified = dict(
            file(CALLER), patch="@@ -4 +4 @@\n-      - run: pytest\n+      - run: npm test"
        )
        reads = []

        def fetch(path):
            if path.startswith("/compare/"):
                return comparison([modified])
            if CALLER in path:
                reads.append(path)
                return source(text)
            return get(path)

        with patch.object(review, "request", return_value=completion()):
            body = review.analyze(fetch, PR, dict(CONFIG, EXPANDED_CONTEXT=False))
        self.assertEqual(reads, [f"/contents/{CALLER}?ref={HEAD}"])
        self.assertIn("Configured commands (execution unverified): `npm test`", body)

    def test_changed_or_ineligible_package_cannot_disambiguate_import(self):
        main = "from .lib import run\nrun()"
        module = dict(type="blob", mode="100644", path="pkg/lib.py", size=40)
        package = dict(module, path="pkg/lib/__init__.py")
        for changed, mode in [(True, "100644"), (False, "120000")]:
            files = [file("pkg/main.py")]
            if changed:
                files.append(file(package["path"]))
            fetch = Mock(
                return_value=dict(truncated=False, tree=[module, dict(package, mode=mode)])
            )
            notes = set()
            items = discovery.discover(
                fetch,
                PR,
                files,
                [main],
                {},
                2,
                6000,
                notes,
                sources={"pkg/main.py": (main, {2})},
            )
            self.assertFalse(items)
            self.assertIn("Ambiguous dependency skipped", notes)
            fetch.assert_called_once_with(f"/git/trees/{HEAD}?recursive=1")

    def test_constants_and_approximate_excerpts_share_one_read(self):
        main = "from .lib import LIMIT\nprint(LIMIT)"
        entry = dict(type="blob", mode="100644", path="pkg/lib.py", size=1800)
        for declaration, exact in [
            ("LIMIT = 50", True),
            ("LIMIT: int = 50", True),
            ("LIMIT, unit = config()", False),
        ]:
            text = "LIMITED = 1\n" * 100 + "password = 'hide-this'\n" + declaration
            fetch = Mock(side_effect=[dict(truncated=False, tree=[entry]), source(text)])
            items = discovery.discover(
                fetch,
                PR,
                [file("pkg/main.py")],
                [main],
                {},
                2,
                6000,
                set(),
                sources={"pkg/main.py": (main, {2})},
                caps=(1, 1),
            )
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(len(items), 1)
            self.assertEqual(bool(items[0].get("direct")), exact)
            self.assertIn(declaration, items[0]["text"])
            self.assertNotIn("hide-this", str(items))
            self.assertLessEqual(tickets.size(items), 6000)

    def test_changed_js_use_outranks_earlier_unchanged_use(self):
        code = """import { first } from './a'
import { second as run } from './b'
first()
run()
run()"""
        for ext in ("ts", "js"):
            paths = [f"a.{ext}", f"b.{ext}"]
            for changed, expected in [({5}, paths[::-1]), ({1}, paths)]:
                refs = dependencies.references({f"main.{ext}": (code, changed)}, set(paths))
                self.assertEqual(list(refs), expected)

    def test_inherited_cmd_continuation_is_not_a_test_command(self):
        workflow = """defaults:
  run:
    shell: cmd
jobs:
  check:
    steps:
      - run: |
          echo ^
          npm test
      - run: pytest
      - shell: CMD
        run: |
          echo ^
          node --test
"""
        self.assertEqual(workflows.run_commands(workflow), ["pytest"])

    def test_js_declarations_inside_comments_and_literals(self):
        fake = "export function run() {}"
        for source_text in (
            "/*\n" + fake + "\n*/",
            "// " + fake,
            "const example = `escaped \\`\n" + fake + "\n`",
            "const example = 'continued\\\n" + fake + "\\\n'",
            'const example = "continued\\\n' + fake + '\\\n"',
            "const example = `${nested(`\n" + fake + "\n`)}`",
            "/* unfinished\n" + fake,
        ):
            with self.subTest(source=source_text):
                self.assertFalse(dependencies.definitions("lib.ts", source_text, ["run"]))

    def test_js_real_exports_keep_original_line_numbers(self):
        text = """/* export function hidden() {}
export function run() {}
*/
const msg = `
export type Config = number
`
export function run() {}
export class Task {}
export const count = 1
export type Config = string"""
        for ext in ("ts", "js"):
            spans = dependencies.definitions("lib." + ext, text, ["run", "Task", "count", "Config"])
            self.assertEqual([start for start, _ in spans], [6, 7, 8, 9])

    def test_ambiguous_js_falls_back_to_approximate_context(self):
        main = "import {run} from './lib'\nrun()"
        entry = dict(type="blob", mode="100644", path="lib.js", size=100)
        fetch = Mock(
            side_effect=[
                dict(truncated=False, tree=[entry]),
                source("const doc = `\nexport function run() {}"),
            ]
        )
        items = discovery.discover(
            fetch, PR, [file("app.js")], [main], {}, 2, 6000, set(), sources={"app.js": (main, {2})}
        )
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0].get("direct"))

    def test_shadowed_python_calls_do_not_resolve_to_module_import(self):
        for local in (
            "def f(run): return run()",
            "def f():\n    run = callback\n    return run()",
            "def f():\n    from other import run\n    return run()",
            "def f():\n    def run(): pass\n    return run()",
            "def f(run):\n    def nested(): return run()",
            "callbacks = [run() for run in functions]",
            "cb = lambda run: run()",
        ):
            with self.subTest(local=local):
                text = "from lib import start as run\n" + local
                self.assertFalse(dependencies.references({"app.py": (text, {2, 3, 4})}, {"lib.py"}))

    def test_python_module_alias_and_unshadowed_closures(self):
        text = "import lib as api\ndef f(api): return api.wrong()\ndef g():\n    def inner(): return api.right()"
        refs = dependencies.references({"app.py": (text, {2, 4})}, {"lib.py"})
        self.assertEqual(list(refs["lib.py"]), ["right"])
        text = "from lib import run\ndef f():\n    def inner(): return run()"
        self.assertIn("lib.py", dependencies.references({"app.py": (text, {3})}, {"lib.py"}))

    def test_powershell_block_comments_are_not_commands(self):
        for shell in ("pwsh", "PowerShell"):
            workflow = f"""defaults:
  run:
    shell: {shell}
jobs:
  win:
    steps:
      - run: |
          <#
          npm test
          #>
      - run: pytest
  other:
    defaults:
      run:
        shell: bash
    steps:
      - shell: {shell}
        run: |
          <#
          node --test
          #>
      - run: go test
"""
            with self.subTest(shell=shell):
                self.assertEqual(workflows.run_commands(workflow), ["pytest", "go test"])
