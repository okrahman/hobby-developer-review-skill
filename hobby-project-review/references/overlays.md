# Specialist checks

Pick only questions relevant to the changed behavior. These checks never require another agent.

## Durable effects

Trace one operation through intent, persistence, dispatch, and recovery. What if the provider succeeds but the local transaction fails? Check duplicates, ambiguous outcomes, cancellation, retry, and existing data. Use fake providers or isolated fixtures.

## Trust and privacy

Check what crosses the changed trust boundary, which identity owns the operation, and whether data stays within its intended audience. Check logging, retention, and validation of model or user input. Never print sensitive values.

## Consequential decisions

For eligibility, notices, or other high-impact statements, identify an applicable authoritative rule or approved project contract. Check scope, missing inputs, deterministic escalation, and traceability. Missing authority is uncertainty. Avoid inventing a requirement or claiming compliance.

## Rollout

Check mixed versions, migration order, recovery, and safe defaults only where relevant. If flags exist, compare enabled, disabled, and unavailable states. Never change a live flag. Identify any material assumptions about runtime state.

## Guard-aware impact

Trace the changed symbol through direct consumers to the consequential entry point or the [domain equivalent](domains.md). Check sibling paths independently. Cite exact guard sites or where you established their absence. Classify only proven paths.

- SAFE means isolated from consequential effects.
- GATED means a check directly controls the consequential behavior.
- TRANSITIVE means every proven consequential caller must pass an upstream guard.
- UNGATED means at least one consequential path lacks a required checkpoint or reaches the effect directly. This may be intentional.

Keep UNKNOWN separate for missing wiring or unresolved paths. Show a short chain when helpful. Neither reachability nor uncertainty determines severity.
