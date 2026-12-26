# Hobby Developer Review

I built this for the moment before I ship a change to a service I run on my own. If a background job retries after a timeout, could a customer get the same message twice? I want a reviewer that follows the retry, shows me where the duplicate can happen, and suggests the smallest safe fix.

**[Review locally](#install-locally)** if you want an agent to investigate your working tree and run focused checks. **[Automate PR reviews](#automate-pr-reviews)** if you want one advisory GitHub comment that you can refresh after a fix.

## Install locally

You'll need Git, Bash, and Python 3.10 or newer on a POSIX system. Clone the repository and preview the installation.

```bash
mkdir -p ~/Documents
cd ~/Documents
git clone https://github.com/okrahman/hobby-developer-review-skill.git
cd hobby-developer-review-skill
./scripts/sync-local.sh --dry-run
```

The script installs separate copies under `~/.codex/skills`, `~/.cline/skills`, and `~/Downloads`. It preserves unrelated notes but updates managed files. Save any personal edits to those files before continuing.

```bash
./scripts/sync-local.sh
```

For just one host, you can instead copy the entire [hobby-project-review](hobby-project-review/) folder into its skills directory.

Reload your agent's skills, open the project you want reviewed, and try one of these prompts.

```text
$hobby-project-review Review my working tree.
$hobby-project-review --mode risk Review retry handling in the message worker.
$hobby-project-review --mode release Check this migration before deployment.
```

Let the agent choose the depth when you're unsure. Ask for **Quick** for a small, isolated fix or **Deep** when you want to trace a failure across services. The [local guide](docs/local.md) covers time limits, checks, project profiles, and updating your installed copies.

## Automate PR reviews

The [shared GitHub Actions workflow](.github/workflows/review.yml) reads the PR through GitHub's API. It never runs proposed code, approves a PR, or merges changes. The basic setup needs no issue tracker.

1. **Choose a provider.** The [example workflow](examples/pr-review.yml) sends requests to OpenRouter by default. For a direct OpenAI key, add `api_base_url: https://api.openai.com/v1` under the review job's `with` block **before adding the key**. See [provider settings](docs/automation.md#provider-settings) for other compatible services.
2. **Install the workflow.** Copy the example into `.github/workflows/pr-review.yml` on your repository's default branch. Keep its permissions so the reviewer can read evidence and update its comment. Set the Actions variable `REVIEW_MODEL` to a model ID your provider supports.
3. **Preview a review.** In **Actions → Review PR → Run workflow**, select the default branch, enter the number of an open, ready PR from the same repository, and check **Preview review budget only**. Read the run summary for coverage and estimated usage. Preview can fetch optional context but makes no model requests and posts no comment.
4. **Enable live reviews.** Add a dedicated, spend-limited provider key as the Actions secret `REVIEW_API_KEY`. Run the workflow again with preview unchecked. Look for a comment showing the reviewed commit, verdict, and evidence.

Once installed, the example runs automatically when you open a ready PR or mark a draft ready. It skips forks. **After pushing fixes, run the workflow manually** with the PR number to refresh the comment for the latest commit. A push alone won't trigger it.

## Costs and privacy

The example pins `@v2.3.0`, which uses one model request and automatic review depth. The workflow in this checkout defaults to **Deep with three sequential requests**. Two independent reviews feed a final assessment. On a revision that supports these inputs, add the following under `with` to keep a single pass and automatic depth.

```yaml
review_turns: 1
review_mode: auto
```

This checkout tracks [finding history and dismissals](docs/results.md#finding-history), lists sensitive paths and prioritizes shared test setup. A matching complete review can [skip inference](docs/costs.md#unchanged-reviews). The released examples remain pinned to v2.3.0.

Each live rerun can incur charges. Token limits and preview estimates don't guarantee a dollar ceiling. See [cost controls](docs/costs.md) for examples and the [migration guide](docs/migrations.md) before changing versions. Callers using `@advisory-stable` adopt stable releases automatically.

The provider receives selected patches, nearby code, base instructions, and check results. Expanded context can include unchanged files. Set `expanded_context: false` to disable related-file discovery. Redaction is best effort. Only enable reviews where you can share the selected material with your provider.

If you enable Linear, finding explanations can reveal private requirements to anyone who can read the PR. Review the [security model](SECURITY.md) and [ticket settings](docs/context.md) before connecting an issue tracker.

## Reading a review

| Verdict | What to do |
| --- | --- |
| **BLOCK** | Resolve the demonstrated critical or high-impact defect before merging. |
| **FIX RECOMMENDED** | Check the cited failure path and address the finding. |
| **INCOMPLETE** | Inspect the missing evidence or provider error before relying on the review. |
| **CLEAR** | No actionable issue surfaced in the reviewed evidence. Check your required CI jobs separately. |

Start with the commit and coverage in the comment. The workflow in this checkout compares two fixed commits. At GitHub’s 300-file comparison limit it reports `INCOMPLETE` and skips inference. If an important patch was omitted, use a local review to inspect it. The hosted reviewer samples checks without waiting for CI to finish.

For a missing comment, an unexpected verdict, or a provider warning, see [verdicts and troubleshooting](docs/results.md). For draft reviews, restricted callers, or release management, see the [GitHub Actions guide](docs/automation.md).

### Optional single-use draft review

A trusted draft caller can run preflight, analysis and commenting on one disposable
runner. On GitHub.com the caller and reviewer must share an owner to use the
caller's self-hosted runner. Generate the runner label in trusted code and keep
PR input out of it. Configure a launcher-side startup watcher before enabling
C3D. Without it, a missing worker can delay hosted comments for the same PR.
See the [C3D setup guide](docs/automation.md#disposable-c3d-runners) and the
[shared-token risk](SECURITY.md#workflow-authority).

## License

Released under the [MIT License](LICENSE).
