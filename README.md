# Hobby Developer Review Skill

I build and run deployed services as a solo hobby developer. A small change can send a message twice, lose a user's data, or leave a background job quietly failing. I want a second pair of eyes before I ship, and I also want time left to build things.

I wrote this skill around three questions. **What could realistically break? How do we know? What's the smallest safe fix?** A good review can be two sentences long. It should also know when to follow a retry all the way through to a real-world effect.

Use `$hobby-project-review` locally in an agent, or call the shared GitHub Actions workflow to post one advisory review comment on a pull request.

[Modes](#review-modes) · [Costs](#keeping-ai-review-costs-under-control) · [Verdicts](#reading-a-review) · [Installation](#install-locally) · [PR automation](#automate-pr-reviews) · [Context retrieval](#context-retrieval) · [Profiles](#project-profiles) · [Troubleshooting](#privacy-and-troubleshooting)

## Review modes

### Interactive reviews

Use `$hobby-project-review` for a local investigation. Pick a mode by what could go wrong. The reviewer can finish as soon as it has enough evidence.

| Mode | Maximum minutes | Checks | Extra reviewers | Good fit |
|---|---:|---:|---:|---|
| Quick | 2 | 2 | 0 | Documentation, styling, simple fixes and isolated refactors |
| Risk | 5 | 4 | 1 | Authentication, persistence, retries, external writes and concurrency |
| Release | 10 | 6 | 1 | Deployment decisions, migrations, compatibility and irreversible effects |
| Deep | 15 | 8 | 2 | Explicit investigation across components or independent failure paths |

These are ceilings. A documentation fix might need no validation commands. Reading files and inspecting the diff cost no checks. Reuse relevant CI for the exact revision, then spend checks on the most consequential uncertainties. Ask another reviewer only when a separate question could change the verdict.

```text
$hobby-project-review Review my working tree.
$hobby-project-review --mode quick Check this formatter change.
$hobby-project-review --mode risk --time-budget 3 Review retry handling in three minutes.
$hobby-project-review --mode release Check this migration before deployment.
$hobby-project-review --deep Trace duplicate deliveries across both services.
```

A requested mode sets a minimum depth. The agent can escalate to Risk or Release as it discovers consequences. **Local Deep requires an explicit request.** Escalation carries forward elapsed time and used checks. `--time-budget` can shorten a review. `--full` broadens validation within the same limits.

Reserve the final 15% for reporting, including any material gaps. Quick uses the agent’s timer. The [review clock](hobby-project-review/references/modes.md) tracks time and allowances for other modes. The host enforces command timeouts and determines local billing.

### Automated GitHub Actions reviews

The [shared workflow](.github/workflows/review.yml) defaults to **Deep review in three sequential model requests** and publishes one advisory comment. It never executes proposed code or retries inference.

1. Review the selected evidence, requirements and caller behavior.
2. Look independently for bugs and failure paths using the same evidence. This request cannot see the first response.
3. Verify the two sets of candidate findings against the evidence, remove duplicates and return a final assessment. The host checks citations and computes the verdict.

**Upgrade impact.** Existing callers adopting this revision can pay for three requests and send more related context in Deep mode. To keep single-pass reviews with automatic depth while following `@advisory-stable`, pin `@v2.3.0` before the tag advances. Then switch to the new revision and set both `review_turns: 1` and `review_mode: auto` in the same change. Older revisions do not accept `review_turns`. Mode and request count are independent.

| Mode | Mode-specific diff allowance | Suggested visible tokens per pass | Maximum inference requests |
|---|---|---:|---:|
| Quick | Unlimited | 1,000 | 3 |
| Risk | Unlimited | 2,000 | 3 |
| Release | Unlimited | 4,000 | 3 |
| Deep | Unlimited | 6,000 | 3 |

With `auto` the host chooses a minimum mode from changed paths and patch content. A higher Risk or Release recommendation needs a valid changed-line citation and explanation. Diff size never sets depth.

**Target branch.** The hosted reviewer resolves the PR’s target branch directly and checks it again before each paid request and publication. If GitHub reports an older PR base, the reviewer compares the live target commit with the PR head and reads base guidance from that target commit. The normal paginated PR file list remains available when the base matches. [GitHub limits comparisons to 300 files](https://docs.github.com/en/rest/commits/commits#compare-two-commits). At that limit the reviewer reports `INCOMPLETE` without inference because the file list may be truncated. This applies automatically to callers following `@advisory-stable` once the release reaches that tag.

**Timing and failures.** All passes share a 600-second deadline by default. Analysis and publication jobs retain separate 25-minute and three-minute limits. Before each paid request, the reviewer checks that the PR is still open, ready and on the same head and base. A change or an unavailable freshness check stops the review without publishing. A model error stops the sequence. Partial reviews are never published. The usual incomplete diagnostic cannot replace a completed review of the same commits. Each eligible rerun can incur another charge.

## Keeping AI review costs under control

Start with [budget preview](#preview-without-inference) to see which changes fit. For a hard spending limit, configure controls at your provider. Check actual usage in the Actions summary and your provider’s billing dashboard.

| Workflow input | Default | What it controls |
|---|---:|---|
| `review_turns` | `3` | Three passes or a single pass (`1`) |
| `review_mode` | `deep` | Minimum review depth or `auto` |
| `allow_private_prose` | `true` | Publish finding explanations even when they may reveal Linear context to PR readers |
| `expanded_context` | `true` | Include selected related source, test, documentation and workflow excerpts |
| `adaptive_budgets` | `true` | Suggested response length |
| `max_diff_chars` | `0` | Optional redacted diff ceiling including headers. Zero removes this limit |
| `max_input_tokens` | `0` | A positive value enables estimation for the full input |
| `context_window_tokens` | `0` | Optional model capacity supplied by the caller |
| `reserved_output_tokens` | `8192` | Response space within a declared context window |
| `max_output_tokens` | `0` | A positive value requests a provider-enforced output cap |
| `model_timeout_seconds` | `600` | Shared model deadline, 1–1,200 seconds |
| `budget_preview` | `false` | When enabled, skip inference and comment publication |

### Three caller configurations

Use one of these snippets inside the review job’s `with` block. Keep the caller’s existing model, endpoint, PR number and secrets. To preserve the manual preview checkbox in the [example caller](examples/pr-review.yml), leave its `budget_preview` expression in place for live configurations.

**Default** — adapt to the diff and use the provider’s output default.

```yaml
adaptive_budgets: true
max_output_tokens: 0
```

**Cost-conscious** — estimate total input and request an explicit output cap. Adjust these example values to your model.

```yaml
max_input_tokens: 40000
max_output_tokens: 4096
```

**Preview** — inspect the same limits with zero inference requests. Runner time and enabled evidence services may still incur charges.

```yaml
max_input_tokens: 40000
max_output_tokens: 4096
budget_preview: true
```

### How the budgets interact

- **Diff selection.** Core instructions and the response contract come first, followed by the full eligible diff. Remaining space goes to explicit criteria, repository guidance, related code and tests, CI evidence, then docs and background. Omitted criteria stay Unverified. The comment still shows sampled checks separately. Under a real limit, the reviewer prioritizes consequential patches, complete hunks and line-aligned excerpts. Material omissions prevent CLEAR even at 100% eligible coverage.
- **Recovery.** Missing or truncated regular text patches can be reconstructed from merge-base and exact head blobs. The reviewer checks changed-line counts and applies the same redaction rules. Recovery allows 20 blob reads, 1 MiB each, 10 MiB total, and 60 seconds. Unsupported files or failed reconstruction leave visible gaps.
- **Input estimate.** Divide serialized UTF-8 message bytes by three and round up. The reviewer reserves the larger of the output reserve and output cap within the context window, then uses 90% of the smallest applicable input constraint. A window can be supplied independently. Estimates can differ from provider tokenization.
- **Model capacity.** Direct OpenAI `gpt-6.2-sol` uses a verified 1,050,000-token window and 922,000 input maximum. Other endpoints and models use caller settings. Without known capacity the reviewer warns and attempts the full eligible diff subject to explicit limits.
- **Response guidance.** Adaptive guidance adds 128 suggested tokens per criterion, up to an explicit output cap. Disabling guidance leaves capacity and review depth unchanged.

### Migration from v2.1.0

Earlier releases applied mode-specific output ceilings. In v2.2.0, a missing or zero `max_output_tokens` uses the provider default. A positive integer passes through unchanged, even if the previous mode ceiling was lower. The default diff ceiling rises from 100,000 to 150,000 characters. Review both settings before upgrading.

The reviewer sends `max_completion_tokens` to `api.openai.com` and `max_tokens` to other compatible endpoints. Confirm support for the selected model. A tight cap can truncate a response before the model finishes its JSON. A rejected or truncated request never triggers an uncapped retry.

### Understanding API costs

Each request uses the same instructions and evidence prefix. Only the last message changes. The reviewer reserves up to 12,000 serialized bytes per candidate list, each at most 1/16 of a configured effective input budget in bytes. If that reserve prevents a usable patch from fitting, the reviewer fits the patch first and splits the remaining space equally between the two lists. It prioritizes Proven Critical and Proven High findings, then orders the rest by severity and confidence. It skips individual candidates that exceed the remaining space or the 1,500-character limit for any explanation, impact or fix. Dropped candidates and earlier material gaps prevent CLEAR.

Input and output limits apply per request. Preview estimates all passes at the reserved input size. Three-pass reviews using `gpt-6.2-sol` directly through OpenAI place an explicit cache breakpoint at the end of the shared PR evidence, before the task for each pass. Cache reuse depends on the model and routing. [OpenAI caching](https://developers.openai.com/api/docs/guides/prompt-caching) · [OpenRouter caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching)

The **Total** line sums input tokens, cache reads, cache writes, output tokens and estimated cost across all three passes. Cache reads and writes are included in input tokens. Each pass is priced separately before rounding the total. Missing usage or cache counts appear as unavailable. When only cache counts are missing, affected estimates state that they assume zero for the missing counts.

Live reviews estimate standard USD costs from returned token counts. Preview projects uncached input and an illustrative response without calling the model. The [OpenAI Sol rates](https://developers.openai.com/api/docs/models/gpt-6.2-sol) verified December 14, 2026 are $2 input, $0.10 cached input, $2.50 for 30-minute cache writes and $10 output per million tokens. Above 272,000 input tokens, double input and cache rates and multiply output by 1.5 for the full request. Reasoning tokens already included in output count once.

PR comments show standard estimates only. Actions summaries include the verification date and available OpenRouter USD credit charges. Anyone with Actions access can see those summaries. Unknown usage or pricing is unavailable. A timeout can still incur charges. Discounts, retention, service tiers and routing can change the actual bill.

At **illustrative** prices of $1 per million input tokens and $4 per million output tokens, 20,000 input tokens cost $0.020 and 2,000 output tokens cost $0.008. That totals **$0.028 per review** or **$2.80 for 100 similar reviews**. Reasoning, caching, provider routing and runner charges can change the actual bill.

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

Check names, outcomes and validated GitHub run links refer to the check's associated head SHA. The reviewer can show up to five simple test commands from verified `jobs.*.steps[*].run` values in complete, redacted workflows. It skips ambiguous definitions and incomplete excerpts. These are configuration evidence only. A passing check alone cannot confirm the checkout revision, individual test cases or commands executed. Review does not fetch raw job logs.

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

The [shared workflow](.github/workflows/review.yml) is invoked through [GitHub reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows). Each project chooses its version. The examples target `@v2.3.0`. Before release, replace the tag with the full SHA of the reviewed implementation. For an immutable pin, replace the tag with the full commit SHA returned by `git rev-parse 'v2.3.0^{commit}'` after fetching tags. Review changes before updating the pin. The workflow loads the skill from its own revision.

### Reruns and restricted callers

In v2.2.0, automatic first attempts for the same PR and caller workflow ref can cancel superseded work. When migrating existing callers, include `github.workflow_ref` alongside the PR number in the automatic group. This separates workflows with identical display names. For a restricted caller, remove outer concurrency so the actor check runs before cancellation in the reusable workflow. Manual dispatches and reruns use distinct run and attempt IDs. If you have your own PR-number concurrency group, copy the caller pattern from [the basic example](examples/pr-review.yml) or remove the outer group. The caller and reusable workflow need distinct group prefixes. The publisher [queues writes per PR](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) and verifies the live PR head and base before posting. For the same caller and commit pair, a completed review from a higher-numbered run takes precedence.

A failure to obtain or render a review cannot displace a completed assessment of the same head and base, even across callers. The failed run still reports its diagnostic in Actions. If no completed assessment exists for those commits, the bot can post a failure message. A completed review can replace that message even when it started earlier. An assessment that returns `INCOMPLETE` because of coverage gaps counts as completed. For older comments without commit metadata, a failure leaves the review intact unless the heading identifies a different head. A completed assessment can still replace it.

The [restricted example](examples/pr-review-restricted.yml) requires the repository variable `REVIEW_ALLOWED_ACTORS` to be a JSON array of GitHub logins such as `["maintainer","release-bot[bot]"]`. It checks the original actor, the rerun actor and, for automatic reviews, the PR author. An authorized manual dispatch can review another author's eligible PR from the default branch. An empty list disables this caller. The other examples omit this restriction.

Treat the actor check as a scheduling rule. Contributors with write access may change PR workflows. [GitHub's secure use guidance](https://docs.github.com/en/actions/reference/security/secure-use) explains repository-secret access. Restrict write access, pin the trusted reusable workflow to a reviewed full SHA, pass only named secrets and use dedicated limited credentials. If writers are untrusted, keep privileged jobs in a trusted default-branch workflow and use protected environments with required reviewers for jobs that consume environment secrets. The supplied reusable workflow accepts repository secrets directly and does not itself enforce environment approval. Analyze PR data without executing proposed code. Keep comment writes in the separate publishing job.

### Draft advisory reviews

To opt in, pin a revision that supports `draft_advisory_enabled: true` and allow the `opened`, `reopened`, `synchronize`, and `converted_to_draft` pull request events. The [repository caller](.github/workflows/advisory-review.yml) shows how to restrict trusted authors and actors before calling the reviewer. Set `draft_advisory_base_ref` to restrict the base branch. An empty value accepts any base branch in the same repository.

With draft mode enabled, only first attempts for eligible drafts can analyze or publish. Draft reviews omit CI status. The reviewer checks live draft state, the base branch and both commit SHAs before each model request and again before publication. Retargeting a draft to a different branch at the same commit also prevents publication. Keep ready PR reviews and manual dispatch on callers with draft mode off. If a required CI check is deferred for drafts, reserve its name for runs that execute the tests.

This repository defers CI for events received while a PR is a draft. A test run already scheduled by a ready event may finish if the PR moves back to draft.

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
  budget_preview: false
```

Use `auto`, `quick`, `risk`, `release`, or `deep`. Classification uses simple path and patch signals. Override the mode upward for a subtle risk. Set the model with the caller's `REVIEW_MODEL` variable. The workflow leaves reasoning effort at the provider default. Review depth is independent of that setting. The model must return a single JSON object as text.

For a direct OpenAI API key, set `api_base_url: https://api.openai.com/v1` **before** configuring the key, and use an OpenAI Chat Completions model ID as `REVIEW_MODEL`. Otherwise the default destination is OpenRouter. The workflow validates findings, calculates the verdict, and posts or updates the bot's comment. Provider errors and malformed responses produce an INCOMPLETE diagnostic when there is no completed review for those commits.

## Context retrieval

### Upgrading to v2.2.2

**Callers following `@advisory-stable` may send more source and ticket context to the provider and incur higher costs automatically.** Review provider sharing permissions before upgrading. Omit limits for full-PR selection or set `max_diff_chars: 150000` to keep the old overall ceiling. Smaller mode ceilings no longer apply. Existing explicit caps still apply. Use `max_input_tokens` for a separate input limit. Preview first to inspect projected usage. No new secrets are required.

### Upgrading to v2.2.1

**Expanded context is on by default.** When a caller upgrades from v2.2.0 and omits `expanded_context`, the model provider can receive redacted excerpts from unchanged files in the reviewed repository. This can increase input costs. Callers following `@advisory-stable` adopt the change at release. Callers pinned to v2.2.0 keep their current behavior.

To disable related-file discovery, set this input on the reusable workflow job. This keeps the diff, base guidance, sampled head checks and smaller nearby code windows. GitHub issue and Linear retrieval remain separate opt-ins.

```yaml
with:
  expanded_context: false
```

This repository uses `max_input_tokens: 80000` for a target of 72,000 estimated input tokens after the margin. Use [preview](#preview-without-inference) to compare the evidence and input estimate before a live review.

| Copy one complete caller example | What it adds to the usual diff, head checks, nearby code, and base guidance |
|---|---|
| [Basic](examples/pr-review.yml) | Related code, tests, documentation and local reusable workflows |
| [Restricted](examples/pr-review-restricted.yml) | Basic context with an actor allowlist |
| [GitHub](examples/pr-review-github.yml) | Basic context plus same-repository issues |
| [GitHub + Linear](examples/pr-review-linear.yml) | Basic context plus both issue sources |

### Reusable workflow evidence

With `expanded_context: true`, changed GitHub Actions workflows are read from the reviewed head. Direct job-level `uses` calls to local workflows resolve at that SHA. External reads are off by default. To allow specific public repositories, add the following to your caller.

```yaml
with:
  expanded_context: true
  workflow_repository_allowlist: okrahman/hobby-developer-review-skill
```

The input accepts comma-separated exact `owner/repo` names. External references must end in a 40-character commit SHA. Tags and branches are excluded even for listed repositories. External file reads use the public GitHub API without credentials or redirects. Private and rate-limited requests can appear as unavailable. No recursive calls, step actions or workflow code are executed.

Caller and target reads share the extra file budget below, including failed reads. Workflow excerpts take priority over other related files, use at most 8,000 serialized characters each in Quick and Risk or 24,000 in Release and Deep, and go through the same redaction as code. Before taking an excerpt, the reviewer uses PyYAML source positions to mask sensitive YAML values, including multiline quotes, nested values and block scalars. If parsing or safe span mapping fails, it omits the excerpt and reports a context limitation. A missing optional excerpt alone does not change the verdict. The comment counts retrieved workflows and identifies omissions or truncation. An excerpt supplies context only. Findings still need verifiable locations in the PR.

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
- **Expanded code** follows one level of imports against the reviewed head. It uses Python syntax trees and simple relative JavaScript and TypeScript imports to find referenced declarations. Other languages rely on filename and symbol matches. Ambiguous targets, dynamic loading, package aliases and truncated trees can leave gaps. The reviewer reads selected definitions and surrounding lines without executing the code. Base-branch AGENTS.md remains the source of project guidance.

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

Satisfied, partial, and missing assessments require an added line or a line in a supplied related code or test excerpt. Missing or invalid evidence in a completed review yields Unverified. When no usable model review was returned, criteria are marked Not assessed. The host checks the location. A human should still confirm the interpretation. Criteria needing follow-up prevent CLEAR. Demonstrated findings take precedence. An unavailable optional lookup alone is a context note. Material gaps prevent `CLEAR`. The model must explain which behavior remains uncertain and how that could affect the verdict. Informational limitations such as missing background docs appear separately. A configured command remains unverified. The reviewer skips command claims for Python, custom or unresolved step shells, including inherited defaults.

**Private input.** The configured model provider receives selected titles, descriptions, requirements, and extra source excerpts. Enable this only where sharing that data is appropriate. Redaction is best effort. A PR author can select any allowed ticket by referencing its ID. Use narrowly scoped keys. Linear criteria are numbered in source order. The Actions summary excludes finding prose.

**Upgrade from v2.2.2 with Linear enabled.** v2.3.0 publishes the model’s explanation, impact and suggested fix at each verified finding location by default. Anyone who can read the PR may learn private requirements, including on public repositories. Filtering ticket IDs and links cannot prevent disclosure through prose. Only use this default when the PR audience may see the selected ticket content.

To retain category-only comments, set the following on the calling job when switching to a revision that supports the input. Older pinned workflows do not accept it. If you follow `@advisory-stable` and need to avoid disclosure during the transition, pin v2.2.2 until you can upgrade the reference and input together.

```yaml
with:
  linear_enabled: true
  allow_private_prose: false
```

Both settings keep Linear criteria numbered and suppress free-form gaps, limitations and escalation reasons on reviews with Linear context. Linear retrieval still requires explicit enablement.

### YAML patches and coverage

For a YAML diff with gaps before or between hunks or a modified fragment containing a possible anchor, the reviewer can read the changed file at the exact PR head to reconstruct the two sides locally. This uses up to 64 distinct changed-file reads per analysis, including failed reads, independent of the optional related-file budget. Preview uses the same path. No unchanged lines from these snapshots are added to the patch. Token-budget reselection reuses the snapshots. If the reviewer cannot verify the redaction boundaries, it withholds the patch and records a coverage gap. A gap prevents `CLEAR`.

Full file coverage counts complete patches divided by all changed files. Eligible coverage measures how much of the filtered diff fit the budget. For example, 40 complete patches and 13 withheld patches yield 75.5% full file coverage even if eligible coverage is 100%. The comment and summary list non-sensitive exclusions with reasons up to a 6,000-byte display budget. The comment shortens the list further when findings and CI need the space. Sensitive paths appear only as counts.

The Actions summary counts masked diff rows and uncertain patches. Comment-only labels do not start multiline masking. Actual sensitive values in comments still receive text filtering. Redaction remains best effort.

### Additional context budgets

| Mode | Total tickets | Ticket characters | Extra code, workflow and doc characters | Extra file reads | Source excerpts | Test excerpts |
|---|---:|---:|---:|---:|---:|---:|
| Quick | 5 | 15,000 | 40,000 | 12 | 8 | 4 |
| Risk | 5 | 15,000 | 40,000 | 12 | 8 | 4 |
| Release | 5 | 15,000 | 120,000 | 64 | 8 | 4 |
| Deep | 5 | 15,000 | 120,000 | 64 | 8 | 4 |

Release and Deep reviews can send more related evidence to the provider after upgrading. Preview the input estimate to check the cost impact. Ticket sources alternate when both qualify. Explicit GitHub references lead. With one slot, an explicit Linear reference outranks a native-only link. Selected tickets split the text budget and contribute up to 12 explicit criteria each. Unavailable or shortened evidence is flagged. Extra file reads include unsuccessful candidates.

The table covers related evidence. Nearby code has a separate allowance of six changed source files, up to 50 lines and 4,000 characters per window, with 20,000 characters total. Disabling expanded context reduces these limits to three files, 22 lines, 2,000 characters per window and 6,000 total. Direct definitions and tests take priority over lower-ranked related excerpts when input space runs short.

Optional discovery stops starting requests after 60 seconds. An in-flight request can finish. The review continues with the evidence collected. The Actions summary reports retrieval, discovery, model and total analysis times, reads, retained excerpts and budget reductions. Preview skips the model and reports selection only. The 25-minute analysis and three-minute publication timeouts are independent.

Additional evidence contributes to the [full input estimate](#how-the-budgets-interact). Check the job summary for provider-reported usage when available.


## Project profiles

A [profile](hobby-project-review/references/profiles/README.md) adds project-specific priorities. For example, [Hermes](hobby-project-review/references/profiles/hermes-leasing-agent-v2.md) focuses on duplicate deliveries, recovery after partial failures, and important screening decisions. The repository name `hermes_leasing_agent_v2` resolves to `hermes-leasing-agent-v2.md`. No profile is required. Keep secrets and private operational details out of public profiles.

## Privacy and troubleshooting

INCOMPLETE reviews raise an Actions warning while the workflow stays advisory. The reviewer reports fixed categories without logging raw provider errors. A partial diff or unsupported criterion can also cause INCOMPLETE after a successful response.

| Category | What to check |
|---|---|
| `AUTHENTICATION_FAILED`, `CONFIGURATION_ERROR` | Check credentials, endpoint, model and workflow inputs. |
| `REQUEST_TIMEOUT` | Client deadline reached. Check elapsed time and consider increasing `model_timeout_seconds`. |
| `RATE_LIMITED`, `PROVIDER_UNAVAILABLE`, `PROVIDER_TIMEOUT` | Check provider availability and quota. Verify an uncertain request before manually rerunning. |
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
