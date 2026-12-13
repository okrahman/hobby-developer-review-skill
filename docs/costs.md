# Hosted review modes and costs

[Back to the quickstarts](../README.md)

## Automated GitHub Actions reviews

The [shared workflow](../.github/workflows/review.yml) defaults to **Deep review in three sequential model requests** and publishes one advisory comment. It never executes proposed code. With [optional fallback](automation.md#optional-fallback), each pass can make one additional submission after a confirmed rate-limit rejection.

1. Review the selected evidence, requirements and caller behavior.
2. Look independently for bugs and failure paths using the same evidence. This request cannot see the first response.
3. Verify the two sets of candidate findings against the evidence, remove duplicates and return a final assessment. The host checks citations and computes the verdict.

The [example caller](../examples/pr-review.yml) pins v2.3.0. The three-pass default and the `review_turns` input apply to this checkout. See the [migration guide](migrations.md) before upgrading.

| Mode | Mode-specific diff allowance | Suggested visible tokens per pass | Maximum accepted passes |
|---|---|---:|---:|
| Quick | Unlimited | 1,000 | 3 |
| Risk | Unlimited | 2,000 | 3 |
| Release | Unlimited | 4,000 | 3 |
| Deep | Unlimited | 6,000 | 3 |

With `auto` the host chooses a minimum mode from changed paths and patch content. A higher Risk or Release recommendation needs a valid changed-line citation and explanation. Diff size never sets depth.

**Target branch.** The reviewer resolves the target branch directly and compares its captured commit with the captured PR head, even when GitHub reports the same base on the PR. It reads base guidance from the captured target. [GitHub limits comparisons to 300 files](https://docs.github.com/en/rest/commits/commits#compare-two-commits). At that limit the reviewer reports `INCOMPLETE` without inference because the file list may be truncated.

**Freshness.** Before each paid request and comment write, the reviewer checks the live target and refreshes the PR twice. It finishes by checking the PR head, target name and eligibility. These separate API calls provide a best-effort check. A push can still arrive after a check or during the final read. Check the reviewed commit before relying on the result.

**Timing and failures.** All passes share a 600-second deadline by default. Analysis and publication jobs retain separate 25-minute and three-minute limits. Before each paid request, the reviewer checks that the PR is still open, ready and on the same head and base. A change or an unavailable freshness check stops the review without publishing. A model error stops the sequence. Partial reviews are never published. The usual incomplete diagnostic cannot replace a completed review of the same commits. Each eligible rerun can incur another charge.

## Unchanged reviews

Analysis compares a keyed fingerprint of the full comparison, live target branch and SHA, comparison merge base, trusted reviewer SHA, model settings, selected evidence (including ticket excerpts) and sampled check names and outcomes. A matching completed review without material gaps skips paid requests and publication. The summary names the previously reviewed head. An empty commit can qualify. The existing comment and CI snapshot still refer to the original commit. A skip makes no claim about the new head.

Any base movement triggers review because a change outside the PR diff can affect a dependency. New authorized dismissals, a missing or invalid marker, incomplete command scans, material gaps and provider failures also prevent reuse. A published diagnostic retains earlier finding history bound to its original evidence, while the failed attempt remains ineligible for a skip. A complete assessment of a deletion can qualify for reuse even though the deleted file has no head blob. The reviewer runs again when the input budget omits a criterion or changes whether the model sees sampled checks. Evidence reads still run.

Set `force_review: true` for a fresh assessment. This preserves applicable dismissals. Preview takes precedence and needs no history or inference key. Live history hints consume at most 6,000 additional bytes from remaining input space in the final pass. The summary reports their size separately.

## Keeping AI review costs under control

Start with [budget preview](automation.md#preview-without-inference) to see which changes fit. For a hard spending limit, configure controls at your provider. Check actual usage in the Actions summary and your provider’s billing dashboard.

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
| `force_review` | `false` | Request fresh inference even on a fingerprint match |

## Three caller configurations

Use one of these snippets inside the review job’s `with` block. Keep the caller’s existing model, endpoint, PR number and secrets. To preserve the manual preview checkbox in the [example caller](../examples/pr-review.yml), leave its `budget_preview` expression in place for live configurations.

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

## How the budgets interact

- **Diff selection.** Core instructions and the response contract come first, followed by the full eligible diff. Remaining space goes to explicit criteria, repository guidance, related code and tests, CI evidence, then docs and background. Omitted criteria stay Unverified. The comment still shows sampled checks separately. Under a real limit, the reviewer prioritizes consequential patches, complete hunks and line-aligned excerpts. Material omissions prevent CLEAR even at 100% eligible coverage.
- **Recovery.** Missing or truncated regular text patches can be reconstructed from merge-base and exact head blobs. The reviewer checks changed-line counts and applies the same redaction rules. Recovery allows 20 blob reads, 1 MiB each, 10 MiB total, and 60 seconds. Unsupported files or failed reconstruction leave visible gaps.
- **Input estimate.** Divide serialized UTF-8 message bytes by three and round up. The reviewer reserves the larger of the output reserve and output cap within the context window, then uses 90% of the smallest applicable input constraint. A window can be supplied independently. Estimates can differ from provider tokenization.
- **Model capacity.** Direct OpenAI `gpt-6.2-sol` uses a verified 1,050,000-token window and 922,000 input maximum. Other endpoints and models use caller settings. Without known capacity the reviewer warns and attempts the full eligible diff subject to explicit limits.
- **Response guidance.** Adaptive guidance adds 128 suggested tokens per criterion, up to an explicit output cap. Disabling guidance leaves capacity and review depth unchanged.

Responses uses `max_output_tokens` including reasoning. For Chat Completions the reviewer sends `max_completion_tokens` to `api.openai.com` and `max_tokens` to other compatible endpoints. Confirm support for the selected model. A tight cap can truncate a response before the model finishes its JSON. A rejected or truncated request never triggers an uncapped retry.

## Understanding API costs

Each request uses the same instructions and evidence prefix. Only the last message changes. The reviewer reserves up to 12,000 serialized bytes per candidate list, each at most 1/16 of a configured effective input budget in bytes. If that reserve prevents a usable patch from fitting, the reviewer fits the patch first and splits the remaining space equally between the two lists. It prioritizes Proven Critical and Proven High findings, then orders the rest by severity and confidence. It skips individual candidates that exceed the remaining space or the 1,500-character limit for any explanation, impact or fix. Dropped candidates and earlier material gaps prevent CLEAR.

Input and output limits apply per request. Preview estimates all passes at the reserved input size. Three-pass reviews using `gpt-6.2-sol` directly through OpenAI place an explicit cache breakpoint at the end of the shared PR evidence, before the task for each pass. Cache reuse depends on the model and routing. [OpenAI caching](https://developers.openai.com/api/docs/guides/prompt-caching) · [OpenRouter caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching)

The **Total** line sums input tokens, cache reads, cache writes, output tokens and estimated cost across all three passes. Cache reads and writes are included in input tokens. Each pass is priced separately before rounding the total. Missing usage or cache counts appear as unavailable. When only cache counts are missing, affected estimates state that they assume zero for the missing counts.

Live reviews estimate standard USD costs from returned token counts. Preview projects uncached input and an illustrative response without calling the model. The [OpenAI Sol rates](https://developers.openai.com/api/docs/models/gpt-6.2-sol) verified December 14, 2026 are $2 input, $0.10 cached input, $2.50 for 30-minute cache writes and $10 output per million tokens. Above 272,000 input tokens, double input and cache rates and multiply output by 1.5 for the full request. Reasoning tokens already included in output count once.

PR comments show standard estimates only. Actions summaries include the verification date and available OpenRouter USD credit charges. Anyone with Actions access can see those summaries. Unknown usage or pricing is unavailable. A timeout can still incur charges. Discounts, retention, service tiers and routing can change the actual bill.

At **illustrative** prices of $1 per million input tokens and $4 per million output tokens, 20,000 input tokens cost $0.020 and 2,000 output tokens cost $0.008. That totals **$0.028 per review** or **$2.80 for 100 similar reviews**. Reasoning, caching, provider routing and runner charges can change the actual bill.
