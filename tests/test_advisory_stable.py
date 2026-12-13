import json
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "advisory_stable.py"
STABLE_REF = "refs/tags/advisory-stable"


class AdvisoryStableTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.repo = Path(folder)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Fixture")
        self.git("remote", "add", "origin", ".")
        self.commit("No workflow yet")
        self.git("tag", "v2.0.0")

        workflow = self.repo / ".github/workflows/review.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("on: workflow_call\n")
        self.git("add", str(workflow))
        self.old = self.commit("Add the reusable workflow")
        self.git("tag", "-a", "v2.1.0", "-m", "First stable")
        self.git("tag", "advisory-stable")
        self.latest = self.commit("Next stable")
        self.git("tag", "v2.2.0")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def verify(self, tag, **overrides):
        release = {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "published_at": "2026-01-01T00:00:00Z",
            "immutable": True,
        }
        release.update(overrides)
        return subprocess.run(
            ["python3", str(SCRIPT)],
            input=json.dumps(release),
            cwd=self.repo,
            text=True,
            capture_output=True,
        )

    def test_current_mutable_release_peels_annotated_tag_and_is_noop(self):
        self.assertNotEqual(self.git("rev-parse", "v2.1.0"), self.old)
        result = self.verify("v2.1.0", immutable=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"current={self.old}", f"target={self.old}"])

    def test_rejects_repointed_mutable_release(self):
        self.git("tag", "-fa", "v2.1.0", self.latest, "-m", "Repoint legacy release")
        self.assertEqual(self.git("rev-parse", "v2.1.0^{commit}"), self.latest)
        for immutable in (False, None, "true"):
            with self.subTest(immutable=immutable):
                result = self.verify("v2.1.0", immutable=immutable)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("requires a GitHub release marked immutable", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.git("rev-parse", STABLE_REF), self.old)

    def test_rejects_bootstrapping_from_mutable_release(self):
        self.git("tag", "-d", "advisory-stable")
        result = self.verify("v2.1.0", immutable=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires a GitHub release marked immutable", result.stderr)

    def test_advances_to_new_stable_and_rejects_downgrade(self):
        result = self.verify("v2.2.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [f"current={self.old}", f"target={self.latest}"])
        self.git("push", "-q", f"--force-with-lease={STABLE_REF}:{self.old}", "origin", f"{self.latest}:{STABLE_REF}")
        self.assertEqual(self.git("rev-parse", STABLE_REF), self.latest)

        older = self.verify("v2.1.0")
        self.assertNotEqual(older.returncode, 0)
        self.assertIn("move it backward or sideways", older.stderr)

    def test_ignores_drafts_prereleases_and_unpublished_releases(self):
        for overrides in ({"draft": True}, {"prerelease": True}, {"published_at": None}):
            with self.subTest(overrides=overrides):
                result = self.verify("v2.2.0", **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("did not return a published stable release", result.stderr)

    def test_rejects_release_without_the_workflow(self):
        result = self.verify("v2.0.0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".github/workflows/review.yml", result.stderr)

    def test_rejects_release_outside_main(self):
        side = self.git("commit-tree", "HEAD^{tree}", "-m", "Commit outside main")
        self.git("tag", "v2.3.0", side)
        result = self.verify("v2.3.0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside main", result.stderr)
