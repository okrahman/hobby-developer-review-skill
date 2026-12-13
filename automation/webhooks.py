"""Authenticated, short-lived snapshots for the two-run review protocol."""

import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .providers import endpoint


def cipher(config):
    from cryptography.fernet import Fernet

    return Fernet(config["REVIEW_STATE_KEY"].encode("ascii"))


def validate(config):
    url = endpoint(config["WEBHOOK_REGISTRATION_URL"])
    if not url.endswith("/register") or not config["WEBHOOK_REGISTRATION_TOKEN"].strip():
        raise ValueError("invalid registration settings")
    if not 1 <= int(config.get("BACKGROUND_TIMEOUT_MINUTES", "30")) <= 120:
        raise ValueError("invalid lifetime")
    cipher(config)


def fingerprint(providers):
    # repr excludes credentials. Never send a saved prompt to a changed destination.
    return hashlib.sha256(repr(providers).encode()).hexdigest()


def snapshot(config, providers, index, state, job):
    if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", job):
        raise ValueError("invalid job id")
    until = int(time.time()) + 60 * int(config.get("BACKGROUND_TIMEOUT_MINUTES", "30"))
    registration = dict(
        review_id=state.get("registration", {}).get("review_id") or uuid.uuid4().hex,
        job_type="response",
        job_id=job,
        repository=config["GITHUB_REPOSITORY"],
        run_id=config["GITHUB_RUN_ID"],
        run_attempt=config.get("GITHUB_RUN_ATTEMPT", "1"),
        pr_number=state["number"],
        provider_role=providers[index].role,
        attempt=index + 1,
        expires_at=datetime.fromtimestamp(until, timezone.utc).isoformat(),
    )
    saved = dict(
        state,
        registration=registration,
        fingerprint=fingerprint(providers),
        until=until,
    )
    blob = cipher(config).encrypt(json.dumps(saved, default=sorted).encode())
    Path(config["RUNNER_TEMP"], "review.enc").write_bytes(blob)
    with open(config["GITHUB_OUTPUT"], "a") as output:
        print("deferred=true", file=output)


def restore(config, providers, callback=None):
    from cryptography.fernet import InvalidToken

    validate(config)
    try:
        blob = Path(config["RUNNER_TEMP"], "review.enc").read_bytes()
        state = json.loads(cipher(config).decrypt(blob, ttl=3 * 3600))
    except InvalidToken:
        raise ValueError("invalid snapshot") from None
    reg = state["registration"]
    if (
        reg["repository"] != config["GITHUB_REPOSITORY"]
        or state["fingerprint"] != fingerprint(providers)
        or time.time() > state["until"] + 3600
    ):
        raise ValueError("expired or mismatched review")
    if callback is None:
        if reg["run_id"] != config["GITHUB_RUN_ID"]:
            raise ValueError("wrong submission run")
    elif any(
        reg[k] != callback.get(k)
        for k in (
            "review_id",
            "job_type",
            "job_id",
            "run_id",
            "run_attempt",
            "provider_role",
            "attempt",
        )
    ):
        raise ValueError("wrong callback")
    return state


def notify(send, config, reg, operation):
    url = endpoint(config["WEBHOOK_REGISTRATION_URL"]).removesuffix("/register")
    reply = send(
        url + "/" + operation,
        config["WEBHOOK_REGISTRATION_TOKEN"],
        reg,
        timeout=8,
        max_bytes=4096,
    )
    return isinstance(reply, dict) and reply.get("accepted") is True
