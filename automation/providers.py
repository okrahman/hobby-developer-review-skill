"""One paid submission per pass. Only a primary POST rejection can switch routes."""

import math
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http.client import HTTPException, IncompleteRead
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .diagnostics import (
    ReviewFailure,
    classify,
    error_code,
    parse_chat,
    provider_error,
    record_usage,
    strict_json,
)
from .pass_journal import PassJournal, digest

Endpoint = tuple[str | None, int, str]
ResponseKey = tuple[Endpoint, str]


# https://developers.openai.com/api/docs/guides/background
DISCOUNT_MODELS = frozenset(
    {"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"}
)


@dataclass(frozen=True, kw_only=True)
class WindowedReview:
    """Trusted supervisor opt-in only. No environment or workflow switch.

    Each enabled background route independently defaults to 2h on Standard.
    The supervisor must atomically claim (endpoint, response ID) for the
    supplied owner digest on create, and only verify existing ownership on
    resume. Share the index across workers, generations and restarts.
    """

    repository_id: int
    generation: int
    claim_response: Callable[[ResponseKey, str, bool], bool] = field(repr=False)
    primary: str = "2h"
    fallback: str = "2h"

    def __post_init__(self) -> None:
        if any(
            type(n) is not int or n <= 0 for n in (self.repository_id, self.generation)
        ) or not callable(self.claim_response):
            raise ReviewFailure("CONFIGURATION_ERROR")


def flag(config, name: str) -> bool:
    value = str(config.get(name, "false")).lower()
    if value not in ("true", "false"):
        raise ReviewFailure("CONFIGURATION_ERROR")
    return value == "true"


def response_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise ReviewFailure("INVALID_RESPONSE_ID")
    return value


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ReviewFailure("REQUEST_TIMEOUT")
    return seconds


def wait_within_deadline(delay: float, deadline: float) -> None:
    if delay >= remaining(deadline):
        raise ReviewFailure("REQUEST_TIMEOUT")
    if delay:
        time.sleep(delay)
        remaining(deadline)


def checked_response(route, response, turn: int, journal: PassJournal | None, decode, validate):
    """Check identity before the review can consume findings, gaps or history."""
    answer = decode(route, response) if decode else route.parse(response, lambda _: None)
    fingerprint = journal.check_answer(turn, answer) if journal else None
    if validate:
        validate(answer)
    # Standalone polling still returns the provider envelope.
    return (answer if decode else response), fingerprint


def rejected(exc: HTTPError) -> bool:
    """Require an unambiguous rate-limit error envelope from the primary."""
    try:
        raw = exc.read(16_385)
        missing = getattr(exc.fp, "length", None)
        if len(raw) > 16_384 or (isinstance(missing, int) and missing > 0):
            return False
        body = strict_json(raw)
        if not isinstance(body, dict) or set(body) != {"error"}:
            return False
        error = body["error"]
        # Unknown extensions (including nested job details) cannot prove rejection.
        return (
            isinstance(error, dict)
            and error.get("code") == "rate_limit_exceeded"
            and error.keys() <= {"code", "message", "param", "type"}
            and error.get("type")
            in (None, "tokens", "requests", "rate_limit_exceeded", "rate_limit_error")
            and all(value is None or isinstance(value, str) for value in error.values())
        )
    except (HTTPException, OSError, ValueError, TypeError, RecursionError):
        return False
    finally:
        exc.close()


def retry_after(exc: HTTPError) -> float:
    value = exc.headers.get("Retry-After", "").strip() if exc.headers else ""
    if not value:
        return 0
    if re.fullmatch("[0-9]+", value):
        seconds = float(value)
        if not math.isfinite(seconds):
            raise ReviewFailure("INVALID_RETRY_AFTER")
        return seconds
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        raise ReviewFailure("INVALID_RETRY_AFTER") from None


@dataclass(frozen=True)
class Provider:
    base: str
    model: str
    key: str = field(repr=False)
    responses: bool
    background: bool
    turns: int
    completion_window: str | None = None

    def __post_init__(self) -> None:
        if self.completion_window is not None and (
            self.background is not True
            or self.responses is not True
            or self.base != "https://api.openai.com/v1"
            or self.completion_window not in ("soonest", "2h", "8h")
            or (self.discounted and self.model not in DISCOUNT_MODELS)
        ):
            raise ReviewFailure("CONFIGURATION_ERROR")

    @property
    def window_seconds(self) -> int:
        return {"2h": 7200, "8h": 28800}.get(self.completion_window or "", 0)

    @property
    def discounted(self) -> bool:
        return self.window_seconds > 0

    @classmethod
    def read(
        cls, config, prefix: str = "", *, windowed: WindowedReview | None = None
    ) -> "Provider":
        base = config.get(prefix + "API_BASE_URL", "").rstrip("/")
        model = config.get(prefix + "MODEL", "")
        key = config.get(prefix + "REVIEW_API_KEY", "")
        fmt = config.get(prefix + "API_FORMAT", "chat_completions")
        background = flag(config, prefix + "BACKGROUND")
        try:
            parts = urlsplit(base)
            port = parts.port
        except ValueError:
            raise ReviewFailure("CONFIGURATION_ERROR") from None
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.query
            or parts.fragment
            or port == 0
            or any(c.isspace() for c in base)
            or not model.strip()
            or not key.strip()
            or fmt not in ("responses", "chat_completions")
            or (background and fmt != "responses")
        ):
            raise ReviewFailure("CONFIGURATION_ERROR")
        window = None
        if windowed is not None:
            window = windowed.fallback if prefix else windowed.primary
            if (
                prefix not in ("", "FALLBACK_")
                or not isinstance(window, str)
                or config.get(prefix + "COMPLETION_WINDOW", window) != window
                or (
                    prefix + "SERVICE_TIER" in config
                    and (window == "soonest" or config[prefix + "SERVICE_TIER"] != "default")
                )
                or flag(config, prefix + "STREAM")
            ):
                raise ReviewFailure("CONFIGURATION_ERROR")
        return cls(
            base,
            model,
            key,
            fmt == "responses",
            background,
            int(config.get("REVIEW_TURNS", 3)),
            window,
        )

    @property
    def endpoint(self) -> Endpoint:
        parts = urlsplit(self.base)
        return parts.hostname, parts.port or 443, parts.path

    @property
    def settings(self) -> dict:
        settings = {"API_BASE_URL": self.base, "MODEL": self.model}
        if self.completion_window is not None:
            settings["COMPLETION_WINDOW"] = self.completion_window
            if self.discounted:
                settings["SERVICE_TIER"] = "default"
        return settings

    def submit(self, send, prompt: str, data: str, suffix: str, output_limit: int, timeout: float):
        messages: list[dict] = [{"role": "user", "content": data}]
        body: dict = {"model": self.model}
        if suffix:
            if (
                self.turns == 3
                and self.base == "https://api.openai.com/v1"
                and self.model == "gpt-6.2-sol"
            ):
                body["prompt_cache_options"] = {"mode": "explicit"}
                messages[0]["content"] = [
                    {
                        "type": "input_text" if self.responses else "text",
                        "text": data,
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ]
            messages.append({"role": "user", "content": suffix})
        if self.responses:
            path = "/responses"
            body.update(instructions=prompt, input=messages, store=False)
            if self.background:
                body["background"] = True
            if self.completion_window is not None:
                body["background_options"] = {"completion_window": self.completion_window}
                if self.discounted:
                    body["service_tier"] = "default"
                    body["stream"] = False
            field_name = "max_output_tokens"
        else:
            path = "/chat/completions"
            body["messages"] = [{"role": "system", "content": prompt}, *messages]
            field_name = (
                "max_completion_tokens"
                if urlsplit(self.base).hostname == "api.openai.com"
                else "max_tokens"
            )
        if output_limit:
            body[field_name] = output_limit
        return send(self.base + path, self.key, body, timeout=timeout)

    def check(self, result, job: str) -> str:
        if (
            not isinstance(result, dict)
            or result.get("id") != job
            or result.get("model") != self.model
        ):
            raise ReviewFailure("RESPONSE_MISMATCH")
        status = result.get("status")
        details = result.get("incomplete_details")
        if details is not None and not isinstance(details, dict):
            raise ReviewFailure("INVALID_REVIEW_SCHEMA")
        if status == "incomplete":
            if not isinstance(details, dict) or not isinstance(details.get("reason"), str):
                raise ReviewFailure("INVALID_REVIEW_SCHEMA")
            if details.get("reason") == "max_output_tokens":
                raise ReviewFailure("OUTPUT_TOKEN_LIMIT")
            if details.get("reason") == "content_filter":
                raise ReviewFailure("MODEL_REFUSAL")
        if (
            status not in ("queued", "in_progress", "completed")
            or result.get("error") is not None
            or result.get("incomplete_details") is not None
        ):
            raise ReviewFailure(classify(0, error_code(result)))
        return status

    def retrieve(self, send, job: str, timeout: float):
        """One GET for supervisors that already own a durable pass ledger."""
        url = self.base + "/responses/" + response_id(job)
        result = send(url, self.key, timeout=timeout)
        self.check(result, job)
        return result

    def poll(
        self,
        send,
        job: str,
        deadline: float,
        turn: int,
        journal: PassJournal | None,
        *,
        resume: bool,
        decode=None,
        validate=None,
        probe=False,
    ):
        """A persisted handle only opens the GET path, including after a restart.

        A probe charges one read and records its status. It never accepts an answer.
        """
        delay = 0.0 if resume else 2.0
        failures = 0
        if journal:
            failures, wait = journal.poll_state(turn)
            delay = max(delay, wait)
        for attempt in range(60):
            wait_within_deadline(delay, deadline)
            delay = min(15.0, 2 ** min(4, attempt + 2) + random.uniform(0, 0.5))
            remaining(deadline)
            if journal:
                journal.before_read(turn)
            try:
                result, retry = self._poll_once(send, job, min(10, remaining(deadline)))
                completed = result is not None and result["status"] == "completed"
                if completed and not probe:
                    parsed, fingerprint = checked_response(
                        self, result, turn, journal, decode, validate
                    )
            except ReviewFailure as exc:
                # A known failure is not an interrupted read. Commit its fixed
                # diagnostic without refunding the GET or resetting prior failures.
                if journal:
                    journal.after_read(
                        turn, failures, 0, retry_after=exc.retry_after, error=exc.category
                    )
                raise
            failures = failures + 1 if result is None else 0
            # Spread pending reads over the provider window. Leave headroom
            # within the 60-read cap for the initial probe and transient errors.
            if result is not None and self.discounted:
                delay = self.window_seconds / 48
                if journal:
                    delay = journal.pending_delay(turn, delay)
            delay = 0.0 if completed else max(delay, retry)
            if journal:
                journal.after_read(
                    turn,
                    failures,
                    delay,
                    answer_digest=fingerprint if completed and not probe else None,
                    retry_after=retry,
                )
            remaining(deadline)
            if completed and not probe:
                return parsed
            if failures >= 3:
                raise ReviewFailure("PROVIDER_UNAVAILABLE")
            if probe:
                # Keep the restored rebuild read when this session cannot use it.
                if delay >= remaining(deadline):
                    raise ReviewFailure("REQUEST_TIMEOUT")
                return None
        raise ReviewFailure("POLL_LIMIT")

    def _poll_once(self, send, job: str, timeout: float):
        """Return (response, minimum delay). Only transient failures return no response."""
        try:
            return self.retrieve(send, job, timeout), 0.0
        except HTTPError as exc:
            if exc.code == 429 or 500 <= exc.code < 600:
                try:
                    return None, retry_after(exc)
                finally:
                    exc.close()
            if exc.code in (401, 403):
                try:
                    raise ReviewFailure(
                        "AUTHENTICATION_FAILED", retry_after=retry_after(exc)
                    ) from None
                finally:
                    exc.close()
            if exc.code in (404, 410):
                exc.close()
                raise ReviewFailure("MISSING_RESPONSE") from None
            raise ReviewFailure(provider_error(exc)) from None
        except (OSError, IncompleteRead):
            return None, 0.0
        except ReviewFailure:
            raise
        except ValueError as exc:
            raise ReviewFailure(provider_error(exc)) from None

    def parse(self, response, summary):
        if not self.responses:
            return parse_chat(response, summary)
        if not isinstance(response, dict) or not isinstance(response.get("output"), list):
            raise ReviewFailure("INVALID_REVIEW_SCHEMA")
        record_usage(response.get("usage"), summary)
        phased = False
        texts = []
        final = []
        for item in response["output"]:
            if not isinstance(item, dict) or item.get("status", "completed") != "completed":
                raise ReviewFailure("INVALID_REVIEW_SCHEMA")
            if item.get("type") == "reasoning":
                continue
            if (
                item.get("type") != "message"
                or item.get("role") != "assistant"
                or item.get("status") != "completed"
                or not isinstance(item.get("content"), list)
                or not item["content"]
            ):
                raise ReviewFailure("INVALID_REVIEW_SCHEMA")
            phase = item.get("phase")
            if phase not in (None, "final_answer", "commentary"):
                raise ReviewFailure("INVALID_REVIEW_SCHEMA")
            phased |= phase is not None
            for part in item["content"]:
                if not isinstance(part, dict):
                    raise ReviewFailure("INVALID_REVIEW_SCHEMA")
                if part.get("type") == "refusal":
                    raise ReviewFailure("MODEL_REFUSAL")
                if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                    raise ReviewFailure("INVALID_REVIEW_SCHEMA")
                if phase == "final_answer":
                    final.append(part["text"])
                elif phase is None:
                    texts.append(part["text"])
        if phased:
            if texts:  # Unlabelled text could itself carry findings. Do not discard it.
                raise ReviewFailure("INVALID_REVIEW_SCHEMA")
            texts = final
        if not texts:
            raise ReviewFailure("MISSING_RESPONSE")
        try:
            return strict_json("".join(texts))
        except (ValueError, RecursionError):
            raise ReviewFailure("INVALID_JSON") from None


def generate(
    routes: list[Provider],
    submit,
    send,
    prompt: str,
    data: str,
    suffix: str,
    output_limit: int,
    deadline: float,
    turn: int,
    journal: PassJournal | None,
    fresh,
    seen: set[ResponseKey],
    decode=None,
    validate=None,
    *,
    windowed: WindowedReview | None = None,
):
    if windowed is not None:
        if (
            journal is None
            or not journal.binding
            or any(
                route.completion_window != (windowed.fallback if index else windowed.primary)
                for index, route in enumerate(routes)
            )
        ):
            raise ReviewFailure("CONFIGURATION_ERROR")
    elif any(route.completion_window is not None for route in routes):
        raise ReviewFailure("CONFIGURATION_ERROR")

    def owned(index: int, job: str, turn: int, *, resume: bool) -> ResponseKey:
        # Reconstruct ownership on replay before polling or accepting any output.
        key = (routes[index].endpoint, job)
        if key in seen:
            raise ReviewFailure("RESPONSE_MISMATCH")
        if windowed is not None and journal is not None:
            owner = digest((journal.binding, turn, index))
            if windowed.claim_response(key, owner, resume) is not True:
                raise ReviewFailure("RESPONSE_MISMATCH")
        return key

    if journal:
        # Wait before creating an intent. An interrupted wait has spent nothing.
        wait = journal.create_wait(turn)
        if wait:
            wait_within_deadline(wait, deadline)
            if not fresh():
                return None
    saved = journal.reserve(turn, (prompt, data, suffix, output_limit)) if journal else None
    if journal and saved and saved[1]:
        index, job = saved
        seen.add(owned(index, job, turn, resume=True))
        if journal.probe:
            # Restarts spent the rebuild reads of an earlier pass. One charged read
            # of the saved later job restores one. Its own turn accepts the answer
            # after the earlier digests and its evidence fingerprint match.
            later, other, waiting = journal.probe
            if other not in range(len(routes)):
                raise ReviewFailure("REVIEW_MISMATCH")
            owned(other, waiting, later, resume=True)
            routes[other].poll(send, waiting, deadline, later, journal, resume=True, probe=True)
            journal.probe = None
        route = routes[index]
        return route, route.poll(
            send, job, deadline, turn, journal, resume=True, decode=decode, validate=validate
        )

    first = saved[0] if saved else 0  # A refused primary is never posted again.
    if first not in range(len(routes)):
        raise ReviewFailure("REVIEW_MISMATCH")
    for index, route in enumerate(routes):
        if index < first:
            continue
        if index:
            if journal:
                wait_within_deadline(journal.route_wait(index), deadline)
            if not fresh():
                return None
        timeout = remaining(deadline)
        if journal:
            journal.submitting(turn, index, route.window_seconds)
        try:
            result = submit(route, prompt, data, suffix, output_limit, timeout)
        except HTTPError as exc:
            # Only a rejected POST, never a GET or an accepted/ambiguous job.
            if exc.code == 429 and index == 0 and len(routes) == 2:
                if rejected(exc):
                    if journal:
                        try:
                            retry = retry_after(exc)
                        except ReviewFailure as unknown:
                            journal.primary_rejected(turn, 0, unknown.category)
                            raise
                        journal.primary_rejected(turn, retry)
                    continue
                raise ReviewFailure("RATE_LIMITED") from None
            raise ReviewFailure(provider_error(exc)) from None
        except (OSError, ValueError) as exc:
            raise ReviewFailure(provider_error(exc)) from None
        if route.responses:
            job = response_id(result.get("id") if isinstance(result, dict) else None)
            seen.add(owned(index, job, turn, resume=False))
            if journal:
                journal.accepted(turn, index, job)
            try:
                completed = route.check(result, job) == "completed"
                if completed:
                    parsed, fingerprint = checked_response(
                        route, result, turn, journal, decode, validate
                    )
            except ReviewFailure as exc:
                if journal:
                    journal.finish_create(turn, exc.category)
                raise
            if not completed:
                if not route.background:
                    raise ReviewFailure("MISSING_RESPONSE")
                return route, route.poll(
                    send,
                    job,
                    deadline,
                    turn,
                    journal,
                    resume=False,
                    decode=decode,
                    validate=validate,
                )
            if journal:
                journal.finish_create(turn, answer_digest=fingerprint)
        else:
            parsed, _ = checked_response(route, result, turn, journal, decode, validate)
        remaining(deadline)
        return route, parsed
    raise ReviewFailure("CONFIGURATION_ERROR")
