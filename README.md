# Hobby Developer Review Skill

I build and run deployed services as a solo hobby developer. A small change can send a message twice, lose a user's data, or leave a background job quietly failing. I want a second pair of eyes before I ship, and I also want time left to build things.

I wrote this skill around three questions. **What could realistically break? How do we know? What's the smallest safe fix?** A good review can be two sentences long. It should also know when to follow a retry all the way through to a real-world effect.

Use `$hobby-project-review` locally in an agent, or call the shared GitHub Actions workflow to post one advisory review comment on a pull request.

[Modes](#review-modes) · [Costs](#keeping-ai-review-costs-under-control) · [Verdicts](#reading-a-review) · [Installation](#install-locally) · [PR automation](#automate-pr-reviews) · [Context retrieval](#context-retrieval) · [Profiles](#project-profiles) · [Troubleshooting](#privacy-and-troubleshooting)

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

**In Actions**, a small Python program classifies paths and patches before contacting a model. It submits one bounded review to the primary provider. An optional fallback can receive the same evidence once after a confirmed availability failure. Both attempts can incur charges. Polls retrieve a job without submitting a new generation. An ineligible or empty review can use zero calls.

| Mode | Diff characters | Suggested visible tokens | Generations per provider |
|---|---:|---:|---:|
| Quick | 20,000 | 1,000 | 1 |
| Risk | 60,000 | 2,000 | 1 |
| Release | 100,000 | 4,000 | 1 |
| Deep | 150,000 | 6,000 | 1 |

**Migration from v2.1.0.** The skill no longer caps output tokens. Remove the deprecated `max_output_tokens` input. An old nonzero value triggers a warning and is ignored. The provider chooses its native output and reasoning defaults, so a response can cost more or still be truncated. Configure provider-side spending controls before upgrading if you need a financial limit.

In Actions, `adaptive_budgets` defaults to true. The requested depth and risk classification set the minimum. The reviewer measures eligible redacted patches including headers and escalates to the smallest mode that fits, up to Deep. Each retrieved acceptance criterion adds 128 tokens to the prompt suggestion. A 107,851-character diff with ten criteria selects Deep and suggests 7,280 visible tokens. The model can exceed that target to finish complete JSON and preserve important findings. Setting `adaptive_budgets: false` disables size escalation and length suggestions. Interactive review limits stay unchanged.

The default `max_diff_chars` is now 150,000. An explicit lower value still caps submitted evidence, even after escalation. Coverage is the character share of eligible patches selected. Unavailable, sensitive or incomplete patches can leave overall coverage partial even if every eligible character fits.

The diff budget includes patch headers. The request also includes skill instructions, an optional profile, up to 6,000 characters of base-branch guidance, 6,000 characters of nearby source excerpts, and up to 30 completed check results. These count toward input cost. Large patches are prioritized by risk. Omissions prevent a clean verdict.

| Capability | Local agent | GitHub Actions |
|---|---|---|
| Investigation | Read callers and follow questions | Supplied excerpts and patches |
| Testing | Safe focused commands | Existing checks only |
| Timing | Mode budget, agent-enforced | 8 minutes per analysis run and 3 minutes to publish. Webhooks resume in a separate run |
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

Open the workflow run's **Summary** to see usage when the provider reports it. Check your provider's bill for reasoning tokens, caching, and actual model prices. Character counts do not map exactly to tokens. Prompt guidance cannot guarantee a dollar ceiling. Use provider-side spending limits when you need a hard cap. GitHub runner usage may also incur charges.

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

Use Git, Bash, and Python 3.10+ on a POSIX system. The local helper uses the Python standard library.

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

Edit the canonical checkout. The full offline suite requires Python’s `cryptography` package. Run `python3 -m unittest discover -s tests -v`, inspect `git diff`, commit selected changes, and push to a repository you control. Sync again to refresh the installed copies. The local installs do not update automatically.

## Automate PR reviews

1. In each consuming repository, set the Actions secret `REVIEW_API_KEY` and Actions variables `REVIEW_API_BASE_URL` and `REVIEW_MODEL` for your provider. Use a dedicated, spend-limited key.
2. Copy [the complete caller workflow](examples/pr-review.yml) into `.github/workflows/pr-review.yml` on the default branch. Ensure the repository allows the reusable workflow and comment permissions.
3. Open a ready PR from a branch in the same repository, or mark a draft ready. Expect one advisory summary comment. The workflow never approves a PR or merges changes.
4. To refresh the comment after pushing fixes, use **Actions → Review PR → Run workflow** on the default branch and enter the PR number. This resolves the latest head. Reopening and pushing alone do not trigger reviews. The comment identifies the reviewed commit.

The [shared workflow](.github/workflows/review.yml) is invoked through [GitHub reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows). Each project chooses its version. Examples target `@v2.3.0`. Until that tag is published, replace it in every workflow reference with the full reviewed commit SHA. Review changes before updating the pin. The workflow loads the skill from its own revision.

### Preview without inference

Copy an updated caller and use **Actions → Review PR → Run workflow** on the default branch. Enter a PR number and check **Preview review budget only**. Custom callers can pass `budget_preview: true` to the shared workflow. The preview runs the same eligibility checks and evidence selection as a live review. It skips model invocation and publication, leaving any existing comment alone. Runner time and optional evidence services may incur charges. No inference key is needed for preview.

Open the run summary to compare the initial and selected modes, configured and effective diff budgets, full, partial and omitted files, eligible coverage, criteria and response suggestion. Live reviews also show the submitted diff size, duration, status and available token usage, including reasoning tokens when reported.

### Provider settings

**Upgrade from v2.2.0.** The reliability release comes first. To opt into v2.3.0, update the workflow pin and keep your existing synchronous settings. For webhook completion, pin both workflows to the same revision.

Choose one complete caller. Each uses a trusted HTTPS base URL including any version prefix, for example `https://api.openai.com/v1`. Omit the request path. Both endpoints must accept bearer authentication and return one review JSON object as text.

| Caller | Primary | Optional recovery route |
|---|---|---|
| [Basic](examples/pr-review.yml) | Chat Completions | None |
| [Fallback](examples/pr-review-fallback.yml) | Chat Completions | Chat Completions |
| [Polling](examples/pr-review-poll.yml) | Background Responses | None |
| [Webhook](examples/pr-review-webhook.yml) | Background Responses | None |
| [Mixed](examples/pr-review-mixed.yml) | Background Responses | Chat Completions |
| [Dual webhook](examples/pr-review-dual-webhook.yml) | Background Responses | Background Responses |

Existing callers that omit `api_base_url` continue to use `https://openrouter.ai/api/v1`. Set the destination explicitly before adding another provider's key. Upgrading a v2.1 caller requires no new inputs. New templates require the explicit URL variable.

| Input | Fallback equivalent | Behavior |
|---|---|---|
| `api_base_url`, `model` | `fallback_api_base_url`, `fallback_model` | Select each destination and model independently |
| `api_format` | `fallback_api_format` | `chat_completions` (default) or `responses` |
| `background` | `fallback_background` | Default false. True requires Responses |
| `completion_mode` | `fallback_completion_mode` | `poll` (default) or `webhook` for background requests |
| Secret `REVIEW_API_KEY` | Secret `FALLBACK_REVIEW_API_KEY` | Separate credentials, never inherited |

To enable fallback supply all three of `FALLBACK_REVIEW_API_BASE_URL`, `FALLBACK_REVIEW_MODEL` and the fallback secret in a fallback template. Only enable it when the second provider may receive the entire original prompt, including optional private tickets. DNS failure, connection refusal, submission HTTP 429 or a failed Responses job reporting `server_error` or `rate_limit_exceeded` can trigger one fallback. Ambiguous submissions (including timeouts and gateway errors), authentication failures, refusals and invalid output produce INCOMPLETE when publication is available.

Synchronous calls need no receiver. [Background Responses](https://developers.openai.com/api/docs/guides/background) can temporarily store data. Polling keeps the runner active with delays up to 15 seconds and requests cancellation near its deadline. For deferred completion follow the [Cloud Run integration guide](docs/cloud-run.md). Either role can use webhooks. Only queued or running jobs configured for webhook completion contact the receiver.

Use `auto`, `quick`, `risk`, `release` or `deep` for `review_mode`. Both attempts use the same mode, evidence and prompt guidance. Both providers choose their own generation limits and reasoning defaults.

## Context retrieval

**New in v2.1.0.** Each option is off by default. The local agent can follow a caller or run a targeted test interactively. The workflow collects a limited snapshot before the first generation. It cannot ask for another file later.

| Copy one complete caller example | What it adds to the usual diff, head checks, nearby code, and base guidance |
|---|---|
| [Basic](examples/pr-review.yml) | No additional sources |
| [GitHub](examples/pr-review-github.yml) | Same-repository issues and related code |
| [GitHub + Linear](examples/pr-review-linear.yml) | Both issue sources and related code |

### Upgrade from v2.0.0

In the **calling** repository, change the reference to `okrahman/hobby-developer-review-skill/.github/workflows/review.yml@v2.3.0`. Add `issues: read` alongside `contents: read`, `checks: read`, and `pull-requests: write`. The shared analysis job requests this permission even with lookup off. Callers pinned to v2.0.0 are unchanged. Add the desired settings to the existing job.

```yaml
with:
  pr_number: ${{ inputs.pr_number || github.event.pull_request.number }}
  model: ${{ vars.REVIEW_MODEL }}
  github_issues_enabled: true
  linear_enabled: true
  linear_team_keys: "HER,APP"
  expanded_context: true
secrets:
  REVIEW_API_KEY: ${{ secrets.REVIEW_API_KEY }}
  LINEAR_API_KEY: ${{ secrets.LINEAR_API_KEY }}
```

- **GitHub Issues** uses the caller's built-in token. [Link an issue](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue) in the sidebar, or include `Fixes #42`, `#42`, or a same-repository issue URL in the PR title or body. The reviewer checks up to 20 native closing links. Other repositories and PR records are excluded.
- **Linear** requires a [personal API key](https://linear.app/docs/api-and-webhooks) restricted to Read and the relevant teams. Save it as the caller's `LINEAR_API_KEY` secret. Replace the team keys with your comma-separated allowlist. A branch like `feature/her-42-retry`, an ID in the PR title or body, or a Linear issue URL can select a ticket. Only matching IDs are queried at Linear's API. There are no issue writes, attachment downloads, or ticket comment lookups.
- **Expanded code** uses one bounded head tree and targeted file reads to find likely callers, imports, tests, and README or runbook excerpts. Dynamic registrations, large trees, and unrelated filenames can hide consumers. Base-branch AGENTS.md remains the source of project guidance.

### How to write reviewable requirements

Use a Markdown checklist or a list under **Acceptance criteria**, **Requirements**, or **Definition of done**. Ordinary prose supplies background. It never creates new criteria.

```markdown
## Acceptance criteria
- Keep the header for an empty export.
- Preserve date formatting.
```

A review might include these rows.

> **GitHub issue #42**
>
> | Acceptance criterion | Assessment | Evidence |
> |---|---|---|
> | Keep the header for an empty export. | Satisfied | export.py:41 |
> | Preserve date formatting. | Partially satisfied | tests/test_export.py:28 |
>
> **Linear ticket 1**
>
> | Acceptance criterion | Assessment | Evidence |
> |---|---|---|
> | Criterion 1 | Missing | export.py:44 |
> | Criterion 2 | Unverified | — |

Satisfied, partial, and missing assessments require an added line or a line in a supplied related code or test excerpt. Missing or invalid evidence in a completed review yields Unverified. When no usable model review was returned, criteria are marked Not assessed. The host checks the location. A human should still confirm the interpretation. Criteria needing follow-up prevent CLEAR. Demonstrated findings take precedence. An unavailable optional lookup alone is a context note. A material gap warrants INCOMPLETE.

**Private input.** The configured model provider receives selected titles, descriptions, requirements, and extra source excerpts. Enable this only where sharing that data is appropriate. Redaction is best effort. A PR author can select any allowed ticket by referencing its ID. Use narrowly scoped keys. Linear criteria are numbered in source order. When Linear data reaches the model, public findings use fixed categories and checked code locations in place of free-form model text. The Actions summary reports counts and limits without private text. Review locally for detailed follow-up.

### Additional context budgets

| Mode | Total tickets | Ticket characters | Extra code and doc characters | Extra file reads |
|---|---:|---:|---:|---:|
| Quick | 1 | 2,000 | 4,000 | 2 |
| Risk | 2 | 5,000 | 12,000 | 5 |
| Release | 3 | 10,000 | 24,000 | 8 |
| Deep | 5 | 15,000 | 40,000 | 12 |

Ticket sources alternate when both qualify. Explicit GitHub references lead. With one slot, an explicit Linear reference outranks a native-only link. Selected tickets split the text budget and contribute up to 12 explicit criteria each. Unavailable or shortened evidence is flagged. Extra file reads include unsuccessful candidates.

At a hypothetical $1 per million input tokens and four characters per token, using all 17,000 supplementary characters in Risk adds about $0.00425 before prompt overhead. The fallback receives the same response length suggestion. Check the job summary for actual usage when available.


## Project profiles

A [profile](hobby-project-review/references/profiles/README.md) adds project-specific priorities. For example, [Hermes](hobby-project-review/references/profiles/hermes-leasing-agent-v2.md) focuses on duplicate deliveries, recovery after partial failures, and important screening decisions. The repository name `hermes_leasing_agent_v2` resolves to `hermes-leasing-agent-v2.md`. No profile is required. Keep secrets and private operational details out of public profiles.

## Privacy and troubleshooting

INCOMPLETE reviews raise an Actions warning while the workflow stays advisory. The reviewer reports fixed categories without logging raw provider errors. A partial diff or unsupported criterion can also cause INCOMPLETE after a successful response.

| Category | What to check |
|---|---|
| `AUTHENTICATION_FAILED`, `CONFIGURATION_ERROR` | Check credentials, endpoint, model and workflow inputs. |
| `RATE_LIMITED`, `PROVIDER_UNAVAILABLE`, `REQUEST_TIMEOUT` | Check provider availability and quota. Verify an uncertain request before manually rerunning. |
| `OUTPUT_TOKEN_LIMIT`, `CONTEXT_LIMIT` | The provider explicitly reported truncation or a context limit. Reduce input or choose a model with more capacity. |
| `MODEL_REFUSAL`, `MISSING_RESPONSE`, `INVALID_JSON`, `INVALID_REVIEW_SCHEMA` | Check the provider response format and model compatibility. |
| `OVERSIZED_REVIEW`, `NO_USABLE_PATCH` | Check publication size or patch availability. Consider a focused local review. |
| `UNKNOWN_ERROR` | Inspect the summary and provider dashboard. The reviewer could not identify a specific cause. |


- **What leaves GitHub?** The selected provider receives code patches, limited source context, excerpts of base instructions, check names and results, and review guidance. Filename exclusions and redaction are best effort. Use this only where you may share that content with the provider. Check its data policies first.
- **What runs?** The hosted job reads PR data through the GitHub API. It never runs the proposed project code. The analysis job has read permissions. A separate job has comment permissions and receives no provider key. Treat same-repository workflow contributors as trusted. Fork PRs are skipped.
- **No comment?** Check the event, draft state, repository permissions, model variable, secret availability, and Actions logs. A newer head or base can supersede the result. Run manually for the current revision.
- **Incomplete?** Check for omitted patches, unavailable context, a provider error, invalid output, or a model context limit. For complex changes use an interactive review to inspect the missing evidence.
- **Tests passing?** The workflow samples completed checks on the exact head. It does not wait for CI or treat unrelated successes as proof. Check the repository's own required jobs separately.
