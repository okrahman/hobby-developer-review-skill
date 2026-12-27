"""Only fixed categories and numeric usage may leave the provider boundary."""

import json
from http.client import HTTPException
from urllib.error import HTTPError, URLError


class ReviewFailure(ValueError):
    def __init__(self, category, *, retry_after: float = 0.0):
        self.retry_after = retry_after
        self.category = category
        super().__init__(category)


def error_code(payload):
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        return payload["error"].get("code")
    return None


def classify(status, code):
    if code in ("context_length_exceeded", "context_window_exceeded", "context_limit_exceeded"):
        return "CONTEXT_LIMIT"
    if status in (401, 403) or code in ("invalid_api_key", "authentication_error"):
        return "AUTHENTICATION_FAILED"
    if status == 429 or code in ("rate_limit_exceeded", "insufficient_quota"):
        return "RATE_LIMITED"
    if status in (408, 504) or code == "timeout":
        return "PROVIDER_TIMEOUT"
    if status >= 500 or code in ("server_error", "service_unavailable"):
        return "PROVIDER_UNAVAILABLE"
    if status in (400, 404, 422) or code == "model_not_found":
        return "CONFIGURATION_ERROR"
    return "UNKNOWN_ERROR"


def provider_error(exc):
    if isinstance(exc, HTTPError):
        code = None
        try:
            code = error_code(json.loads(exc.read(16_384)))
        except (HTTPException, OSError, ValueError, RecursionError, TypeError):
            pass
        finally:
            exc.close()
        return classify(exc.code, code)
    if isinstance(getattr(exc, "reason", exc), TimeoutError):
        return "REQUEST_TIMEOUT"
    if isinstance(exc, (URLError, ConnectionError)):
        return "PROVIDER_UNAVAILABLE"
    if isinstance(exc, (json.JSONDecodeError, UnicodeError)):
        return "INVALID_JSON"
    return "UNKNOWN_ERROR"


def record_usage(usage, summary):
    if not isinstance(usage, dict):
        return
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "input_tokens",
        "output_tokens",
        "total_tokens",
    ):
        if type(usage.get(key)) is int:
            summary(f"- {key}: {usage[key]}")
    for key in ("completion_tokens_details", "output_tokens_details"):
        details = usage.get(key)
        if isinstance(details, dict) and type(details.get("reasoning_tokens")) is int:
            summary(f"- reasoning_tokens: {details['reasoning_tokens']}")
            break


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def invalid_constant(_value: str) -> None:
    raise ValueError("nonstandard JSON constant")


def strict_json(raw: str | bytes):
    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_constant)


def parse_chat(response, summary):
    if not isinstance(response, dict):
        raise ReviewFailure("INVALID_REVIEW_SCHEMA")
    record_usage(response.get("usage"), summary)
    if response.get("error"):
        raise ReviewFailure(classify(0, error_code(response)))
    if not response.get("choices"):
        raise ReviewFailure("MISSING_RESPONSE")
    if not isinstance(response["choices"], list) or not isinstance(response["choices"][0], dict):
        raise ReviewFailure("INVALID_REVIEW_SCHEMA")
    choice = response["choices"][0]
    if choice.get("finish_reason") == "length":
        raise ReviewFailure("OUTPUT_TOKEN_LIMIT")
    message = choice.get("message", {})
    if not isinstance(message, dict):
        raise ReviewFailure("INVALID_REVIEW_SCHEMA")
    if message.get("refusal") or choice.get("finish_reason") == "content_filter":
        raise ReviewFailure("MODEL_REFUSAL")
    if choice.get("finish_reason") != "stop":
        raise ReviewFailure("INVALID_REVIEW_SCHEMA")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ReviewFailure("INVALID_REVIEW_SCHEMA")
    if not content or not content.strip():
        raise ReviewFailure("MISSING_RESPONSE")
    try:
        return strict_json(content)
    except (ValueError, RecursionError):
        raise ReviewFailure("INVALID_JSON") from None


def warn(message, summary):
    print(f"::warning::{message}")
    summary(f"- Warning: {message}")
