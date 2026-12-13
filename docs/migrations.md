# Workflow migration guide

[Back to the quickstarts](../README.md)

Check the revision in the calling workflow before upgrading. The [current settings](costs.md) describe this checkout. Each section below describes a specific version transition.

## Opting into Responses

Existing callers keep synchronous Chat Completions without new permissions, inputs or secrets. After pinning the reviewed revision, use [Responses and polling](automation.md#responses-and-background-polling) to opt in. The original draft's callback inputs and receiver are deferred. Fallback now requires an explicit `fallback_enabled: true` and separate credentials. Existing output caps still apply.

## Adopting finding history and unchanged-review skips

The first review on this revision initializes history. Existing callers need no new secrets, permissions or outputs. The [examples](../examples/pr-review.yml) still call v2.3.0. After pinning a reviewed revision that supports the new input, add `force_review: true` under the reusable job's `with` block to run every time. For an on-demand override, add a boolean `force_review` dispatch input defaulting to false and pass `force_review: ${{ inputs.force_review || false }}`. Earlier versions reject that workflow input. Preview always skips inference and publication.

Read the [security model](../SECURITY.md#review-history) before upgrading. Analysis now reads PR conversation comments and may check dismissal permissions. With expanded context enabled, [shared test setup](context.md#shared-test-setup) can replace other related evidence within existing limits.

## Upgrading an opt-in C3D caller

Keep the four existing caller permissions, including `issues: read`. Check that the pinned reviewer shares the caller's owner and that `/usr/bin/python3` on the trusted worker image can import PyYAML. When switching pins, run the startup watcher in the launcher and pass its validated deadline as `c3d_startup_deadline`. An otherwise eligible C3D call without a deadline fails with a configuration error before disposable runner assignment. Use a fresh workflow run for retries. If the caller follows a moving tag such as `@advisory-stable` and already runs C3D without a deadline, pin its working revision before the tag advances. Then switch the reviewer pin, the `c3d_startup_deadline` input and the launcher watcher in one change. The older workflow rejects the new input and the new workflow rejects a C3D call that omits it, so changing only one side stops draft reviews. See the [C3D setup guide](automation.md#disposable-c3d-runners).

## Moving from v2.3.0 to three passes

**Upgrade impact.** Existing callers adopting this revision can pay for three requests and send more related context in Deep mode. To keep single-pass reviews with automatic depth while following `@advisory-stable`, pin `@v2.3.0` before the tag advances. Then switch to the new revision and set both `review_turns: 1` and `review_mode: auto` in the same change. Older revisions do not accept `review_turns`. Mode and request count are independent.

## Linear privacy

**Upgrade from v2.2.2 with Linear enabled.** v2.3.0 publishes the model’s explanation, impact and suggested fix at each verified finding location by default. Anyone who can read the PR may learn private requirements, including on public repositories. Filtering ticket IDs and links cannot prevent disclosure through prose. Only use this default when the PR audience may see the selected ticket content.

To retain category-only comments, set the following on the calling job when switching to a revision that supports the input. Older pinned workflows do not accept it. If you follow `@advisory-stable` and need to avoid disclosure during the transition, pin v2.2.2 until you can upgrade the reference and input together.

```yaml
with:
  linear_enabled: true
  allow_private_prose: false
```

Both settings keep Linear criteria numbered and suppress free-form gaps, limitations and escalation reasons on reviews with Linear context. Linear retrieval still requires explicit enablement.

## Upgrading to v2.2.2

**Callers following `@advisory-stable` may send more source and ticket context to the provider and incur higher costs automatically.** Review provider sharing permissions before upgrading. Omit limits for full-PR selection or set `max_diff_chars: 150000` to keep the old overall ceiling. Smaller mode ceilings no longer apply. Existing explicit caps still apply. Use `max_input_tokens` for a separate input limit. Preview first to inspect projected usage. No new secrets are required.

## Upgrading to v2.2.1

**Expanded context is on by default.** When a caller upgrades from v2.2.0 and omits `expanded_context`, the model provider can receive redacted excerpts from unchanged files in the reviewed repository. This can increase input costs. Callers following `@advisory-stable` adopt the change at release. Callers pinned to v2.2.0 keep their current behavior.

## Migration from v2.1.0

Earlier releases applied mode-specific output ceilings. In v2.2.0, a missing or zero `max_output_tokens` uses the provider default. A positive integer passes through unchanged, even if the previous mode ceiling was lower. The default diff ceiling rises from 100,000 to 150,000 characters. Review both settings before upgrading.

## Upgrade from v2.0.0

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
