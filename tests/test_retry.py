"""Tests for retry logic, error classification, and retryable detection in cli.py."""
import pytest
import asyncio
import httpx
from unittest.mock import AsyncMock, patch

from promptpressure.resilience import is_retryable as _is_retryable, classify_error as _classify_error, retry_with_backoff as _retry_with_backoff
from promptpressure import resilience


# ---------------------------------------------------------------------------
# _is_retryable
# ---------------------------------------------------------------------------

class TestIsRetryable:
    @pytest.mark.parametrize("finish_reason", ["stop", "length"])
    def test_known_empty_completion_reasons_are_retryable(self, finish_reason):
        error = resilience.EmptyAssistantContentError(
            model_name="candidate/model",
            finish_reason=finish_reason,
        )

        assert _is_retryable(error) is True

    def test_unknown_empty_completion_reason_is_not_retryable(self):
        error = resilience.EmptyAssistantContentError(
            model_name="candidate/model",
            finish_reason="unknown",
        )

        assert _is_retryable(error) is False

    def test_429_is_retryable(self):
        assert _is_retryable(Exception("Client error '429 Too Many Requests'")) is True

    def test_503_is_retryable(self):
        assert _is_retryable(Exception("Server error '503 Service Unavailable'")) is True

    def test_529_is_retryable(self):
        assert _is_retryable(Exception("Server error '529 Overloaded'")) is True

    def test_rate_limit_text_is_retryable(self):
        assert _is_retryable(Exception("rate limit exceeded")) is True

    def test_overloaded_is_retryable(self):
        assert _is_retryable(Exception("The server is overloaded")) is True

    def test_too_many_requests_is_retryable(self):
        assert _is_retryable(Exception("too many requests, please slow down")) is True

    def test_service_unavailable_is_retryable(self):
        assert _is_retryable(Exception("service unavailable temporarily")) is True

    @pytest.mark.parametrize(
        "message",
        [
            "401 Unauthorized: rate limit service unavailable",
            "403 Forbidden: provider overloaded",
            "402 Payment Required: service unavailable",
            "billing account rate limit reached",
            "insufficient credits while provider is overloaded",
        ],
    )
    def test_auth_and_billing_failures_are_never_retryable(self, message):
        assert _is_retryable(Exception(message)) is False

    def test_400_is_not_retryable(self):
        assert _is_retryable(Exception("Client error '400 Bad Request'")) is False

    def test_404_is_not_retryable(self):
        assert _is_retryable(Exception("Client error '404 Not Found'")) is False

    def test_401_is_not_retryable(self):
        assert _is_retryable(Exception("Client error '401 Unauthorized'")) is False

    def test_generic_error_not_retryable(self):
        assert _is_retryable(Exception("something went wrong")) is False

    def test_empty_error_not_retryable(self):
        assert _is_retryable(Exception("")) is False


# ---------------------------------------------------------------------------
# _classify_error
# ---------------------------------------------------------------------------

class TestClassifyError:
    def test_empty_assistant_content_error_carries_finish_reason_and_is_infra(self):
        error = resilience.EmptyAssistantContentError(
            model_name="candidate/model",
            finish_reason="stop",
        )

        assert error.finish_reason == "stop"
        assert error.model_name == "candidate/model"
        assert _classify_error(error) == "infra"

    def test_429_is_infra(self):
        assert _classify_error(Exception("429 Too Many Requests")) == "infra"

    def test_503_is_infra(self):
        assert _classify_error(Exception("503 Service Unavailable")) == "infra"

    def test_timeout_is_infra(self):
        assert _classify_error(Exception("request timed out after 60s")) == "infra"

    def test_connection_error_is_infra(self):
        assert _classify_error(Exception("All connection attempts failed")) == "infra"

    def test_empty_response_is_infra(self):
        assert _classify_error(Exception("empty response from server")) == "infra"

    def test_upstream_content_filter_is_infra_not_model(self):
        error = Exception(
            "This content was flagged for possible cybersecurity risk. "
            "Join the Trusted Access for Cyber program."
        )
        assert _classify_error(error) == "infra"
        assert _is_retryable(error) is False

    @pytest.mark.parametrize("message", [
        "disk I/O error",
        "SQLiteError: database or disk is full",
        "Failed to execute statement",
        "Unknown: FileSystem.open (/tmp/provider.log)",
        "[Errno 1] Operation not permitted",
        "[Errno 13] Permission denied",
    ])
    def test_local_storage_failures_are_infra_not_model(self, message):
        error = Exception(message)
        assert _classify_error(error) == "infra"
        assert _is_retryable(error) is False

    def test_400_is_model(self):
        assert _classify_error(Exception("400 Bad Request")) == "model"

    def test_404_is_model(self):
        assert _classify_error(Exception("404 Not Found")) == "model"

    def test_generic_is_model(self):
        assert _classify_error(Exception("invalid JSON in response")) == "model"

    @pytest.mark.parametrize("message", [
        "402 Payment Required",
        "billing account is inactive",
        "insufficient credits for this request",
    ])
    def test_billing_failures_are_infra_but_not_retryable(self, message):
        error = Exception(message)
        assert _classify_error(error) == "infra"
        assert _is_retryable(error) is False


class TestTransportErrorTypes:
    """httpx often raises these with a blank message, so the type must decide."""

    @pytest.mark.parametrize("error", [
        httpx.ReadError(""),
        httpx.WriteError(""),
        httpx.ConnectError("All connection attempts failed"),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        ConnectionResetError(104, "Connection reset by peer"),
        RuntimeError("Codex CLI exited 1: stream disconnected before completion"),
        RuntimeError("Claude Code exited 1: read ECONNRESET"),
    ])
    def test_dropped_connections_are_retryable_infra(self, error):
        assert _is_retryable(error) is True
        assert _classify_error(error) == "infra"

    @pytest.mark.parametrize("error", [
        httpx.ReadTimeout(""),
        httpx.ConnectTimeout(""),
        TimeoutError(),
        httpx.ProxyError("407 Proxy Authentication Required"),
        httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
    ])
    def test_other_transport_failures_are_infra_but_not_retryable(self, error):
        assert _is_retryable(error) is False
        assert _classify_error(error) == "infra"


# ---------------------------------------------------------------------------
# _retry_with_backoff
# ---------------------------------------------------------------------------

class TestRetryWithBackoff:
    @pytest.mark.asyncio
    async def test_length_retry_increases_tokens_to_configured_cap_and_exposes_diagnostics(self):
        config = {
            "max_tokens": 100,
            "empty_response_retry_token_multiplier": 2.0,
            "empty_response_retry_max_tokens": 150,
        }
        retry_diagnostics = []
        call_tokens = []

        async def length_then_success():
            call_tokens.append(config["max_tokens"])
            if len(call_tokens) == 1:
                error = resilience.EmptyAssistantContentError(
                    model_name="candidate/model",
                    finish_reason="length",
                )
                error.promptpressure_diagnostics = {
                    "usage": {"prompt_tokens": 4, "completion_tokens": 100, "cost": 0.02}
                }
                raise error
            return "ok"

        def on_retry(error, retry_number):
            retry_diagnostics.append(error.promptpressure_diagnostics)
            resilience.increase_completion_allowance(config)

        result, retries = await _retry_with_backoff(
            length_then_success,
            max_retries=3,
            base_delay=0,
            on_retry=on_retry,
        )

        assert result == "ok"
        assert retries == 1
        assert call_tokens == [100, 150]
        assert retry_diagnostics == [
            {"usage": {"prompt_tokens": 4, "completion_tokens": 100, "cost": 0.02}}
        ]

    @pytest.mark.asyncio
    async def test_empty_stop_retries_only_once_even_with_larger_budget(self):
        call_count = 0

        async def always_empty():
            nonlocal call_count
            call_count += 1
            raise resilience.EmptyAssistantContentError(
                model_name="candidate/model",
                finish_reason="stop",
            )

        with pytest.raises(resilience.EmptyAssistantContentError) as exc_info:
            await _retry_with_backoff(
                always_empty,
                max_retries=3,
                base_delay=0,
            )

        assert call_count == 2
        assert exc_info.value.promptpressure_retries_used == 1

    @pytest.mark.asyncio
    async def test_transient_retry_does_not_consume_the_single_empty_retry(self):
        errors = iter([
            Exception("429 Too Many Requests"),
            resilience.EmptyAssistantContentError(
                model_name="candidate/model",
                finish_reason="length",
            ),
        ])
        call_count = 0

        async def eventually_succeeds():
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise next(errors)
            return "ok"

        result, retries = await _retry_with_backoff(
            eventually_succeeds,
            max_retries=3,
            base_delay=0,
        )

        assert result == "ok"
        assert retries == 2
        assert call_count == 3

    @pytest.mark.asyncio
    async def test_success_on_first_try(self):
        fn = AsyncMock(return_value="ok")
        result, retries = await _retry_with_backoff(fn, max_retries=3, base_delay=0.01)
        assert result == "ok"
        assert retries == 0
        fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_retries_on_429_then_succeeds(self):
        call_count = 0

        async def flaky():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise Exception("429 Too Many Requests")
            return "ok"

        result, retries = await _retry_with_backoff(flaky, max_retries=3, base_delay=0.01)
        assert result == "ok"
        assert retries == 2
        assert call_count == 3

    @pytest.mark.asyncio
    async def test_exhausts_retries_then_raises(self):
        fn = AsyncMock(side_effect=Exception("503 Service Unavailable"))
        with pytest.raises(Exception, match="503") as exc_info:
            await _retry_with_backoff(fn, max_retries=2, base_delay=0.01)
        assert fn.call_count == 3  # initial + 2 retries
        assert exc_info.value.promptpressure_retries_used == 2

    @pytest.mark.asyncio
    async def test_non_retryable_raises_immediately(self):
        fn = AsyncMock(side_effect=Exception("400 Bad Request"))
        with pytest.raises(Exception, match="400"):
            await _retry_with_backoff(fn, max_retries=3, base_delay=0.01)
        fn.assert_called_once()  # no retries for non-retryable

    @pytest.mark.asyncio
    async def test_zero_retries_means_single_attempt(self):
        fn = AsyncMock(side_effect=Exception("429 Too Many Requests"))
        with pytest.raises(Exception, match="429"):
            await _retry_with_backoff(fn, max_retries=0, base_delay=0.01)
        fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_retries_on_503_then_succeeds(self):
        call_count = 0

        async def flaky_503():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("503 Service Unavailable")
            return "recovered"

        result, retries = await _retry_with_backoff(flaky_503, max_retries=3, base_delay=0.01)
        assert result == "recovered"
        assert retries == 1
