"""Provider-neutral generation. Only Unavailable permits another submission."""

import json
import re
import socket
import time
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from .diagnostics import ReviewFailure, classify, error_code, parse_chat, record_usage


class Unavailable(ReviewFailure):
    """The provider rejected the request or confirmed a service failure."""


def endpoint(url):
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
        or parts.port == 0
        or any(c.isspace() for c in url)
    ):
        raise ValueError("invalid endpoint")
    return url.rstrip("/")


@dataclass(frozen=True)
class Provider:
    role: str
    base: str
    model: str
    key: str = field(repr=False)
    responses: bool
    background: bool
    webhook: bool

    @classmethod
    def read(cls, config, prefix=""):
        def value(name, default=""):
            return config.get(prefix + name, default).strip()

        base = endpoint(value("API_BASE_URL"))
        fmt = value("API_FORMAT", "chat_completions")
        bg = value("BACKGROUND", "false").lower()
        mode = value("COMPLETION_MODE", "poll")
        responses = fmt == "responses"
        if (
            not value("MODEL")
            or not value("REVIEW_API_KEY")
            or fmt not in ("responses", "chat_completions")
            or bg not in ("true", "false")
            or mode not in ("poll", "webhook")
            or (bg == "true" and not responses)
            or (mode == "webhook" and bg != "true")
        ):
            raise ValueError("invalid provider configuration")
        return cls(
            "fallback" if prefix else "primary",
            base,
            value("MODEL"),
            value("REVIEW_API_KEY"),
            responses,
            bg == "true",
            mode == "webhook",
        )

    @property
    def mode(self):
        if self.webhook:
            return "webhook"
        return "poll" if self.background else "synchronous"

    def submit(self, send, prompt, data, timeout):
        body = {"model": self.model}
        if self.responses:
            path = "/responses"
            body.update(instructions=prompt, input=data)
            if self.background:
                body["background"] = True
        else:
            path = "/chat/completions"
            body["messages"] = [
                {"role": "system", "content": prompt},
                {"role": "user", "content": data},
            ]
        try:
            return send(self.base + path, self.key, body, timeout=timeout)
        except HTTPError as exc:
            if exc.code == 429:
                raise Unavailable("RATE_LIMITED") from exc
            raise
        except (URLError, ConnectionRefusedError, socket.gaierror) as exc:
            if isinstance(getattr(exc, "reason", exc), (ConnectionRefusedError, socket.gaierror)):
                raise Unavailable("PROVIDER_UNAVAILABLE") from exc
            raise

    def retrieve(self, send, job, timeout, cancel=False):
        if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", job):
            raise ValueError("invalid response id")
        url = self.base + "/responses/" + job
        result = (
            send(url + "/cancel", self.key, {}, timeout=timeout)
            if cancel
            else send(url, self.key, timeout=timeout)
        )
        if result["id"] != job:
            raise ValueError("mismatched response")
        return result

    def lookup(self, send, job):
        for delay in (0, 1, 2):
            if delay:
                time.sleep(delay)
            try:
                return self.retrieve(send, job, 15)
            except HTTPError as exc:
                if exc.code != 429 and not 500 <= exc.code < 600:
                    raise
            except OSError:
                pass
        raise OSError("retrieval unavailable")

    def poll(self, send, job, deadline, *, immediate=False):
        delay = 0 if immediate else 1
        while deadline - time.monotonic() > delay + 1:
            time.sleep(delay)
            delay = min(15, max(1, delay * 2))
            try:
                result = self.retrieve(send, job, min(15, max(1, deadline - time.monotonic())))
            except HTTPError as exc:
                if exc.code != 429 and not 500 <= exc.code < 600:
                    raise
                continue
            except OSError:
                continue
            if not pending(result):
                return result
        return self.retrieve(send, job, 5, cancel=True)

    def parse(self, response, summary):
        if not self.responses:
            return parse_chat(response, summary)
        record_usage(response.get("usage"), summary)
        code = error_code(response)
        if response["status"] == "failed" and code in ("server_error", "rate_limit_exceeded"):
            raise Unavailable(classify(0, code))
        reason = (response.get("incomplete_details") or {}).get("reason")
        if reason == "max_output_tokens":
            raise ReviewFailure("OUTPUT_TOKEN_LIMIT")
        if reason == "content_filter":
            raise ReviewFailure("MODEL_REFUSAL")
        if response["status"] != "completed" or response.get("error"):
            raise ReviewFailure(classify(0, code))
        texts = []
        for item in response["output"]:
            if item["type"] == "reasoning":
                continue
            if item["type"] != "message" or item.get("status", "completed") != "completed":
                raise ValueError("unexpected output")
            for part in item["content"]:
                if part["type"] == "refusal":
                    raise ReviewFailure("MODEL_REFUSAL")
                if part["type"] != "output_text":
                    raise ValueError("refusal or unexpected output")
                texts.append(part["text"])
        if not texts:
            raise ReviewFailure("MISSING_RESPONSE")
        return json.loads("".join(texts))


def pending(response):
    return response["status"] in ("queued", "in_progress")


def configured(config):
    providers = [Provider.read(config)]
    if any(config.get("FALLBACK_" + k) for k in ("MODEL", "API_BASE_URL", "REVIEW_API_KEY")):
        providers.append(Provider.read(config, "FALLBACK_"))
    return providers
