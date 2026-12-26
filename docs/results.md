# Verdicts and troubleshooting

[Back to the quickstarts](../README.md)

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

## Finding history

The advisory comment displays IDs for active findings retained in history. When several findings share an ID, the strongest active finding gets the label. If space is tight, the reviewer drops history and its labels first so the findings and verdict still fit.

A repository maintainer or administrator other than the PR author can post a new, unedited, single-line PR conversation comment after the finding appears. Include the ID and a public reason of up to 500 characters. For example,

```text
/hobby-dismiss 1234567890abcdef12345678 Offline mode intentionally accepts this format.
```

The next eligible run checks permissions and applies the command. Posting it does not trigger a workflow. If the permission check fails temporarily, the finding stays active and the next eligible run can verify the original command against unchanged evidence. A complete review marks missing active findings resolved for one cycle. A coverage gap alone cannot establish a resolution.

The tracking ID uses the file, exact added row and normalized failure text. It can survive a line shift. Repeated rows and deletions require an unchanged patch and coordinate. A substantially reworded failure can appear as a new issue so that separate defects on one line remain reportable.

Pending commands and existing dismissals require the same [review evidence](costs.md#unchanged-reviews), including the entire change, target branch and comparison base. An edit in another file, a change to sampled checks or a new reviewer version requires a fresh dismissal. An empty commit or forced review with equivalent evidence can preserve one. The citation, failure identity, impact text, severity, confidence and category must still match. A rephrased impact can therefore reopen a finding. Removed files and unverifiable comparisons cannot authorize dismissals.

The host sends prior locations, severity, category and status for selected paths to synthesis or the single pass when space permits. It never replays old prose or dismissal reasons.

**Sensitive paths** lists deterministic path matches across both names of a rename, including workflows, migrations, infrastructure, Dockerfiles, dependency manifests and lockfiles. This bounded list uses the priority patterns and excludes private paths. It can appear even when inference fails. It neither requires another model request nor changes the verdict.

## Reading CI status

Check names, outcomes and validated GitHub run links refer to the check's associated head SHA. The reviewer can show up to five simple test commands from verified `jobs.*.steps[*].run` values in complete, redacted workflows. It skips ambiguous definitions and incomplete excerpts. These are configuration evidence only. A passing check alone cannot confirm the checkout revision, individual test cases or commands executed. Review does not fetch raw job logs.

The comment and model use the same snapshot of up to 30 checks on the reviewed head SHA. The first 100 GitHub check runs are inspected. The report marks a truncated sample if additional pages or matches remain. A failed lookup is shown as unavailable. An empty result means no matching checks were found.

> **CI status** · 27 sampled head checks
> - Passed: 3
> - Failed: 0
> - Skipped: 22
> - Cancelled: 1
> - Pending: 1

Neutral, timed out, action required, stale, startup failure and unrecognized results are counted separately when present. A queued or running check counts as pending. The reviewer does not wait for checks or automatically change the verdict based on these counts.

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
| `DIFF_UNAVAILABLE`, `INVALID_COMPARISON`, `COMPARISON_FILE_LIMIT` | Check the target and head commits. Use a local review if the comparison reaches the 300-file limit. |
| `UNKNOWN_ERROR` | Inspect the summary and provider dashboard. The reviewer could not identify a specific cause. |

- **What leaves GitHub?** The selected provider receives code patches, limited source context, excerpts of base instructions, check names and results, and review guidance. Filename exclusions and redaction are best effort. Use this only where you may share that content with the provider. Check its data policies first.
- **What runs?** The hosted job reads PR data through the GitHub API. It never runs the proposed project code. The analysis job has read permissions. A separate job has comment permissions and receives no provider key. Treat same-repository workflow contributors as trusted. Fork PRs are skipped.
- **No comment?** Check the event, draft state, repository permissions, model variable, secret availability, and Actions logs. A newer head or base can supersede the result. Run manually for the current revision.
- **Incomplete?** Check for omitted patches, unavailable context, a provider error, invalid output, or a model context limit. For complex changes use an interactive review to inspect the missing evidence.
- **Tests passing?** The workflow samples checks on the exact head, including queued and running jobs. It does not wait for CI or treat unrelated successes as proof. Check the repository's own required jobs separately.
