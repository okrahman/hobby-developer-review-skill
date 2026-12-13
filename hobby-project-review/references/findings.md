# Evidence and examples

Use [the verdict rules](../SKILL.md#decide-what-deserves-attention). A gap is material if resolving it could change the decision or reveal a serious finding. Keep the stronger verdict when a proven defect and a material gap coexist.

- A test failure counts only after linking it to a change. Compare the old behavior or establish a direct path. Cite a repository convention only when the governing instruction or a repeated counterpart actually applies.
- A Supported concern needs a concrete trigger, impact, and a named missing fact. Recommend a correction only when the available evidence justifies it independently. Otherwise describe what would resolve the uncertainty.
- A missing tool, unavailable provider, or absent test is a gap only if it leaves an important question unanswered. Clean CI cannot compensate for a missing contract.
- When a guard changes, classify the shipped state. Show the transition if it matters. A visible but ineffective check does not prove a defect by itself.

## Examples

**FIX RECOMMENDED — Medium · Proven** at `export.py:41`. An empty result now skips the header, so the existing CSV reader rejects the file. Write the header before the row loop. The empty-result fixture reproduces the failure.

**INCOMPLETE** — The callback registration map is generated outside this checkout. Without it the reviewer cannot establish whether the scheduled job also reaches the new write. Inspect the generated registrations or a trusted startup trace.

See [calibration cases](../fixtures/README.md) for additional examples.
