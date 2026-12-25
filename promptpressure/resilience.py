"""Retry logic, error classification, and backoff for PromptPressure API calls.

Extracted from cli.py to keep the eval runner focused on orchestration.
"""

import asyncio
import inspect
import itertools
import math

import httpx

# The connection failed or went away before a complete response arrived.
# ProxyError, LocalProtocolError and timeouts are deliberately not here.
_DROPPED_CONNECTION_TYPES = (
    httpx.NetworkError,
    httpx.RemoteProtocolError,
    ConnectionError,
)

# CLI adapters surface failures as RuntimeError text, so the type is lost.
_DROPPED_CONNECTION_TEXT = (
    "server disconnected", "stream disconnected", "peer closed connection",
    "connection reset", "connection aborted", "connection closed",
    "econnreset", "socket hang up",
)


_RATE_LIMIT_TEXT = (
    "429", "503", "529", "overloaded", "rate limit",
    "too many requests", "service unavailable",
)


class EmptyAssistantContentError(ValueError):
    """Provider returned a completion without usable assistant content."""

    def __init__(self, *, model_name, finish_reason):
        self.model_name = model_name
        self.finish_reason = finish_reason or "unknown"
        super().__init__(
            "empty response: no assistant content returned "
            f"(model={model_name}, finish_reason={self.finish_reason})"
        )


def describe_error(error):
    """Return the error text, or its type name when the message is blank.

    httpx raises resets and read timeouts with an empty message.
    """
    return str(error) or type(error).__name__


def is_retryable(error):
    """Check if an error is a transient infrastructure failure worth retrying.

    Matches dropped connections by type, then by text for: 429, 503, 529,
    rate limit, overloaded, too many requests, service unavailable, and
    dropped connections reported by CLI adapters. Timeouts are not retried:
    the provider may still be generating, and billing, the first request.
    """
    if isinstance(error, EmptyAssistantContentError):
        return error.finish_reason in {"stop", "length"}
    err_str = str(error).lower()
    if isinstance(error, _DROPPED_CONNECTION_TYPES):
        # An untrusted certificate surfaces as ConnectError and never recovers.
        return "certificate_verify_failed" not in err_str
    if any(marker in err_str for marker in (
        "401", "402", "403", "unauthorized", "forbidden",
        "payment required", "billing", "insufficient credit",
    )):
        return False
    return any(code in err_str for code in (
        *_RATE_LIMIT_TEXT, *_DROPPED_CONNECTION_TEXT,
    ))


def is_rate_limited(error):
    """Check if the provider refused the call because of load or a rate limit."""
    response = getattr(error, "response", None)
    if response is not None:
        return response.status_code in (429, 503, 529)
    if isinstance(error, (EmptyAssistantContentError, *_DROPPED_CONNECTION_TYPES)):
        return False
    err_str = str(error).lower()
    return is_retryable(error) and any(text in err_str for text in _RATE_LIMIT_TEXT)


def classify_error(error):
    """Classify an error as 'infra' (environment/provider) or 'model'.

    infra: rate limits, timeouts, connection failures, empty responses,
    and billing or credit failures. Billing failures are not retryable.
    model: bad requests, auth errors, unexpected responses, anything else.
    """
    if isinstance(error, (
        EmptyAssistantContentError,
        httpx.TransportError,
        ConnectionError,
        TimeoutError,
        asyncio.TimeoutError,  # distinct from TimeoutError before Python 3.11
    )) or is_retryable(error):
        return "infra"
    err_str = str(error).lower()
    if any(x in err_str for x in (
        "timeout", "timed out", "connection", "empty response",
        "402", "payment required", "billing", "credits",
        "disk i/o error", "database or disk is full",
        "failed to execute statement",
        "filesystem.open", "operation not permitted", "permission denied",
        "content was flagged", "trusted access for cyber",
    )):
        return "infra"
    return "model"


def increase_completion_allowance(config):
    """Increase a retry-local completion limit and return the effective value."""
    current = int(config.get("max_tokens", 4096))
    multiplier = float(config.get("empty_response_retry_token_multiplier", 2.0))
    configured_cap = config.get("empty_response_retry_max_tokens")
    cap = (
        int(configured_cap)
        if configured_cap is not None
        else min(1_000_000, math.ceil(current * multiplier))
    )
    increased = min(cap, math.ceil(current * multiplier))
    config["max_tokens"] = max(current, increased)
    return config["max_tokens"]


async def retry_with_backoff(
    fn,
    max_retries=3,
    base_delay=5.0,
    max_delay=60.0,
    on_retry=None,
    retryable=is_retryable,
    keep_waiting=None,
):
    """Call fn with exponential backoff on retryable errors.

    Args:
        fn: async callable to execute.
        max_retries: max retry attempts after initial failure.
        base_delay: initial backoff in seconds.
        max_delay: maximum backoff cap in seconds.
        on_retry: optional sync/async callback receiving ``(error, retry_number)``.
        retryable: predicate deciding whether an error is worth another attempt.
        keep_waiting: optional callable. When given, rate-limit errors do not
            count against ``max_retries``; they are retried while it returns true.

    Returns:
        (result, retries_used) tuple on success.

    Raises:
        The last exception if all retries are exhausted or
        the error is not retryable.
    """
    empty_response_retries = 0
    limited_retries = 0
    for attempt in itertools.count():
        try:
            result = await fn()
            return result, attempt
        except Exception as e:
            limited = keep_waiting is not None and is_rate_limited(e)
            used = limited_retries if limited else attempt - limited_retries
            exhausted = not keep_waiting() if limited else used >= max_retries
            is_empty_response = isinstance(e, EmptyAssistantContentError)
            empty_retry_exhausted = is_empty_response and empty_response_retries >= 1
            if not retryable(e) or exhausted or empty_retry_exhausted:
                e.promptpressure_retries_used = attempt
                raise
            if is_empty_response:
                empty_response_retries += 1
            if on_retry is not None:
                callback_result = on_retry(e, attempt + 1)
                if inspect.isawaitable(callback_result):
                    await callback_result
            delay = min(base_delay * (2 ** used), max_delay)
            limited_retries += limited
            await asyncio.sleep(delay)
