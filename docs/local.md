# Local reviews

[Back to the quickstarts](../README.md)

## Interactive reviews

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

Reserve the final 15% for reporting, including any material gaps. Quick uses the agent’s timer. The [review clock](../hobby-project-review/references/modes.md) tracks time and allowances for other modes. The host enforces command timeouts and determines local billing.

## Maintain your local copy

```bash
cd ~/Documents/hobby-developer-review-skill
git pull --ff-only
./scripts/sync-local.sh --dry-run
./scripts/sync-local.sh
```

Edit the canonical checkout. The full offline suite uses PyYAML (Ubuntu package `python3-yaml`). Run `python3 -m unittest discover -s tests -v`, inspect `git diff`, commit selected changes, and push to a repository you control. Sync again to refresh the installed copies. The local installs do not update automatically.

## Project profiles

A [profile](../hobby-project-review/references/profiles/README.md) adds project-specific priorities. For example, [Hermes](../hobby-project-review/references/profiles/hermes-leasing-agent-v2.md) focuses on duplicate deliveries, recovery after partial failures, and important screening decisions. The repository name `hermes_leasing_agent_v2` resolves to `hermes-leasing-agent-v2.md`. No profile is required. Keep secrets and private operational details out of public profiles.
