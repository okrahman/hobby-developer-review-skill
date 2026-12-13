# Resume background reviews with Cloud Run

This guide defines the interface for a receiver you operate. This repository supplies the two GitHub workflows and no GCP deployment. Ordinary requests and background polling need no receiver. Batch jobs are outside this release.

## Set up the receiver

1. Deploy your HTTPS service following [Cloud Run webhook hosting](https://docs.cloud.google.com/run/docs/triggering/webhooks). Expose a provider event route and the two Actions routes below. Use application-level authentication on each. Actions sends a static bearer token, so a route requiring a Google identity token alone won't work.
2. In each provider project, configure its event destination and signing secret. For OpenAI subscribe to [response.completed, response.failed, response.cancelled and response.incomplete](https://developers.openai.com/api/reference/resources/webhooks/methods/create). Verify the original request bytes and headers with the [provider's verifier](https://developers.openai.com/api/docs/guides/webhooks) before parsing. Discard event content after extracting identifiers. Never use a repository name or URL from a provider event for routing.
3. Install a dedicated GitHub App only on participating repositories. GitHub requires **Contents write** to [create a repository dispatch](https://docs.github.com/en/rest/repos/repos#create-a-repository-dispatch-event). Use an installation token for the destination repository. Keep the App key, provider signing secrets and per-repository registration tokens in Secret Manager. The receiver needs no inference key, state key, PR diff or ticket data.
4. Use durable storage such as Firestore for registrations, unmatched early events, delivery retries and atomic claims. Bind registration credentials to a repository and map each repository and provider role to its expected event source. Match on source and job ID, reject conflicting mappings and deduplicate event IDs. Acknowledge events after durable enqueueing. Schedule an expiry check for every unclaimed registration, even after a successful dispatch. Cloud Run instances may stop between requests.

## Configure the calling repository

Copy one complete [webhook](../examples/pr-review-webhook.yml), [mixed](../examples/pr-review-mixed.yml) or [dual webhook](../examples/pr-review-dual-webhook.yml) caller onto the default branch. Pin both referenced workflows to the same published revision. Keep the restore job's `actions: read` permission separate from the review job.

- Configure primary and optional fallback URLs, models and credentials as in the [provider guide](../README.md#provider-settings).
- Set the Actions variable `WEBHOOK_REGISTRATION_URL` to the full HTTPS URL ending in `/register`. Set the secret `WEBHOOK_REGISTRATION_TOKEN` to the repository's registration token.
- Generate a fresh secret `REVIEW_STATE_KEY` per repository with `python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` in a private terminal. Keep it stable until outstanding reviews finish. Webhook jobs and offline tests use Python's `cryptography` package via Ubuntu's system Python.
- Set `background_timeout_minutes` to an integer from 1 to 120, default 30 per asynchronous attempt. Choose a deadline within the provider's result availability period. Events should trigger immediate retrieval. An expired result cannot be reconstructed.

A queued or running response produces an encrypted Fernet snapshot with the original evidence, prompt, citations, checks, budgets, revision IDs and provider configuration fingerprint. API credentials are excluded. Actions retains the encrypted artifact and its callback copy for one day. Restoration allows an hour of delivery grace after the deadline. Changing the state key or provider configuration invalidates pending work.

## Actions to Cloud Run

Support both `POST /register` and `POST /claim` at the same URL prefix. Require `Authorization: Bearer <repository token>` and JSON. Return HTTP 200 with a JSON boolean field `accepted` within eight seconds. Keep replies under 4 KiB. Both routes receive this shape.

```json
{
  "review_id": "683bdc005b0b4c88854713cf75a23e02",
  "job_type": "response",
  "job_id": "resp_123",
  "repository": "owner/repository",
  "run_id": "123456789",
  "run_attempt": "1",
  "pr_number": 42,
  "provider_role": "primary",
  "attempt": 1,
  "expires_at": "2026-12-13T15:30:00+00:00"
}
```

**Register** returns `{"accepted":true}` after persisting the exact mapping. Accept identical retries idempotently. Reconcile any event that arrived before registration. The provider attempt is 1 for primary or 2 for fallback. A fallback can be the first registered job. It may also reuse the logical review ID with a new job and run ID after a primary claim. GitHub's run attempt is a separate string used to select the uploaded artifact.

**Claim** atomically consumes the matching unclaimed registration once. Return `{"accepted":false}` for a replay or superseded attempt. Permit expiry recovery during the grace period. Keep claim records through that period. A claim authorizes one processing attempt, including at most one fallback submission. It precedes publication. After a crash following a claim, inspect the Actions run before starting a fresh review. Never automatically reset claims.

## Cloud Run to Actions

For each terminal event or unresolved expiry, send the following to `POST /repos/{owner}/{repo}/dispatches` using the registered repository. Copy fields exactly from registration. Use the same wakeup for all outcomes. The workflow independently checks the provider's status.

```json
{
  "event_type": "hobby_review_completed",
  "client_payload": {
    "review_id": "683bdc005b0b4c88854713cf75a23e02",
    "job_type": "response",
    "job_id": "resp_123",
    "run_id": "123456789",
    "run_attempt": "1",
    "provider_role": "primary",
    "attempt": 1
  }
}
```

Retry unsuccessful dispatches with backoff. HTTP 204 means GitHub accepted the event. The restore job copies the encrypted artifact from the registered run. The reviewer checks the snapshot against the callback and repository, verifies the current PR revisions, retrieves the original response and claims the attempt before acting. The publisher checks both revisions again. The default branch must contain the [repository_dispatch trigger](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#repository_dispatch).

## Recovery and verification

- If upload or registration fails, Actions polls the original job within its remaining time. It suppresses a second submission because a registration acknowledgement may have been lost.
- On early delivery or transient retrieval failure, keep the expiry dispatch scheduled. At expiry a pending job receives a cancellation request. Uncertain outcomes never trigger another generation. A claim outage prevents publication, so retry the dispatch once the receiver recovers.
- Inspect the run summary for route, recovery and usage. A missing callback, rejected snapshot or closed or changed PR can leave no new comment. Check registration and dispatch delivery before manually rerunning.
- In a test repository, use a small PR with synthetic evidence. Verify the first run exits after registration, the callback updates one comment, duplicate dispatches cannot trigger another fallback, and a changed head prevents publication. Confirm a synchronous review generates no receiver traffic.
