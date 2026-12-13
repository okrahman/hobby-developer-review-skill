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

**In Actions**, a small Python program classifies paths and patches before contacting a model. It sends a bounded static review in one request. There is no separate classifier call, second reviewer, provider fallback, or automatic model retry. An ineligible or empty review can use zero calls.

| Mode | Diff characters | Suggested visible tokens | Maximum requests |
|---|---:|---:|---:|
| Quick | 20,000 | 1,000 | 1 |
| Risk | 60,000 | 2,000 | 1 |
| Release | 100,000 | 4,000 | 1 |
| Deep | 150,000 | 6,000 | 1 |

**Migration from v2.1.0.** Omit `max_output_tokens` or set it to zero to use the provider default. Earlier releases applied a mode-specific ceiling even when callers omitted this setting. To keep an explicit cap, pass a positive integer such as `max_output_tokens: 4096`. The requested value is sent unchanged, even when it exceeds the mode's suggested length. Review your limit before upgrading because the previous mode ceiling may have been lower.

The reviewer sends `max_completion_tokens` to `api.openai.com` and `max_tokens` to other compatible endpoints. Confirm that your model supports the corresponding field. A tight cap may leave too little room for reasoning and a complete JSON response. The reviewer reports truncation or rejection and never retries without the cap. A token cap does not guarantee a dollar ceiling. Configure provider-side spending controls for that.

In Actions, `adaptive_budgets` defaults to true. The requested depth and risk classification set the minimum. The reviewer measures eligible redacted patches including headers and escalates to the smallest mode that fits, up to Deep. Each retrieved acceptance criterion adds 128 tokens to the prompt suggestion. A 107,851-character diff with ten criteria selects Deep and suggests 7,280 visible tokens. The prompt target is limited to any explicit output cap. Without a cap the model can exceed the target to finish complete JSON and preserve important findings. Setting `adaptive_budgets: false` disables size escalation and length suggestions. Interactive review limits stay unchanged.

The default `max_diff_chars` is now 150,000. An explicit lower value still caps submitted evidence, even after escalation. Coverage is the character share of eligible patches selected. Unavailable, sensitive or incomplete patches can leave overall coverage partial even if every eligible character fits.

The selector visits files in risk order. A complete patch that no longer fits leaves room for smaller patches. For a file larger than the whole budget, the selector can keep complete hunks, preserving original citation lines. The report separates GitHub patch gaps from character and input-budget exclusions. It lists up to 12 non-sensitive exclusions and counts sensitive omissions without naming them.

**Optional input budgeting in v2.2.0.** Set `max_input_tokens` to a positive integer for a local estimate. Zero (default) keeps character-only selection. The reviewer does no model lookup. Choose values for your model and account. For example, use these inputs under the reusable workflow's `with` block if the provider has confirmed a 128,000-token window.

```yaml
max_input_tokens: 80000
context_window_tokens: 128000
reserved_output_tokens: 8192
```

The effective input target is 90% of the smaller of the configured maximum and the context window minus the output reserve. This example allows 72,000 estimated input tokens. Omit the window (default zero) to apply the margin to the maximum alone. For a declared window, the reviewer sets aside the larger of `reserved_output_tokens` (default 8,192) and the explicit output cap. The reserve alone places no limit on the response. A positive window requires a positive input maximum and must exceed both output settings.

The estimate divides the combined UTF-8 byte length of the instructions and serialized user evidence by three and rounds up. Actual tokenization, message framing and cost vary by provider. The margin cannot guarantee that the request fits. Set spending limits with your provider. Both character ceilings and any configured input budget apply even with automatic escalation disabled. Optional excerpts and ticket descriptions yield before patches. Explicit acceptance criteria and sampled checks stay in the request. If the required evidence and a complete hunk cannot fit, the reviewer skips inference and reports the problem.

The diff budget includes patch headers. The request also includes skill instructions, an optional profile, up to 6,000 characters of base-branch guidance, 6,000 characters of nearby source excerpts, and up to 30 head check runs, including pending checks. These count toward input cost. Large patches are prioritized by risk. Omissions prevent a clean verdict.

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

### Reading CI status

Check names, outcomes and validated GitHub run links refer to the check's associated head SHA. The reviewer can show up to five common test commands found in supplied workflow patches or excerpts. These are configuration evidence only. A passing check alone cannot confirm the checkout revision, individual test cases or commands executed. Review does not fetch raw job logs.

The comment and model use the same snapshot of up to 30 checks on the reviewed head SHA. The first 100 GitHub check runs are inspected. The report marks a truncated sample if additional pages or matches remain. A failed lookup is shown as unavailable. An empty result means no matching checks were found.

> **CI status** · 27 sampled head checks
> - Passed: 3
> - Failed: 0
> - Skipped: 22
> - Cancelled: 1
> - Pending: 1

Neutral, timed out, action required, stale, startup failure and unrecognized results are counted separately when present. A queued or running check counts as pending. The reviewer does not wait for checks or automatically change the verdict based on these counts.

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

Edit the canonical checkout. The full offline suite uses PyYAML (Ubuntu package `python3-yaml`). Run `python3 -m unittest discover -s tests -v`, inspect `git diff`, commit selected changes, and push to a repository you control. Sync again to refresh the installed copies. The local installs do not update automatically.

## Automate PR reviews

1. In each consuming repository, set the Actions secret `REVIEW_API_KEY` and the Actions variable `REVIEW_MODEL` to a model ID supported by your provider. Use a dedicated, spend-limited key.
2. Copy [the complete caller workflow](examples/pr-review.yml) into `.github/workflows/pr-review.yml` on the default branch. Ensure the repository allows the reusable workflow and comment permissions.
3. Open a ready PR from a branch in the same repository, or mark a draft ready. Expect one advisory summary comment. The workflow never approves a PR or merges changes.
4. To refresh the comment after pushing fixes, use **Actions → Review PR → Run workflow** on the default branch and enter the PR number. This resolves the latest head. Reopening and pushing alone do not trigger reviews. The comment identifies the reviewed commit.

The [shared workflow](.github/workflows/review.yml) is invoked through [GitHub reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows). Each project chooses its version. The examples target `@v2.2.0`. Before release, replace the tag with the full SHA of the reviewed implementation. For an immutable pin, replace the tag with the full commit SHA returned by `git rev-parse 'v2.2.0^{commit}'` after fetching tags. Review changes before updating the pin. The workflow loads the skill from its own revision.

### Reruns and restricted callers

In v2.2.0, automatic first attempts for the same PR and caller workflow ref can cancel superseded work. When migrating existing callers, include `github.workflow_ref` alongside the PR number in the automatic group. This separates workflows with identical display names and prevents a restricted caller from canceling a different review before its actor check runs. Manual dispatches and reruns use distinct run and attempt IDs. If you have your own PR-number concurrency group, copy the caller pattern from [the basic example](examples/pr-review.yml) or remove the outer group. The caller and reusable workflow need distinct group prefixes. The publisher [queues writes per PR](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) and verifies the live PR head and base before posting. For the same caller and commit pair, a completed review from a higher-numbered run takes precedence.

A failure to obtain or render a review cannot displace a completed assessment of the same head and base, even across callers. The failed run still reports its diagnostic in Actions. If no completed assessment exists for those commits, the bot can post a failure message. A completed review can replace that message even when it started earlier. An assessment that returns `INCOMPLETE` because of coverage gaps counts as completed.

The [restricted example](examples/pr-review-restricted.yml) requires the repository variable `REVIEW_ALLOWED_ACTORS` to be a JSON array of GitHub logins such as `["maintainer","release-bot[bot]"]`. It checks the original actor, the rerun actor and, for automatic reviews, the PR author. An authorized manual dispatch can review another author's eligible PR from the default branch. An empty list disables this caller. The other examples omit this restriction.

Treat the actor check as a scheduling rule. Contributors with write access may change PR workflows. [GitHub's secure use guidance](https://docs.github.com/en/actions/reference/security/secure-use) explains repository-secret access. Restrict write access, pin the trusted reusable workflow to a reviewed full SHA, pass only named secrets and use dedicated limited credentials. If writers are untrusted, keep privileged jobs in a trusted default-branch workflow and use protected environments with required reviewers for jobs that consume environment secrets. The supplied reusable workflow accepts repository secrets directly and does not itself enforce environment approval. Analyze PR data without executing proposed code. Keep comment writes in the separate publishing job.

### Stable advisory releases

The `@advisory-stable` tag moves to the latest published GitHub Release, excluding drafts and prereleases. Callers that use it adopt those releases automatically. To operate the [tag updater](.github/workflows/advisory-stable-release.yml), install a dedicated GitHub App on this repository with **Contents** and **Workflows** write permissions. Set the `ADVISORY_STABLE_APP_ID` Actions variable and the `ADVISORY_STABLE_APP_PRIVATE_KEY` Actions secret here. The consuming repositories only need their usual review credentials.

The updater requires an immutable release before it creates or advances `advisory-stable`. The published v2.1.0 release can stay on its current commit. To protect release tags in GitHub:

1. Enable **Release immutability** in the repository settings before publishing the next release. GitHub applies this setting to future releases. [GitHub setup instructions](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/establish-provenance-and-integrity/prevent-release-changes)
2. Create an active tag ruleset matching exactly `refs/tags/v2.1.0`. Select **Restrict updates** and **Restrict deletions** with an empty bypass list. The separate `advisory-stable` tag needs to move when a new immutable release is published.

### Preview without inference

Copy an updated caller and use **Actions → Review PR → Run workflow** on the default branch. Enter a PR number and check **Preview review budget only**. Custom callers can pass `budget_preview: true` to the shared workflow. The preview runs the same eligibility checks and evidence selection as a live review. It skips model invocation and publication, leaving any existing comment alone. Runner time and optional evidence services may incur charges. No inference key is needed for preview.

Preview and live review use the same selection and estimation logic. Open the run summary to compare the initial and selected modes, configured and effective diff budgets, full, partial and omitted files, eligible coverage, criteria and response suggestion. Live reviews also show the submitted diff size, duration, status and available token usage, including reasoning tokens when reported.

### Provider settings

The default [OpenRouter endpoint](https://openrouter.ai/docs/api/reference/overview) accepts OpenAI-compatible Chat Completions requests. For another compatible service, change the caller's `with` block. Use a trusted HTTPS base URL and omit the final `/chat/completions`.

```yaml
with:
  pr_number: ${{ inputs.pr_number || github.event.pull_request.number }}
  model: ${{ vars.REVIEW_MODEL }}
  api_base_url: https://openrouter.ai/api/v1
  review_mode: auto
  adaptive_budgets: true
  max_diff_chars: 150000
  max_output_tokens: 0
  budget_preview: false
```

Use `auto`, `quick`, `risk`, `release`, or `deep`. Classification uses simple path and patch signals. Override the mode upward for a subtle risk. Set the model with the caller's `REVIEW_MODEL` variable. The workflow leaves reasoning effort at the provider default. Review depth is independent of that setting. The model must return a single JSON object as text.

For a direct OpenAI API key, set `api_base_url: https://api.openai.com/v1` **before** configuring the key, and use an OpenAI Chat Completions model ID as `REVIEW_MODEL`. Otherwise the default destination is OpenRouter. The workflow validates findings, calculates the verdict, and posts or updates the bot's comment. Provider errors and malformed responses produce an INCOMPLETE diagnostic when there is no completed review for those commits.

## Context retrieval

**New in v2.1.0.** Each option is off by default. The local agent can follow a caller or run a targeted test interactively. The workflow collects a limited snapshot before its single model request. It cannot ask for another file later.

| Copy one complete caller example | What it adds to the usual diff, head checks, nearby code, and base guidance |
|---|---|
| [Basic](examples/pr-review.yml) | No additional sources |
| [GitHub](examples/pr-review-github.yml) | Same-repository issues and related code |
| [GitHub + Linear](examples/pr-review-linear.yml) | Both issue sources and related code |

### Reusable workflow evidence in v2.2.0

With `expanded_context: true`, changed GitHub Actions workflows are read from the reviewed head. Direct job-level `uses` calls to local workflows resolve at that SHA. External reads are off by default. To allow specific public repositories, add the following to your caller.

```yaml
with:
  expanded_context: true
  workflow_repository_allowlist: okrahman/hobby-developer-review-skill
```

The input accepts comma-separated exact `owner/repo` names. External references must end in a 40-character commit SHA. Tags and branches are excluded even for listed repositories. External file reads use the public GitHub API without credentials or redirects. Private and rate-limited requests can appear as unavailable. No recursive calls, step actions or workflow code are executed.

Caller and target reads share the extra file budget below, including failed reads. Workflow excerpts take priority over other related files, use at most 8,000 serialized characters each, and go through the same redaction as code. Before taking an excerpt, the reviewer uses PyYAML source positions to mask sensitive YAML values, including multiline quotes, nested values and block scalars. If parsing or safe span mapping fails, it omits the excerpt and reports a context limitation. A missing optional excerpt alone does not change the verdict. The comment counts retrieved workflows and identifies omissions or truncation. An excerpt supplies context only. Findings still need verifiable locations in the PR.

### Upgrade from v2.0.0

In the **calling** repository, change the reference to `okrahman/hobby-developer-review-skill/.github/workflows/review.yml@v2.2.0`. Add `issues: read` alongside `contents: read`, `checks: read`, and `pull-requests: write`. The shared analysis job requests this permission even with lookup off. Callers pinned to v2.0.0 are unchanged. Add the desired settings to the existing job.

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

### YAML patches and coverage

For a YAML diff with gaps before or between hunks, the reviewer can read the changed file at the exact PR head to reconstruct the two sides locally. This uses up to 12 distinct changed-file reads per analysis, including failed reads, independent of the optional related-file budget. Preview uses the same path. No unchanged lines from these snapshots are added to the patch. Token-budget reselection reuses the snapshots. If the reviewer cannot verify the redaction boundaries, it withholds the patch and records a coverage gap. A gap prevents `CLEAR`.

The Actions summary counts masked diff rows and uncertain patches. Comment-only labels do not start multiline masking. Actual sensitive values in comments still receive text filtering. Redaction remains best effort.

### Additional context budgets

| Mode | Total tickets | Ticket characters | Extra code, workflow and doc characters | Extra file reads |
|---|---:|---:|---:|---:|
| Quick | 1 | 2,000 | 4,000 | 2 |
| Risk | 2 | 5,000 | 12,000 | 5 |
| Release | 3 | 10,000 | 24,000 | 8 |
| Deep | 5 | 15,000 | 40,000 | 12 |

Ticket sources alternate when both qualify. Explicit GitHub references lead. With one slot, an explicit Linear reference outranks a native-only link. Selected tickets split the text budget and contribute up to 12 explicit criteria each. Unavailable or shortened evidence is flagged. Extra file reads include unsuccessful candidates.

At a hypothetical $1 per million input tokens and four characters per token, using all 17,000 supplementary characters in Risk adds about $0.00425 before prompt overhead. The reviewer still submits at most one generation. Check the job summary for actual usage when available.


## Project profiles

A [profile](hobby-project-review/references/profiles/README.md) adds project-specific priorities. For example, [Hermes](hobby-project-review/references/profiles/hermes-leasing-agent-v2.md) focuses on duplicate deliveries, recovery after partial failures, and important screening decisions. The repository name `hermes_leasing_agent_v2` resolves to `hermes-leasing-agent-v2.md`. No profile is required. Keep secrets and private operational details out of public profiles.

## Privacy and troubleshooting

INCOMPLETE reviews raise an Actions warning while the workflow stays advisory. The reviewer reports fixed categories without logging raw provider errors. A partial diff or unsupported criterion can also cause INCOMPLETE after a successful response.

| Category | What to check |
|---|---|
| `AUTHENTICATION_FAILED`, `CONFIGURATION_ERROR` | Check credentials, endpoint, model and workflow inputs. |
| `RATE_LIMITED`, `PROVIDER_UNAVAILABLE`, `REQUEST_TIMEOUT` | Check provider availability and quota. Verify an uncertain request before manually rerunning. |
| `INPUT_BUDGET_TOO_SMALL` | Increase the estimated input budget or confirm the model window and output reserve. Use preview before requesting another review. |
| `OUTPUT_TOKEN_LIMIT`, `CONTEXT_LIMIT` | The provider explicitly reported truncation or a context limit. Reduce input or choose a model with more capacity. |
| `MODEL_REFUSAL`, `MISSING_RESPONSE`, `INVALID_JSON`, `INVALID_REVIEW_SCHEMA` | Check the provider response format and model compatibility. |
| `OVERSIZED_REVIEW`, `NO_USABLE_PATCH` | Check publication size or patch availability. Consider a focused local review. |
| `UNKNOWN_ERROR` | Inspect the summary and provider dashboard. The reviewer could not identify a specific cause. |


- **What leaves GitHub?** The selected provider receives code patches, limited source context, excerpts of base instructions, check names and results, and review guidance. Filename exclusions and redaction are best effort. Use this only where you may share that content with the provider. Check its data policies first.
- **What runs?** The hosted job reads PR data through the GitHub API. It never runs the proposed project code. The analysis job has read permissions. A separate job has comment permissions and receives no provider key. Treat same-repository workflow contributors as trusted. Fork PRs are skipped.
- **No comment?** Check the event, draft state, repository permissions, model variable, secret availability, and Actions logs. A newer head or base can supersede the result. Run manually for the current revision.
- **Incomplete?** Check for omitted patches, unavailable context, a provider error, invalid output, or a model context limit. For complex changes use an interactive review to inspect the missing evidence.
- **Tests passing?** The workflow samples checks on the exact head, including queued and running jobs. It does not wait for CI or treat unrelated successes as proof. Check the repository's own required jobs separately.
