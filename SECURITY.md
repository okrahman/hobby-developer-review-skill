# Security review and reporting

Use this checklist with the review rules in [AGENTS.md](AGENTS.md). The [privacy notes](README.md#privacy-and-troubleshooting) describe the data the hosted reviewer can send to its model provider.

## Review checklist

- **Trusted code and refs.** Check that privileged jobs load the reviewed reusable workflow and its code from a verified revision. Check manual dispatch against the full default-branch ref. Treat PR descriptions, diffs, workflow excerpts, issue text, and model output as untrusted evidence. The hosted reviewer analyzes proposed code without executing it.
- **Actors and permissions.** Check eligibility for the original run and its reruns. Verify that analysis has read access and that the separate publishing job has only the permissions it needs to update the advisory comment. Explicitly pass only required secrets and keep provider credentials out of the publishing job.
- **Provider and ticket data.** Trace code, guidance, CI results, and optional issue context to the configured provider. Use trusted endpoints, narrowly scoped credentials, and the configured Linear team allowlist. Treat redaction as best effort. Keep credentials, personal data, private ticket text, and raw provider errors out of public comments and logs.
- **Publication and concurrency.** Verify the live PR head and base immediately before publishing. Keep writes serialized per PR and confirm that reruns cannot replace a newer review from the same caller for those commits, even when another caller has refreshed the comment. Check that preview runs skip inference and publication.

## Report a vulnerability

Contact the maintainer through a private channel you already use. Share the affected revision, a brief description of the impact, and enough redacted evidence to investigate. Keep vulnerability details and credentials out of public issues, pull requests, and logs.
