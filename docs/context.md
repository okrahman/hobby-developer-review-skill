# Context and ticket retrieval

[Back to the quickstarts](../README.md)

| Copy one complete caller example | What it adds to the usual diff, head checks, nearby code, and base guidance |
|---|---|
| [Basic](../examples/pr-review.yml) | Related code, tests, documentation and local reusable workflows |
| [Restricted](../examples/pr-review-restricted.yml) | Basic context with an actor allowlist |
| [GitHub](../examples/pr-review-github.yml) | Basic context plus same-repository issues |
| [GitHub + Linear](../examples/pr-review-linear.yml) | Basic context plus both issue sources |

**Private input.** The configured model provider receives selected titles, descriptions, requirements, and extra source excerpts. Enable this only where sharing that data is appropriate. Redaction is best effort. A PR author can select any allowed ticket by referencing its ID. Use narrowly scoped keys. Linear criteria are numbered in source order. The Actions summary excludes finding prose.

With Linear enabled, the default finding explanations can reveal ticket details to every PR reader. See [private ticket settings](migrations.md#linear-privacy) and the [security model](../SECURITY.md) before enabling access.

## Optional sources

- **GitHub Issues** uses the caller's built-in token. [Link an issue](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue) in the sidebar, or include `Fixes #42`, `#42`, or a same-repository issue URL in the PR title or body. The reviewer checks up to 20 native closing links. Other repositories and PR records are excluded.
- **Linear** requires a [personal API key](https://linear.app/docs/api-and-webhooks) restricted to Read and the relevant teams. Save it as the caller's `LINEAR_API_KEY` secret. Replace the team keys with your comma-separated allowlist. A branch like `feature/her-42-retry`, an ID in the PR title or body, or a Linear issue URL can select a ticket. Only matching IDs are queried at Linear's API. There are no issue writes, attachment downloads, or ticket comment lookups.
- **Expanded code** follows one level of imports against the reviewed head. It uses Python syntax trees and simple relative JavaScript and TypeScript imports to find referenced declarations. Other languages rely on filename and symbol matches. Ambiguous targets, dynamic loading, package aliases and truncated trees can leave gaps. The reviewer reads selected definitions and surrounding lines without executing the code. Base-branch AGENTS.md remains the source of project guidance.

To disable related-file discovery, set this input on the reusable workflow job. This keeps the diff, base guidance, sampled head checks and smaller nearby code windows. GitHub issue and Linear retrieval remain separate opt-ins.

```yaml
with:
  expanded_context: false
```

This repository uses `max_input_tokens: 80000` for a target of 72,000 estimated input tokens after the margin. Use [preview](automation.md#preview-without-inference) to compare the evidence and input estimate before a live review.

## Shared test setup

With expanded context enabled, Python test changes prioritize ancestor `conftest.py` files. JavaScript and TypeScript tests prioritize conventional setup names such as `setupTests.ts`, `jest.setup.js`, `vitest.setup.ts` and `test/setup.ts` in ancestor and nearby test roots. Selection uses filenames, so custom runner configuration can escape detection. Changed setup files already use the patch path.

Setup excerpts come first within the existing four test slots, shared read and character limits, deadline and input budget. The reviewer takes up to the first 100 redacted lines, reducing to complete lines when space is tight. If a changed test imports a helper from the same file, the reviewer uses that read to prioritize its definition even below line 100, then includes non-overlapping setup lines as space permits. Unavailable or unsafe sources, links and private paths remain excluded. No runner configuration is executed.

The reviewer withholds the entire setup file and reports the omission if it mentions `password`, `passwd`, `key`, `token`, `secret` or `authorization` anywhere, regardless of case. This includes comments, setters, direct imports and harmless identifiers such as `monkeypatch`. Changed setup patches are checked too. Modified setup files share the 64-read snapshot limit with YAML so a mention outside the patch can also prevent disclosure. If the snapshot is unavailable or a patch must be withheld, the changed file leaves a coverage gap. Omission of an optional unchanged fixture alone does not change the verdict.

## Reusable workflow evidence

With `expanded_context: true`, changed GitHub Actions workflows are read from the reviewed head. Direct job-level `uses` calls to local workflows resolve at that SHA. External reads are off by default. To allow specific public repositories, add the following to your caller.

```yaml
with:
  expanded_context: true
  workflow_repository_allowlist: okrahman/hobby-developer-review-skill
```

The input accepts comma-separated exact `owner/repo` names. External references must end in a 40-character commit SHA. Tags and branches are excluded even for listed repositories. External file reads use the public GitHub API without credentials or redirects. Private and rate-limited requests can appear as unavailable. No recursive calls, step actions or workflow code are executed.

Caller and target reads share the extra file budget below, including failed reads. Workflow excerpts take priority over other related files, use at most 8,000 serialized characters each in Quick and Risk or 24,000 in Release and Deep, and go through the same redaction as code. Before taking an excerpt, the reviewer uses PyYAML source positions to mask sensitive YAML values, including multiline quotes, nested values and block scalars. If parsing or safe span mapping fails, it omits the excerpt and reports a context limitation. A missing optional excerpt alone does not change the verdict. The comment counts retrieved workflows and identifies omissions or truncation. An excerpt supplies context only. Findings still need verifiable locations in the PR.

## How to write reviewable requirements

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

## YAML patches and coverage

For a YAML diff with gaps before or between hunks or a modified fragment containing a possible anchor, the reviewer can read the changed file at the exact PR head to reconstruct the two sides locally. This uses up to 64 distinct changed-file reads per analysis, including failed reads, independent of the optional related-file budget. Preview uses the same path. No unchanged lines from these snapshots are added to the patch. Token-budget reselection reuses the snapshots. If the reviewer cannot verify the redaction boundaries, it withholds the patch and records a coverage gap. A gap prevents `CLEAR`.

Full file coverage counts complete patches divided by all changed files. Eligible coverage measures how much of the filtered diff fit the budget. For example, 40 complete patches and 13 withheld patches yield 75.5% full file coverage even if eligible coverage is 100%. The comment and summary list non-sensitive exclusions with reasons up to a 6,000-byte display budget. The comment shortens the list further when findings and CI need the space. Sensitive paths appear only as counts.

The Actions summary counts masked diff rows and uncertain patches. Comment-only labels do not start multiline masking. Actual sensitive values in comments still receive text filtering. Redaction remains best effort.

## Additional context budgets

| Mode | Total tickets | Ticket characters | Extra code, workflow and doc characters | Extra file reads | Source excerpts | Test excerpts |
|---|---:|---:|---:|---:|---:|---:|
| Quick | 5 | 15,000 | 40,000 | 12 | 8 | 4 |
| Risk | 5 | 15,000 | 40,000 | 12 | 8 | 4 |
| Release | 5 | 15,000 | 120,000 | 64 | 8 | 4 |
| Deep | 5 | 15,000 | 120,000 | 64 | 8 | 4 |

Release and Deep reviews can send more related evidence to the provider after upgrading. Preview the input estimate to check the cost impact. Ticket sources alternate when both qualify. Explicit GitHub references lead. With one slot, an explicit Linear reference outranks a native-only link. Selected tickets split the text budget and contribute up to 12 explicit criteria each. Unavailable or shortened evidence is flagged. Extra file reads include unsuccessful candidates.

The table covers related evidence. Nearby code has a separate allowance of six changed source files, up to 50 lines and 4,000 characters per window, with 20,000 characters total. Disabling expanded context reduces these limits to three files, 22 lines, 2,000 characters per window and 6,000 total. Direct definitions and tests take priority over lower-ranked related excerpts when input space runs short.

Optional discovery stops starting requests after 60 seconds. An in-flight request can finish. The review continues with the evidence collected. The Actions summary reports retrieval, discovery, model and total analysis times, reads, retained excerpts and budget reductions. Preview skips the model and reports selection only. The 25-minute analysis and three-minute publication timeouts are independent.

Additional evidence contributes to the [full input estimate](costs.md#how-the-budgets-interact). Check the job summary for provider-reported usage when available.
