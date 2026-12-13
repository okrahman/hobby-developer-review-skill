# Hobby Developer Review Skill

I build and run deployed services as a solo hobby developer. A small change can send a message twice, lose a user's data, or leave a background job quietly failing. I want a second pair of eyes before I ship, and I also want time left to build things.

I wrote this skill around three questions. **What could realistically break? How do we know? What's the smallest safe fix?** A good review can be two sentences long. It should also know when to follow a retry all the way through to a real-world effect.

Use `$hobby-project-review` locally in an agent, or call the shared GitHub Actions workflow to post one advisory review comment on a pull request.

[Modes](#review-modes) · [Costs](#keeping-ai-review-costs-under-control) · [Verdicts](#reading-a-review) · [Installation](#install-locally) · [PR automation](#automate-pr-reviews) · [Profiles](#project-profiles) · [Troubleshooting](#privacy-and-troubleshooting)

## Review modes

The reviewer starts with the smallest mode that fits the consequences. The following limits apply to **interactive reviews**. Minutes include reading, validation, and reporting. Checks are validation commands. Looking at the diff doesn't spend a check.

| Mode | Minutes | Checks | Extra reviewers | Relative cost | Good fit |
|---|---:|---:|---:|---|---|
| Quick | 5 | 2 | 0 | Lowest | Typo, CSS tweak, local formatter |
| Risk | 15 | 4 | 1 | Moderate | Webhook, database write, retry, feature flag |
| Release | 25 | 6 | 1 | Higher | Migration, deployment decision, removed safeguard |
| Deep | 40 | 8 | 2 | Highest | Explicit investigation across components |

- **Quick** checks the change, its callers, and an edge case. It skips the persistent clock and extra reviewers. A documentation-only change can finish without running anything.
- **Risk** follows behavior to a lasting effect. For example, if a delivery times out, could the retry produce a second delivery?
- **Release** checks what happens to existing users, data, older versions, and recovery. A PR being ready to merge alone doesn't warrant this depth.
- **Deep** is an explicit modifier. It gives the applicable review more room to investigate independent paths. It never starts automatically.

A reviewer can escalate when it discovers a more consequential path. A requested mode sets a minimum. Time already spent still counts. All limits are ceilings. A reviewer can finish early and skip optional help.

```text
$hobby-project-review Review my working tree.
$hobby-project-review --mode quick Check the formatter change.
$hobby-project-review --mode risk Review retry handling.
$hobby-project-review --mode release Check this migration before deployment.
$hobby-project-review --deep Trace the failure across both services.
$hobby-project-review --time-budget 8 Review this branch in at most eight minutes.
$hobby-project-review --full Include broader validation within the current budget.
```

`--time-budget` can only lower a ceiling. `--full` trades depth per check for breadth without adding checks or time.

## Keeping AI review costs under control

**Locally**, the agent reads specialist guidance only when relevant, reuses CI from the exact revision, and runs focused checks once. Additional reviewers need a distinct question that could change the decision. The [timer](hobby-project-review/references/modes.md) tracks elapsed time and starts of checks and reviewers. It reserves 15% for reporting. The host agent enforces command timeouts. Quick relies on the agent's timer. Local model calls and billing depend on the host.

**In Actions**, a small Python program classifies paths and patches before contacting a model. It sends a bounded static review in one request. There is no separate classifier call, second reviewer, provider fallback, or automatic model retry. An ineligible or empty review can use zero calls.

| Mode | Diff characters | Output tokens | Maximum requests |
|---|---:|---:|---:|
| Quick | 20,000 | 1,024 | 1 |
| Risk | 60,000 | 2,048 | 1 |
| Release | 100,000 | 4,096 | 1 |
| Deep | 150,000 | 6,144 | 1 |

The lower of the mode and caller limits wins. The caller defaults to **100,000 characters and 4,096 output tokens**. For the full Deep allowance set `review_mode: deep`, `max_diff_chars: 150000`, and `max_output_tokens: 6144`. Choose a model that can fit the input and requested output together.

The diff budget includes patch headers. The request also includes skill instructions, an optional profile, up to 6,000 characters of base-branch guidance, 6,000 characters of nearby source excerpts, and up to 30 completed check results. These count toward input cost. Large patches are prioritized by risk. Omissions prevent a clean verdict.

| Capability | Local agent | GitHub Actions |
|---|---|---|
| Investigation | Read callers and follow questions | Supplied excerpts and patches |
| Testing | Safe focused commands | Existing checks only |
| Timing | Mode budget, agent-enforced | 8-minute analysis job and 3-minute publishing job |
| Model choice | Host configuration | Caller-selected endpoint and model |
| Usage | Host-dependent | Provider-reported tokens in the job summary |

Draft PRs and pushes to an existing PR don't trigger a new review. Manually rerun when a fix is ready. Each eligible rerun can incur another charge. A single request to a routing provider can still involve provider-side routing or retries.

### Understanding API costs

Suppose a model costs **$1 per million input tokens** and **$4 per million output tokens**. These are hypothetical prices.

```text
20,000 input tokens  × $1 / 1,000,000 = $0.020
 2,000 output tokens × $4 / 1,000,000 = $0.008
One review                            = $0.028
100 similar reviews                   = $2.80
```

Open the workflow run's **Summary** to see usage when the provider reports it. Check your provider's bill for reasoning tokens, caching, and actual model prices. Character counts do not map exactly to tokens. Time and output limits cannot guarantee a dollar ceiling. Use provider-side spending limits when you need a hard cap. GitHub runner usage may also incur charges.

## Reading a review

| Verdict | Meaning |
|---|---|
| BLOCK | A demonstrated Critical or High defect should stop the merge |
| FIX RECOMMENDED | A demonstrated Medium defect or a well-supported serious concern has an actionable fix |
| INCOMPLETE | Missing evidence could change the decision |
| CLEAR | No actionable issue found within proportionate coverage |

Critical means catastrophic or irreversible impact. High means a serious reachable defect. Medium means bounded damage worth fixing. Low means safe to defer. Proven requires a direct path or reproduction. Supported identifies a specific missing fact. A stronger demonstrated finding still takes priority if coverage is incomplete.

> **FIX RECOMMENDED** · Risk
>
> **Medium · Proven** — `export.py:41`
>
> When the result is empty, the new early return skips the header. The existing CSV reader rejects the file. Write the header before the row loop.

The reviewer should skip unrelated technical debt, personal style preferences, and suggestions to add infrastructure for hypothetical future scale. No minimum finding count. A clean review is scoped evidence, never a deployment authorization.

## Install locally

Use Git, Bash, and Python 3.10+ on a POSIX system. The local helper and automation use the Python standard library.

```bash
mkdir -p ~/Documents
cd ~/Documents
git clone https://github.com/okrahman/hobby-developer-review-skill.git
cd hobby-developer-review-skill
./scripts/sync-local.sh --dry-run
./scripts/sync-local.sh
```

The script installs independent copies under `~/.codex/skills`, `~/.cline/skills`, and `~/Downloads`. It updates managed files, preserves unrelated notes, and removes only known unchanged legacy references. Review the preview and save any personal edits to managed files before syncing. For one installation, copy the entire [hobby-project-review](hobby-project-review/) folder into just that host's skills directory. Reload the host's skills and ask it to use `hobby-project-review`.

### Maintain your local copy

```bash
cd ~/Documents/hobby-developer-review-skill
git pull --ff-only
./scripts/sync-local.sh --dry-run
./scripts/sync-local.sh
```

Edit the canonical checkout. Run `python3 -m unittest discover -s tests -v`, inspect `git diff`, commit selected changes, and push to a repository you control. Sync again to refresh the installed copies. The local installs do not update automatically.

## Automate PR reviews

1. In each consuming repository, set the Actions secret `REVIEW_API_KEY` and the Actions variable `REVIEW_MODEL` to a model ID supported by your provider. Use a dedicated, spend-limited key.
2. Copy [the complete caller workflow](examples/pr-review.yml) into `.github/workflows/pr-review.yml` on the default branch. Ensure the repository allows the reusable workflow and comment permissions.
3. Open a ready PR from a branch in the same repository, or mark a draft ready. Expect one advisory summary comment. The workflow never approves a PR or merges changes.
4. To refresh the comment after pushing fixes, use **Actions → Review PR → Run workflow** on the default branch and enter the PR number. This resolves the latest head. Reopening and pushing alone do not trigger reviews. The comment identifies the reviewed commit.

The [shared workflow](.github/workflows/review.yml) is invoked through [GitHub reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows). Each project chooses its version. The example uses `@v2.0.0`. For an immutable pin, replace the tag with the full commit SHA returned by `git rev-parse 'v2.0.0^{commit}'` after fetching tags. Review changes before updating the pin. The workflow loads the skill from its own revision.

### Provider settings

The default [OpenRouter endpoint](https://openrouter.ai/docs/api/reference/overview) accepts OpenAI-compatible Chat Completions requests. For another compatible service, change the caller's `with` block. Use a trusted HTTPS base URL and omit the final `/chat/completions`.

```yaml
with:
  pr_number: ${{ inputs.pr_number || github.event.pull_request.number }}
  model: ${{ vars.REVIEW_MODEL }}
  api_base_url: https://openrouter.ai/api/v1
  review_mode: auto
  max_diff_chars: 60000
  max_output_tokens: 2048
```

Use `auto`, `quick`, `risk`, `release`, or `deep`. Classification uses simple path and patch signals. Override the mode upward for a subtle risk. The model must accept `max_tokens` and return a single JSON object as text. The workflow validates findings, calculates the verdict, and posts or updates the bot's comment. Provider errors and malformed reviews produce INCOMPLETE when publication is available.

## Project profiles

A [profile](hobby-project-review/references/profiles/README.md) adds project-specific priorities. For example, [Hermes](hobby-project-review/references/profiles/hermes-leasing-agent-v2.md) focuses on duplicate deliveries, recovery after partial failures, and important screening decisions. The repository name `hermes_leasing_agent_v2` resolves to `hermes-leasing-agent-v2.md`. No profile is required. Keep secrets and private operational details out of public profiles.

## Privacy and troubleshooting

- **What leaves GitHub?** The selected provider receives code patches, limited source context, excerpts of base instructions, check names and results, and review guidance. Filename exclusions and redaction are best effort. Use this only where you may share that content with the provider. Check its data policies first.
- **What runs?** The hosted job reads PR data through the GitHub API. It never runs the proposed project code. The analysis job has read permissions. A separate job has comment permissions and receives no provider key. Treat same-repository workflow contributors as trusted. Fork PRs are skipped.
- **No comment?** Check the event, draft state, repository permissions, model variable, secret availability, and Actions logs. A newer head or base can supersede the result. Run manually for the current revision.
- **Incomplete?** Check for omitted patches, unavailable context, a provider error, invalid output, or a model context limit. For complex changes use an interactive review to inspect the missing evidence.
- **Tests passing?** The workflow samples completed checks on the exact head. It does not wait for CI or treat unrelated successes as proof. Check the repository's own required jobs separately.
