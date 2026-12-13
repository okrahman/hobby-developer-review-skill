# Interactive reviews

Use the limits in [the mode table](../SKILL.md#choose-the-target-and-depth). Quick needs only an elapsed-time check. Treat minutes, checks and extra reviewers as ceilings. Reuse relevant CI for the same revision and finish as soon as the evidence supports a verdict. Reserve the final 15% for reporting, including on Quick. Prioritize the most consequential paths and identify any material gaps.

## Depth

**Risk.** Trace the changed input to a real consumer or durable effect. Check a failure, retry, or alternate entry point. Choose a test that distinguishes the proposed behavior from the old one.

**Release.** Include Risk checks. Identify what happens to existing data, old callers, mixed versions, and recovery after partial success. Check whether documented rollout assumptions match the artifact under review. Only require infrastructure the project uses. A successful review never authorizes deployment.

**Deep.** Follow the underlying mode and use the extra budget for independent failure paths, cross-component assumptions, and broader validation. Extra reviewers remain optional.

## Timer for Risk, Release, and Deep

Run the trusted installed helper with Python 3.10+ on a POSIX host. Record the start epoch before exploration. When escalating from Quick, pass that original epoch and the number of checks already used. Use a unique private directory per review and retain the absolute state path across shell calls.

```bash
start=$(date +%s)
state=$(mktemp -d)/clock.json
clock=/absolute/path/to/hobby-project-review/scripts/review_clock.py
python3 "$clock" start --mode risk --state "$state" --started "$start" --checks-used 0
python3 "$clock" status --state "$state"
python3 "$clock" check --state "$state"
```

Add `--minutes N` to start when the user gives a ceiling. Use `raise --mode release --state "$state"` for escalation, or `reviewer --state "$state"` before delegation. No reset on escalation. Run clock operations sequentially. Count checks and reviewers before launching them. Only proceed when `allowed` is true. Enforce the returned work time as an upper bound on each actual operation. The helper counts starts and time, it cannot terminate a process.

When work time runs out, stop gathering evidence and report. If clock support is unavailable, track time and counts manually. Mention a limitation only if it affects coverage. A timeout alone proves no code defect.
