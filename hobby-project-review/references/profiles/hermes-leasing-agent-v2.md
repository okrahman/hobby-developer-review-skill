# Hermes leasing assistant

Use only for the Hermes SMS leasing assistant. Check the governing AGENTS.md and RUNBOOK.md for current test boundaries.

**Risk.** Prioritize event processing, screening answer parsing, queued messages, retries, model routing, calendars, and feature flags.

**Release.** Include existing-data migrations, transport cutovers, newly reachable real-user actions, removed safeguards, and changes to eligibility or screening policy.

**Failure paths.** Start with the most relevant case. Could a duplicate event send twice, a provider succeed before rollback, a message reach the wrong lead, a property switch lose state, or an automated decision skip human escalation? Check for personal data in logs and whether an operator can recover an uncertain outcome.

Use the project's documented fixtures and simulated transports. Do not contact a lead or modify a live calendar. Ground policy findings in a verified applicable authority or an explicit project requirement. Identify unresolved applicability as a gap.
