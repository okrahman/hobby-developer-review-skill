# GitHub Actions setup

[Back to the quickstarts](../README.md)

Start with the [workflow quickstart](../README.md#automate-pr-reviews). The settings below describe this checkout. Check the inputs supported by your pinned revision before changing the caller.

The [shared workflow](../.github/workflows/review.yml) is invoked through [GitHub reusable workflows](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows). Each project chooses its version. The examples target `@v2.3.0`. To try unreleased features, use the full SHA of the reviewed implementation. For an immutable pin, replace the tag with the full commit SHA returned by `git rev-parse 'v2.3.0^{commit}'` after fetching tags. Review changes before updating the pin. The workflow loads the skill from its own revision.

## Preview without inference

Copy an updated caller and use **Actions → Review PR → Run workflow** on the default branch. Enter a PR number and check **Preview review budget only**. Custom callers can pass `budget_preview: true` to the shared workflow. The preview runs the same eligibility checks and evidence selection as a live review. It skips model invocation and publication, leaving any existing comment alone. Runner time and optional evidence services may incur charges. No inference key is needed for preview.

Preview and live review use the same selection and estimation logic. Open the run summary to compare the initial and selected modes, configured and effective diff budgets, full, partial and omitted files, eligible coverage, criteria and response suggestion. Live reviews also show the submitted diff size, duration, status and available token usage, including reasoning tokens when reported.

## Provider settings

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

### Responses and background polling

After pinning a reviewed revision with these inputs, add the following settings to the review job. Existing callers default to synchronous Chat Completions. With `api_format: responses` alone the reviewer waits for a synchronous Responses result.

```yaml
with:
  api_base_url: https://api.openai.com/v1
  model: gpt-6.2-sol
  api_format: responses
  background: true
secrets:
  REVIEW_API_KEY: ${{ secrets.REVIEW_API_KEY }}
```

Background mode requires Responses. Each pass needs a distinct response ID on its API endpoint, even for immediate results or alternate routes using another model or key. Different endpoints may issue the same ID. The reviewer polls outbound while the status is `queued` or `in_progress`. Reads start after two seconds and back off to 15 seconds with jitter. A longer Retry-After takes precedence within the shared deadline. Each unfinished pass allows at most 60 polling reads, ten seconds each, with a stop after three consecutive transient read errors. A completed pass has a separate recovery allowance in journal mode. Only completed assistant text for the expected ID and exact configured model is accepted. When messages carry phases, only `final_answer` text is parsed. Commentary alone, unknown phases and mixtures of phased and unphased text fail the review. Providers that omit phases or return only null phases keep their existing behavior. The reviewer rejects duplicate keys and nonstandard numeric constants throughout successful provider responses, including nested fields and the assistant’s JSON. These values also invalidate any fallback authorization. GitHub and Linear responses keep their existing decoder. Qualify the returned model name before using an alias.

The workflow waits on its original runner. A fresh Actions run has no previous journal and can incur new charges. No callback receiver or external queue is required. Responses requests use `store: false` and the default completion window. [OpenAI background processing](https://developers.openai.com/api/docs/guides/background) still uses temporary storage. Verify project retention, cache support and model access before sending private data.

### Optional fallback

Set `fallback_enabled: true` only if both destinations may receive all selected evidence, including private requirements and earlier candidate findings. Supply `fallback_api_base_url`, `fallback_model` and the separate named secret `FALLBACK_REVIEW_API_KEY`. The alternate defaults to synchronous Chat Completions. Select `fallback_api_format: responses` and optionally `fallback_background: true` to change it. Set common limits that fit both models. Preview projects only primary pricing.

Only an HTTP 429 on the primary create with a complete, explicit `rate_limit_exceeded` error envelope permits one alternate create for that pass. The error may also include a plain message, parameter and recognized rate-limit type. Unexpected fields, nested objects or arrays, and duplicate JSON keys at any depth invalidate the envelope. The host rechecks freshness first. A timeout, connection failure, 5xx, malformed reply, accepted job, failed job or retrieval error never authorizes fallback. The next pass starts with the primary. Disabling fallback ignores alternate credentials and settings. Changing those inactive settings leaves prior dismissals and unchanged-review skips intact.

### Durable service interface

A trusted supervisor can run the same analysis on a Unix main thread with a private SQLite file per authorized review generation. Pass the same live PR snapshot, pinned reviewer revision, configuration, project and evidence on restart. Use background Responses for every enabled route. The path must be stable, outside the checkout and chosen by the supervisor.

For journaled runs, supply `REVIEW_PROJECT_ID` in `config` and, when fallback is enabled, `FALLBACK_REVIEW_PROJECT_ID`. Each is a stable non-secret provider project identifier (1–256 ASCII letters, digits, dots, underscores, colons or hyphens). The supervisor must obtain each ID from the trusted configuration for its credential. The reviewer cannot infer a key's project. Keys may rotate within a project if the review inputs remain identical. Hosted runs without a journal need neither ID.

Generation creation binds both enabled routes, the fixed prompt, selected evidence and output cap before the first submission intent. Each pass also binds its own suffix, including synthesis candidates. Stop older workers before upgrading. Opening a version 2, 3 or 4 journal upgrades it to version 5 in one transaction. This preserves saved IDs, expiry, counters, error categories and interrupted reads. Versions 2 and 3 combined provider waits with local backoff. The upgrade conservatively applies any unexpired error wait to the same provider project. Version 1 cannot prove the last read outcome, and unversioned journals also lack project and generation evidence binding. Resume refuses both older formats with `JOURNAL_VERSION` and leaves the data intact. Reconcile the saved IDs and any outstanding intents before authorizing a new generation.

```python
from automation.pass_journal import pass_journal
from automation.review import analyze

def run_generation(get, pr, config, path, *, resume):
    with pass_journal(path, resume=resume) as journal:
        return analyze(get, pr, config, journal=journal)
```

Use a `pathlib.Path` in a private directory. Start once with `resume=False`. On interruption use `resume=True` for that exact file. Each pass commits intent before submission and saves its provider index and response ID before parsing or polling, even for immediate completion. Recovery re-reads previously submitted passes by ID, reconstructs validated candidates and submits only passes without a prior intent. The original expiry and per-pass read limits survive restart. Use a local filesystem with Unix file locking. One process holds the journal lock from opening the file through startup, all submissions, recovery reads and database close. A competing resume exits with `POLL_BUSY` before inspecting any in-flight marker. Try again after the active owner exits.

Each pass saves a SHA-256 digest of the complete decoded assistant answer in the same transaction as successful validation. It covers gaps and findings even when a citation falls outside the patch. JSON key order, whitespace between tokens, usage statistics and rendering time do not affect the digest. Recovery checks the digest before using the answer or submitting another pass. A change records a terminal `REVIEW_MISMATCH`. Keep the published verdict and reconcile the saved ID. Further restarts make no requests.

Versions 2 through 4 have no answer digests. If any pass already completed, startup refuses recovery with `JOURNAL_VERSION` unless a prior error or limit already stops it. Never use a new retrieval to establish the old answer. An unfinished pass with a saved ID can still complete by retrieval under the original limits.

Startup checks every submission intent before retrieving any response. An intent without an ID stops the whole generation with `UNKNOWN_SPEND`. Reconcile it before authorizing more work. Startup also stops before replay if any pass has exhausted its polling or recovery allowance, apart from the windowed exception below. The reviewer validates completed assistant output and checks the final rendered comment for UTF-8 encoding and byte size before recording success. Invalid output or a refusal keeps its diagnostic across restarts, including when the initial submission completes immediately. The journal retains the ID and any read charge. Recovery skips all requests for that generation.

Within one journal, an explicit `Retry-After` applies across passes using the same API endpoint and project ID, including fallback routes with a different model. The reviewer waits before charging a recovery read or starting a new submission. A wait that cannot fit in the original deadline stops the run. Ordinary polling backoff stays local to each pass.

Each GET commits a read charge and an in-flight marker before the request. The outcome clears the marker in the same transaction as its failure count, cooldown or completion. A known nonretryable error stops this run and saves its category with the marker cleared. A 404 or 410 keeps the terminal `MISSING_RESPONSE` diagnostic across restarts. After a 401 or 403, correct the credential for the same project and resume to retrieve the saved ID. An explicit `Retry-After` on that error still applies across passes and credential changes within the original deadline. The failed GET still counts against the original limits. An interrupted read with no durable outcome holds the generation with `UNRESOLVED_READ`. Reconcile it before any further work.

Under the ordinary deadline a confirmed completion permits at most three additional GETs in total for reconstruction across restarts, even if completion used poll 60. Recovery never extends the original deadline. Truncated GET bodies and disconnects before headers count against the transient failure and read limits. A truncated submission response never triggers another submission. A missing ledger, missing ID after intent, expired result or changed evidence requires operator reconciliation. Never replace the ledger to retry an uncertain submission.

**Hermes v2 internal opt-in.** Only a trusted `WindowedReview` with a journal and an enabled 2h or 8h background route separates the inference session timeout from expiry. Each session gets at most `MODEL_TIMEOUT_SECONDS` and stops sooner if the journal expires. The fixed lifetime is one or three times the longest enabled window plus a scheduling margin per pass of at least ten minutes or one session timeout, whichever is longer. Fallback shares the pass allowance. No restart extends an existing expiry. A new pass requires room for the longest enabled window. Foreground, ordinary background and soonest-only reviews keep the original timeout.

`MODEL_TIMEOUT_SECONDS` does not bound the whole process. The session clock starts when the reviewer opens the generation in the journal, after it has gathered GitHub, Linear and memory evidence. It covers live PR checks, waits, submissions, polls and validation in that session. Process startup, evidence gathering, the draft quiet period and shutdown come on top. Give the supervisor's own end-to-end process limit room for all of them. A limit equal to `MODEL_TIMEOUT_SECONDS` can stop the process in the middle of a request and leave `UNKNOWN_SPEND` or `UNRESOLVED_READ`.

For a discounted job the first pending GET schedules the next one after 1/48 of the window (150 or 600 seconds). That pace shortens so that a pending job is also read 120 and 15 seconds before the fixed expiry and before the last moment at which each later pass could still start its full window. An explicit `Retry-After` is never shortened. The supervisor must schedule resumes on the same file after a short session times out and must resume shortly before those points to use these reads. There are still at most 60 normal reads per pass. Rebuilding prior candidates also permits one additional digest-checked read per charged normal poll of a later pass. Restarting alone earns no reads. If restarts use up those rebuild reads while a later saved job is unfinished, the next resume may spend one normal read on that job first. It checks the live PR and the ownership of both IDs before this read and never uses the answer from it. The charged read permits one more rebuild. The later pass accepts its answer only through its own second read, after the earlier digests and its evidence match. Without room for both reads the generation stops with `POLL_LIMIT`. The final answer retains its three recovery reads. The lifetime bounds local recovery and cannot guarantee that the provider retains an earlier answer. Treat missing results as terminal.

A windowed intent stays marked as not submitted until immediately before its POST. If the session ends or the window no longer fits before that point, or after a definite rejection of the primary with a fallback enabled, a restart does not report `UNKNOWN_SPEND`. It continues with the first route not yet submitted if the window still fits and otherwise stops with `REQUEST_TIMEOUT`. A rejected primary is never submitted again in that generation. A timeout, disconnect, unclear error or process stop after the POST began still leaves `UNKNOWN_SPEND`, including on the alternate.

With the disposable C3D settings, the startup deadline applies to new first-pass submissions only. A resume with a 2h or 8h window can retrieve a first-pass job with a saved ID after that deadline. It still requires the same live draft, author and commits and ownership of the ID.

Journal mode raises on failure and returns `None` on skip. Neither outcome authorizes publication. Treat IDs and digests as private. Keep credentials, prompts and results out of the ledger. Supervisors with their own storage can use `Provider.read(config)`, `submit(send, prompt, data, suffix, output_limit, timeout)` and `retrieve(send, job, timeout)` in [providers.py](../automation/providers.py) for individual requests. They own the same write-ahead and validation rules. Admission, spend reservations, pause and cancellation, final freshness checks, publication and retention belong to the integrating service.

## Reruns and restricted callers

In v2.2.0, automatic first attempts for the same PR and caller workflow ref can cancel superseded work. When migrating existing callers, include `github.workflow_ref` alongside the PR number in the automatic group. This separates workflows with identical display names. For a restricted caller, remove outer concurrency so the actor check runs before cancellation in the reusable workflow. Manual dispatches and reruns use distinct run and attempt IDs. If you have your own PR-number concurrency group, copy the caller pattern from [the basic example](../examples/pr-review.yml) or remove the outer group. The caller and reusable workflow need distinct group prefixes. The publisher [queues writes per PR](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) and verifies the live PR head and base before posting. For the same caller and commit pair, a completed review from a higher-numbered run takes precedence.

A failure to obtain or render a review cannot displace a completed assessment of the same head and base, even across callers. The failed run still reports its diagnostic in Actions. If no completed assessment exists for those commits, the bot can post a failure message. A completed review can replace that message even when it started earlier. An assessment that returns `INCOMPLETE` because of coverage gaps counts as completed. For older comments without commit metadata, a failure leaves the review intact unless the heading identifies a different head. A completed assessment can still replace it.

The [restricted example](../examples/pr-review-restricted.yml) requires the repository variable `REVIEW_ALLOWED_ACTORS` to be a JSON array of GitHub logins such as `["maintainer","release-bot[bot]"]`. It checks the original actor, the rerun actor and, for automatic reviews, the PR author. An authorized manual dispatch can review another author's eligible PR from the default branch. An empty list disables this caller. The other examples omit this restriction.

Treat the actor check as a scheduling rule. Contributors with write access may change PR workflows. [GitHub's secure use guidance](https://docs.github.com/en/actions/reference/security/secure-use) explains repository-secret access. Restrict write access, pin the trusted reusable workflow to a reviewed full SHA, pass only named secrets and use dedicated limited credentials. If writers are untrusted, keep privileged jobs in a trusted default-branch workflow and use protected environments with required reviewers for jobs that consume environment secrets. The supplied reusable workflow accepts repository secrets directly and does not itself enforce environment approval. Analyze PR data without executing proposed code. Keep comment writes in the separate publishing job.

## Draft advisory reviews

To opt in, pin a revision that supports `draft_advisory_enabled: true` and allow the `opened`, `reopened`, `synchronize`, and `converted_to_draft` pull request events. The [repository caller](../.github/workflows/advisory-review.yml) shows how to restrict trusted authors and actors before calling the reviewer. Set `draft_advisory_base_ref` to restrict the base branch. An empty value accepts any base branch in the same repository.

With draft mode enabled, only first attempts for eligible drafts can analyze or publish. Draft reviews omit CI status. The reviewer checks live draft state, the base branch and both commit SHAs before each model request and again before publication. Retargeting a draft to a different branch at the same commit also prevents publication. Keep ready PR reviews and manual dispatch on callers with draft mode off. If a required CI check is deferred for drafts, reserve its name for runs that execute the tests.

This repository defers CI for events received while a PR is a draft. A test run already scheduled by a ready event may finish if the PR moves back to draft.

### Disposable C3D runners

GitHub.com requires the reusable workflow and its caller to have the same owner for access to the caller's self-hosted runner. For a different owner, place the reviewed reviewer checkout in the calling repository or maintain a pinned public mirror under the caller's owner. Use a full commit SHA. The reviewer checks out the workflow's own repository and revision for its Python code and skill files. [GitHub's reusable runner rules](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#self-hosted-runners)

Use a trusted provisioner that checks actors and draft eligibility before invoking the reusable workflow. Generate and validate the `c3d-` label with 32 random lowercase hexadecimal characters in trusted code. Keep PR input out of the label and deadline. Bind an isolated, ephemeral runner to that job. The worker needs Bash, Git, a compatible Actions runner and Python 3.10 or newer with PyYAML available to `/usr/bin/python3`. Bake these into the trusted VM image. For Ubuntu, PyYAML is available as `python3-yaml`.

Grant all four permissions on the calling job. GitHub validates permissions requested by skipped jobs too, so the hosted job still requires `issues: read` on the caller when issue lookup is disabled. C3D itself receives contents and checks read access and pull-request write access. [GitHub's permission rules](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#supported-keywords-for-jobs-that-call-a-reusable-workflow)

```yaml
permissions:
  contents: read
  checks: read
  issues: read
  pull-requests: write
uses: OWNER/REVIEWER/.github/workflows/review.yml@REVIEWED_SHA
with:
  model: ${{ vars.REVIEW_MODEL }}
  draft_advisory_enabled: true
  draft_advisory_base_ref: main
  c3d_enabled: true
  c3d_label: ${{ needs.provision.outputs.c3d_label }}
  c3d_startup_deadline: ${{ needs.provision.outputs.startup_deadline }}
  github_issues_enabled: false
secrets:
  REVIEW_API_KEY: ${{ secrets.REVIEW_API_KEY }}
```

Add `needs: provision` to the calling job when its trusted provisioner is a preceding job. Fix the provider endpoint in trusted configuration. If you enable Linear, supply its named secret and team keys. A missing key leaves a coverage note in the published review.

Run the launcher outside the disposable worker. Give each C3D review a dedicated workflow run, because cancellation applies to the whole run. Before invoking Actions, record one deadline as a 10-digit Unix timestamp in seconds. Choose a deadline within the next 15 minutes that covers runner registration, checkout and evidence preparation before the first paid request. Use synchronized clocks on the launcher and worker. Run the validator from the pinned reviewer checkout and stop provisioning if it fails.

```bash
startup_deadline=$(python3 scripts/c3d_deadline.py "$startup_deadline") || exit 1
```

Pass that value as `c3d_startup_deadline` and to the [deadline helper](../scripts/c3d_startup_deadline.py). GitHub Actions reports a configuration error on a GitHub-hosted runner when an otherwise eligible C3D call lacks a 10-digit Unix timestamp in seconds. The disposable job stays out of the publication queue. The launcher validator also checks the launch window.

When the launcher gets the first attempt's trusted `workflow_job` queued event, verify the repository, run, job and label against its record and start the helper alongside provisioning. Run it on a host with `gh` and a repository-scoped `Actions: write` credential. The helper targets GitHub.com.

```bash
python3 scripts/c3d_startup_deadline.py --repo "$repository" \
  --run-id "$run_id" --job-id "$job_id" --label "$runner_label" \
  --deadline "$startup_deadline"
```

Keep the cancellation credential in the launcher. The helper retries transient status reads with backoff within a short recovery window. If GitHub explicitly rate-limits a cancellation, the helper honors the wait and checks the run attempt and job again before retrying within that window. After an ambiguous response, it reads run status to reconcile the outcome. Cancellation is best effort. GitHub can start a worker between the final job-status read and the cancellation request. The worker checks the same deadline in preflight and immediately before its first paid request.

**Retry in a fresh workflow run.** Monitor the original run to completion, reconcile any outstanding cancellation, stop its watcher, and tear down its worker. Launch any retry with a new run ID, runner label and deadline. GitHub cancels by run ID, so its rerun button can put a later attempt within reach of a cancellation already sent for the original run.

Live C3D reviews share the per-PR write queue with hosted publishers. Each C3D preview uses a separate concurrency group and skips inference and writes. The worker's execution timeout starts after scheduling, so the launcher must watch for a stalled start and release the shared queue. [GitHub's runner queue limits](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners) · [Cancel a workflow run](https://docs.github.com/en/rest/actions/workflow-runs#cancel-a-workflow-run)

## Stable advisory releases

The `@advisory-stable` tag moves to the latest published GitHub Release, excluding drafts and prereleases. Callers that use it adopt those releases automatically. To operate the [tag updater](../.github/workflows/advisory-stable-release.yml), install a dedicated GitHub App on this repository with **Contents** and **Workflows** write permissions. Set the `ADVISORY_STABLE_APP_ID` Actions variable and the `ADVISORY_STABLE_APP_PRIVATE_KEY` Actions secret here. The consuming repositories only need their usual review credentials.

The updater requires an immutable release before it creates or advances `advisory-stable`. The published v2.1.0 release can stay on its current commit. To protect release tags in GitHub:

1. Enable **Release immutability** in the repository settings before publishing the next release. GitHub applies this setting to future releases. [GitHub setup instructions](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/establish-provenance-and-integrity/prevent-release-changes)
2. Create an active tag ruleset matching exactly `refs/tags/v2.1.0`. Select **Restrict updates** and **Restrict deletions** with an empty bypass list. The separate `advisory-stable` tag needs to move when a new immutable release is published.
