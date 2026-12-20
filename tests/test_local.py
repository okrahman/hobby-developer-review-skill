import importlib.util
import os
import re
import subprocess
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "hobby-project-review"
spec = importlib.util.spec_from_file_location("clock", SKILL / "scripts/review_clock.py")
clock = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clock)


class ClockTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.args = Namespace(
            state=Path(folder.name) / "clock.json",
            mode="risk",
            action="start",
            started=0,
            checks_used=0,
            minutes=None,
        )

    def call(self, action, now=10, **kwargs):
        self.args.action = action
        vars(self.args).update(kwargs)
        return clock.apply(self.args, now)

    def test_interactive_limits_and_reporting_reserve(self):
        expected = {
            "quick": (2, 2, 0),
            "risk": (5, 4, 1),
            "release": (10, 6, 1),
            "deep": (15, 8, 2),
        }
        self.assertEqual(clock.LIMITS, expected)
        for mode, (minutes, checks, reviewers) in expected.items():
            with self.subTest(mode=mode):
                state = dict(mode=mode, started=0, minutes=60, checks_used=0, reviewers_used=0)
                budget = clock.status(state, 0)
                self.assertEqual(budget["remaining_seconds"], minutes * 60)
                self.assertEqual(budget["work_seconds"], minutes * 51)
                self.assertEqual(budget["checks_left"], checks)
                self.assertEqual(budget["reviewers_left"], reviewers)

    def test_no_overwrite_or_downgrade(self):
        self.call("start")
        with self.assertRaises(FileExistsError):
            self.call("start")
        with self.assertRaises(ValueError):
            self.call("raise", mode="quick")

    def test_early_checks_leave_time_and_report_reserve(self):
        self.call("start", checks_used=1)
        for i in range(3):
            self.assertTrue(self.call("check", now=i + 11)["allowed"])
        self.assertFalse(self.call("check", now=14)["allowed"])
        self.assertTrue(self.call("reviewer", now=15)["allowed"])
        self.assertFalse(self.call("reviewer", now=16)["allowed"])
        state = self.call("raise", now=20, mode="release")
        self.assertEqual(state["checks_left"], 2)
        self.assertEqual(state["work_seconds"], 490)
        self.assertFalse(self.call("check", now=510)["allowed"])

    def test_ceiling_and_expiry(self):
        self.call("start", minutes=3)
        self.assertEqual(self.call("raise", mode="deep", now=30)["remaining_seconds"], 150)
        self.assertFalse(self.call("check", now=153)["allowed"])
        self.assertEqual(self.call("status", now=200)["remaining_seconds"], 0)

    def test_expired_cannot_revive(self):
        self.call("start")
        self.assertFalse(self.call("raise", mode="deep", now=300)["allowed"])


class InstallationTests(unittest.TestCase):
    def test_relative_links(self):
        for md in SKILL.rglob("*.md"):
            for ref in re.findall(r"\]\(([^)]+)\)", md.read_text()):
                self.assertTrue((md.parent / ref.partition("#")[0]).is_file(), ref)

    def test_sync(self):
        with tempfile.TemporaryDirectory() as folder:

            def sync(*args):
                return subprocess.check_output(
                    [ROOT / "scripts/sync-local.sh", *args],
                    env=dict(os.environ, HOME=folder),
                    text=True,
                )

            root = Path(folder)
            targets = [
                root / dest / SKILL.name for dest in (".codex/skills", ".cline/skills", "Downloads")
            ]
            self.assertIn("update", sync("--dry-run"))
            self.assertFalse(any(root.iterdir()))
            targets[1].mkdir(parents=True)
            notes = targets[1] / "CHANGELOG.md"
            notes.write_text("my notes")
            (targets[1] / "openai.yaml").write_text("old metadata")
            sync()
            for t in targets:
                self.assertEqual((t / "SKILL.md").read_bytes(), (SKILL / "SKILL.md").read_bytes())
            self.assertEqual(notes.read_text(), "my notes")
            self.assertEqual(
                (targets[1] / "openai.yaml").read_bytes(),
                (SKILL / "agents/openai.yaml").read_bytes(),
            )
            self.assertNotIn("update", sync("--dry-run"))

    def test_docs_limits(self):
        from automation.context import TARGETS
        from automation.supplement import EXCERPTS, LIMITS

        guides = ROOT / "docs"
        local = (guides / "local.md").read_text()
        context = (guides / "context.md").read_text()
        costs = (guides / "costs.md").read_text()
        for mode, (minutes, checks, reviewers) in clock.LIMITS.items():
            self.assertIn(f"| {mode.title()} | {minutes} | {checks} | {reviewers} |", local)
            self.assertIn(
                f"| {minutes} | {checks} | {reviewers} |", (SKILL / "SKILL.md").read_text()
            )
            tickets, text, source, files = LIMITS[mode]
            sources, tests = EXCERPTS[mode]
            self.assertIn(
                f"| {mode.title()} | {tickets} | {text:,} | {source:,} | {files} | {sources} | {tests} |",
                context,
            )
            tokens = TARGETS[mode]
            self.assertIn(f"| {mode.title()} | Unlimited | {tokens:,} | 3 |", costs)
