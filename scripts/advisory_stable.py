"""Validate a published GitHub release before advancing the advisory tag."""

import json
import subprocess
import sys


STABLE_REF = "refs/tags/advisory-stable"
REVIEW_WORKFLOW = ".github/workflows/review.yml"


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def is_ancestor(ancestor, descendant):
    result = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant])
    if result.returncode == 1:
        return False
    result.check_returncode()
    return True


def review_update(release):
    if (
        release.get("draft") is not False
        or release.get("prerelease") is not False
        or not release.get("published_at")
    ):
        raise ValueError("GitHub did not return a published stable release.")

    tag = release["tag_name"]
    if not tag or tag == "advisory-stable":
        raise ValueError("The release needs its own version tag.")
    ref = f"refs/tags/{tag}"
    git("check-ref-format", ref)
    target = git("rev-parse", "--verify", f"{ref}^{{commit}}")
    if not is_ancestor(target, "HEAD"):
        raise ValueError("The release commit is outside main.")
    if git("cat-file", "-t", f"{target}:{REVIEW_WORKFLOW}") != "blob":
        raise ValueError("The release does not contain the reusable review workflow.")

    remote_ref = git("ls-remote", "--refs", "origin", STABLE_REF)
    current = remote_ref.split("\t")[0]
    if target != current and release.get("immutable") is not True:
        raise ValueError("Publishing to advisory-stable requires a GitHub release marked immutable.")
    if current and not is_ancestor(current, target):
        raise ValueError("Updating advisory-stable would move it backward or sideways.")

    return current, target


if __name__ == "__main__":
    try:
        current, target = review_update(json.load(sys.stdin))
    except (KeyError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
    print(f"current={current}\ntarget={target}")
