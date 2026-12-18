# Maintaining Hobby Developer Review

This repository ships a local skill and a reusable GitHub Actions reviewer.
The advisory workflow that reviews this repository pins the immutable shared
revision `a11f3d13836ca245960e5cd9b5833fd727fc6862`.
Its comment describes the PR using that pinned reviewer. It does not demonstrate
that the proposed reviewer works.

## Code Review Rules

Review the reviewer independently. For a changed contract, follow a concrete
caller or fixture through to the result a maintainer would see. Use the
[security model](SECURITY.md) for changes involving data access or authority.

### Review accuracy

- Flag paths that turn a material evidence gap into `CLEAR`. For example, if
  the host discards a finding because its citation falls outside the supplied
  patch, the missing evidence must still affect the decision. An unavailable
  optional check alone does not establish a failed build.
- Trace changes to model fields through prompt construction, validation,
  verdict calculation and the posted comment. A field accepted by the prompt
  but silently dropped by the renderer can hide a finding. The host owns the
  verdict. Interactive reviews may run checks that static reviews cannot.

### Caller compatibility and cost

- Check a previously valid caller with new inputs omitted. Flag newly required
  secrets, changed defaults or renamed outputs that break existing workflows
  without a migration path. Compare the reusable workflow with the public
  examples, including callers that disable ticket retrieval.
- Check the hosted default of three sequential requests and the one-pass
  override. Only synthesis may see earlier findings. Flag retries or changes
  that let preview invoke the model or update a comment. Preview may fetch
  optional context. Check that expanded context still respects its own limits.
  Check that positive `max_output_tokens` values reach the provider unchanged
  and that zero or omitted values use the provider default. Neither prompt
  suggestions nor output limits guarantee a dollar ceiling.

### Publication order

- Check the sequence where caller A publishes, caller B refreshes the same
  comment, then an older run of A finishes. For the same head and base, B's
  update must preserve A's newer run number. Run numbers from different
  callers are independent. A manual replay may legitimately review a new
  commit pair. Provider failures must never supersede completed assessments
  of the same commits. Coverage-limited assessments count as completed.

### Portable installations

- Check that a repository-specific profile cannot change reviews for an
  unrelated repository. Keep general rules in the distributed skill.
- Flag sync changes that remove personal notes, retire modified legacy files
  or write during `--dry-run`. Updating a managed copy from the canonical
  skill is expected, including supported legacy metadata layouts.

## Development

Edit the canonical [skill](hobby-project-review/SKILL.md) in this checkout.
The hosted implementation lives in `automation/`. Its [reusable workflow](.github/workflows/review.yml)
defines the downstream interface. Update affected examples and migration
notes when that interface changes.

Use synthetic fixtures and mocked services. Run
`python3 -m unittest discover -s tests -v -b` for offline regressions.
For installer changes, check `bash -n scripts/sync-local.sh` and preview
with `bash scripts/sync-local.sh --dry-run`. For workflow changes, see
[CI](.github/workflows/test.yml) for lint and caller eligibility tests.
