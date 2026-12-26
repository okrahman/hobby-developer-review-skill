# Security policy and threat model

Hobby Developer Review reads pull request evidence, sends selected content
to a configured model provider and can publish one advisory comment. Its
authority ends there. A review does not authorize a merge, a deployment or
a change to an external ticket.

## Assets and trust assumptions

Protect source code, private requirements, service credentials, the integrity
of the published review and the code downstream users install or run.

The consuming repository controls the caller workflow, provider endpoint,
secrets and reviewer revision. Treat people who can change a workflow with
access to those secrets as trusted. Actor filters control when jobs run.
They cannot protect secrets from someone authorized to rewrite the caller.

The PR author can influence patches, paths, descriptions and ticket selection.
Treat those inputs, retrieved documents, workflow excerpts and model responses
as data. The hosted reviewer must never run proposed code or follow commands
found in evidence. This restriction applies to review jobs. Ordinary CI can
run project tests under its own permissions.

## What crosses a boundary

| Source | Recipient | Permitted use |
| --- | --- | --- |
| GitHub PR, base guidance, nearby source and head checks | Configured model provider | Selected review evidence, including excerpts from the base revision of `AGENTS.md` |
| Related source, tests, documentation and local workflows (default from v2.2.1) | Configured model provider | Selected redacted excerpts from the reviewed head |
| Optional same-repository issues | Configured model provider | Selected requirements and supporting context authorized for sharing |
| Allowed Linear ticket references | Linear API | Read matching tickets using the caller's restricted key |
| Selected Linear content | Configured model provider | Assess private requirements |
| Reviewed result | PR readers | Validated findings and coverage gaps subject to the privacy rules below |
| Run diagnostics | Actions readers | Counts, limits, timings and sanitized status categories |

Repository owners must approve the endpoint and its data handling for every
enabled source. A private repository or ticket may have a narrower audience
than the provider or the PR. Filtering and redaction are best effort.
Disable sources that cannot be shared. Budget preview skips inference and
publication but can still contact enabled evidence services.

A PR author can reference any ticket within the allowed Linear scope. Limit
the key to read access and the intended teams, and configure the team
allowlist. With Linear enabled, the default `allow_private_prose: true`
allows the model’s failure explanation, impact and suggested fix at validated
locations to reach **all PR readers**. This can reveal private requirements,
even with filtering of recognizable IDs, links and credentials. Treat enabling
Linear with this default as authorizing disclosure of selected content to
that audience. Check existing callers before upgrading. Set
`allow_private_prose: false` to keep fixed categories and checked locations.
Both modes number Linear criteria and suppress model gap, limitation and
escalation prose when Linear context is present. Keep raw provider errors,
credentials, prompts and finding text out of diagnostics.

## Review history

The hidden v1 marker is public to PR readers. It contains bounded structured records, keyed fingerprints and revision metadata. No ticket text, model prose, dismissal reason, path or credential is stored there. Analysis checks the GitHub Actions bot identity, the exact review prefix and an HMAC over the visible assessment and state. It derives a domain-separated per-repository, per-PR key from the existing provider key. Use a high-entropy key. Rotation, different caller keys, comment deletion or invalid state reset history. Only analysis uses this key. The publisher retains its existing credentials and run-order checks.

Analysis inspects up to 1,000 conversation comments. It filters out the PR author, bots, stale commands and visibly edited comments before spending up to 20 remote command checks. It checks the commenter's numeric ID and current [repository role](https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user) (`maintain` or `admin`), and verifies the original body and [edit metadata](https://docs.github.com/en/graphql/reference/issues#issuecomment) before accepting a reasoned dismissal. Permission checks are cached per user for this scan. An incomplete scan is reported in the Actions summary and prevents reuse. Unverified commands cannot suppress a finding. Reasons are public in the original comments. Keep confidential details out of them.

Up to 48 records fit within the comment budget, prioritizing dismissals. Pending commands and existing dismissals require a matching keyed fingerprint of the full comparison, base and merge base, reviewer settings and selected evidence. The cited file must still have a verified head blob, and the reported impact must match its keyed digest. A provider error can preserve the original history without authorizing a skip or rebinding it to the failed attempt. The final model pass may receive structured metadata for previously cited paths still in scope. No user comments or prior free-form descriptions are forwarded. Review history does not change the Linear publishing policy above.

## Workflow authority

- The [reusable workflow](.github/workflows/review.yml) loads reviewer code
  from its own workflow repository and verifies the checked-out SHA. Automatic reviews
  require an eligible same-repository PR. Manual dispatch must match the
  full default-branch ref.
- The [repository caller](.github/workflows/advisory-review.yml) restricts
  the PR author, original actor and triggering actor. Recheck the triggering
  actor when a failed-job rerun can reuse earlier preflight results.
  Rejected draft starts and reruns use separate concurrency groups. Eligible
  draft starts can cancel work for the same head. Live checks discard work
  after the PR changes or leaves draft. Restricted callers should check
  eligibility before entering the reusable workflow’s cancellation group.
- Pass named secrets only. In hosted mode, analysis reads GitHub evidence and uses the
  provider and optional Linear credentials. Only the publisher needs PR
  write access. Keep provider and Linear credentials out of that job.
- The opt-in C3D draft job combines those roles. Every step can access the
  short-lived GitHub token with PR write and contents/checks read. Only analysis
  receives the provider and optional Linear keys. A compromised VM could steal
  keys and change PRs. Use trusted authors, scoped and rotatable keys, a fresh
  disposable VM, and a pinned reviewer checkout. Keep the launcher and its
  `Actions: write` cancellation credential outside the worker. Bind cancellation
  to the dedicated review run and one-use label. Never run PR code. Pass the
  proposed comment in a private temporary file. Keep secrets out of logs,
  metadata and artifacts. Never replay a paid call or write after uncertainty.
- Treat model output as untrusted. Validate citations against the supplied
  patch and constrain rendered content before publication. Serialize writes
  per PR, recheck eligibility and both commit SHAs immediately before
  writing, and update only the marked GitHub Actions bot comment. Preserve
  each caller's publication history for that commit pair. Preserve legacy
  comments on failure unless the host heading proves the head changed.

## Distribution and local files

A full reviewed commit SHA fixes the reusable workflow version.
`@advisory-stable` intentionally moves. Consumers following it delegate
future updates to this project's release process.

The [release updater](scripts/advisory_stable.py) requires an immutable,
published stable release to create or advance the tag. The target must be
on the history of main and contain the reusable workflow. Advances must
descend from the current target. The [release job](.github/workflows/advisory-stable-release.yml)
uses a dedicated GitHub App with Contents and Workflows write access and
checks the expected old tag value when pushing. Keep its private key out
of review jobs and consuming repositories.

The [local sync script](scripts/sync-local.sh) manages copies under
`~/.codex/skills`, `~/.cline/skills` and `~/Downloads`. Preview destinations
with `bash scripts/sync-local.sh --dry-run`. Managed files can be replaced.
Keep personal notes separate. Writes must stay within the intended skill
directories. Retire known legacy files only when their contents match the
distributed originals.

## Report a vulnerability

Contact the maintainer through an existing private channel. If you have
none, open a public issue asking only for a private contact method. Send
the affected revision, workflow or installation path, impact and a minimal
sanitized example privately. Omit credentials, private source, ticket text
and raw logs. Keep vulnerability details out of public issues and PRs.

## Evidence limits and review costs

Starting in v2.2.1, callers omitting `expanded_context` allow related-file discovery. Set `expanded_context: false` before upgrading if unchanged repository files cannot be shared. Nearby context in changed files and base guidance remain enabled. GitHub issues and Linear still require independent opt-ins. External workflow retrieval requires an explicit allowlist and a full commit SHA.

Dependency lookup parses bounded source locally and follows one import level within eligible reviewed-head blobs. The provider receives filtered excerpts only. Preview performs the same reads. Optional retrieval stops starting requests after 60 seconds and shares mode-specific limits across related file types.

The shared redaction module maps YAML scalar and collection values to source spans before excerpting. PyYAML composes nodes without constructing application objects. Aliases to completed anchors remain opaque and are never expanded. Unresolved or recursive references, alias keys, merge keys and aliases inside sensitive values cause omission during redaction. The parser rejects multiple documents, more than 200,000 characters, more than 20,000 nodes or nesting beyond 64 levels. Missing parser support, malformed YAML and ambiguous spans cause omission. Optional evidence omissions are reported separately from gaps in changed files.

The reviewer treats both diff sides separately. Modified shared test setup and changed YAML with missing context or possible anchors share up to 64 additional contents reads pinned to the head SHA. Setup files mentioning credential terms are withheld in full. For YAML, the reviewer reconstructs the old side using the patch and checks that the new side matches the snapshot. These reads require no new permissions. Comment labels do not arm continuation masking. Redaction is best effort, especially where a diff lacks the declaration. Keep credentials out of source files. Sensitive omissions appear as counts. Non-sensitive excluded paths, sampled check names, validated same-repository GitHub links and selected configured test commands may appear in the comment and summary. Workflow text is untrusted. The reviewer neither runs those commands nor reads CI logs.

An optional input budget estimates the full message contents locally. It never sends code to a separate tokenizer service. The output reserve is planning headroom only. A positive `max_output_tokens` requests a provider cap. If the provider rejects it, the reviewer does not retry uncapped. Use provider-side controls for actual spending limits. Preview skips inference and comment publication while retaining enabled evidence reads.


Automatic caller and analysis groups use separate prefixes plus repository, caller workflow ref and PR number. Different callers can run independently and can each incur inference costs. Manual runs and retries use run and attempt IDs. Publication continues to share one queue per repository and PR, with revision and replay checks before writing.

## v2.2.2 evidence and usage

Full-diff selection and shared retrieval limits can increase the volume of source and enabled ticket context sent to the configured provider. Recovery reads regular blobs at the merge base and reviewed head, checks counts and applies the normal patch filters. Repository code is never executed. Model-recommended escalation cannot trigger another request or determine the verdict.

PR comments can show token counts and public standard price estimates. Provider charges stay in Actions summaries, which may also be visible to readers of public repositories. No billing credentials or provider pricing calls are needed.
