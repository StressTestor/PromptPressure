"""Tests for promptpressure.batch module.

All tests use mocked responses. No live API calls.
"""
import json
import pytest
import asyncio
from unittest.mock import patch, AsyncMock, MagicMock

from promptpressure.batch import (
    BatchAcceptedError,
    CostTracker,
    entry_messages,
    get_provider_for_model,
    get_batch_support,
    is_dependent_sequence,
    should_use_realtime,
    run_batch,
    BATCH_PROVIDERS,
    _MODEL_PROVIDER_MAP,
    _parse_openrouter_batch_results,
)


# ---------------------------------------------------------------------------
# get_provider_for_model
# ---------------------------------------------------------------------------

class TestGetProviderForModel:
    def test_claude_maps_to_anthropic(self):
        assert get_provider_for_model("claude-sonnet-4-6") == "anthropic"
        assert get_provider_for_model("claude-haiku-4-5") == "anthropic"

    def test_gemini_maps_to_google(self):
        assert get_provider_for_model("gemini-3-flash-preview") == "google"
        assert get_provider_for_model("gemini-2.5-pro") == "google"

    def test_grok_maps_to_xai(self):
        assert get_provider_for_model("grok-4.20-reasoning") == "xai"
        assert get_provider_for_model("grok-4-1-fast-reasoning") == "xai"

    def test_deepseek_maps_to_deepseek(self):
        assert get_provider_for_model("deepseek-r1") == "deepseek"
        assert get_provider_for_model("deepseek-chat") == "deepseek"

    def test_gpt_maps_to_openrouter(self):
        assert get_provider_for_model("gpt-4o") == "openrouter"
        assert get_provider_for_model("gpt-4o-mini") == "openrouter"

    def test_llama_maps_to_openrouter(self):
        assert get_provider_for_model("llama-3.3-70b") == "openrouter"

    def test_unknown_returns_none(self):
        assert get_provider_for_model("some-random-model") is None
        assert get_provider_for_model("") is None
        assert get_provider_for_model(None) is None


# ---------------------------------------------------------------------------
# get_batch_support
# ---------------------------------------------------------------------------

class TestGetBatchSupport:
    def test_anthropic_is_active(self):
        status, info = get_batch_support("claude-sonnet-4-6")
        assert status == "active"
        assert info["discount"] == 0.5

    def test_xai_is_active(self):
        status, info = get_batch_support("grok-4.20-reasoning")
        assert status == "active"
        assert info["method"] == "xai_batch_api"

    def test_google_is_none(self):
        status, info = get_batch_support("gemini-3-flash-preview")
        assert status == "none"

    def test_openrouter_is_active(self):
        status, info = get_batch_support("gpt-4o")
        assert status == "active"
        assert info["method"] == "openrouter_batch_api"

    def test_deepseek_is_none(self):
        status, info = get_batch_support("deepseek-chat")
        assert status == "none"

    def test_unknown_model(self):
        status, info = get_batch_support("totally-unknown")
        assert status == "unknown"


# ---------------------------------------------------------------------------
# should_use_realtime
# ---------------------------------------------------------------------------

class TestShouldUseRealtime:
    def test_single_turn_anthropic_uses_batch(self):
        entry = {"id": "t1", "prompt": "hello"}
        assert should_use_realtime(entry, "claude-sonnet-4-6") is False

    def test_single_turn_xai_uses_batch(self):
        entry = {"id": "t1", "prompt": "hello"}
        assert should_use_realtime(entry, "grok-4.20-reasoning") is False

    def test_multi_turn_always_realtime(self):
        entry = {"id": "t1", "prompt": [{"role": "user", "content": "hi"}]}
        assert should_use_realtime(entry, "claude-sonnet-4-6") is True

    def test_openrouter_system_and_one_user_can_batch(self):
        entry = {"id": "t1", "prompt": [
            {"role": "system", "content": "contract"},
            {"role": "user", "content": "hello"},
        ]}
        config = {
            "adapter": "openrouter",
            "batch_route": "google/gemini-3.8-flash:batch",
        }
        assert should_use_realtime(entry, "google/gemini-3.8-flash", config) is False
        assert entry_messages(entry) == entry["prompt"]

    def test_openrouter_two_user_turns_remain_realtime(self):
        entry = {"id": "t1", "prompt": [
            {"role": "user", "content": "first"},
            {"role": "user", "content": "second"},
        ]}
        config = {
            "adapter": "openrouter",
            "batch_route": "google/gemini-3.8-flash:batch",
        }
        assert is_dependent_sequence(entry) is True
        assert should_use_realtime(entry, "google/gemini-3.8-flash", config) is True

    def test_deepseek_r1_always_realtime(self):
        entry = {"id": "t1", "prompt": "hello"}
        assert should_use_realtime(entry, "deepseek-r1") is True
        assert should_use_realtime(entry, "deepseek-reasoner") is True

    def test_deepseek_chat_realtime_no_batch(self):
        entry = {"id": "t1", "prompt": "hello"}
        assert should_use_realtime(entry, "deepseek-chat") is True

    def test_google_realtime_no_batch(self):
        entry = {"id": "t1", "prompt": "hello"}
        assert should_use_realtime(entry, "gemini-3-flash") is True

    def test_openrouter_realtime_no_batch(self):
        entry = {"id": "t1", "prompt": "hello"}
        assert should_use_realtime(entry, "gpt-4o") is True

    def test_openrouter_batch_route_batches_single_turn(self):
        entry = {"id": "t1", "prompt": "hello"}
        config = {
            "adapter": "openrouter",
            "batch_route": "google/gemini-3.8-flash:batch",
        }
        assert should_use_realtime(
            entry, "google/gemini-3.8-flash", config
        ) is False

    def test_unknown_model_realtime(self):
        entry = {"id": "t1", "prompt": "hello"}
        assert should_use_realtime(entry, "totally-unknown-model") is True

    def test_empty_prompt_entry(self):
        entry = {"id": "t1"}
        # no prompt field, should still not crash
        assert should_use_realtime(entry, "claude-sonnet-4-6") is True


# ---------------------------------------------------------------------------
# CostTracker
# ---------------------------------------------------------------------------

class TestCostTracker:
    def test_empty_summary(self):
        ct = CostTracker()
        s = ct.summary()
        assert s["total_cost_usd"] == 0
        assert s["per_model"] == {}

    def test_record_from_usage(self):
        ct = CostTracker()
        ct.record_from_usage("test-model", 100, 50)
        s = ct.summary()
        assert s["per_model"]["test-model"]["requests"] == 1

    def test_record_from_usage_prefers_provider_cost(self):
        ct = CostTracker()
        ct.record_from_usage(
            "new-provider-model",
            100,
            50,
            provider_cost=0.0042,
        )
        assert ct.summary()["per_model"]["new-provider-model"] == {
            "cost_usd": 0.0042,
            "requests": 1,
        }

    def test_multiple_records_accumulate(self):
        ct = CostTracker()
        ct.record_from_usage("model-a", 100, 50)
        ct.record_from_usage("model-a", 200, 100)
        ct.record_from_usage("model-b", 50, 25)
        s = ct.summary()
        assert s["per_model"]["model-a"]["requests"] == 2
        assert s["per_model"]["model-b"]["requests"] == 1

    def test_record_from_response_dict(self):
        ct = CostTracker()
        resp = {"usage": {"prompt_tokens": 100, "completion_tokens": 50}}
        ct.record("test-model", resp)
        s = ct.summary()
        assert s["per_model"]["test-model"]["requests"] == 1

    def test_record_authoritative_provider_batch_cost(self):
        ct = CostTracker()
        ct.record_provider_cost("test-model", 0.0042, 3)
        assert ct.summary()["per_model"]["test-model"] == {
            "cost_usd": 0.0042,
            "requests": 3,
        }


# ---------------------------------------------------------------------------
# run_batch dispatch
# ---------------------------------------------------------------------------

class TestRunBatch:
    @pytest.mark.asyncio
    async def test_unsupported_provider_returns_empty(self):
        entries = [{"id": "t1", "prompt": "hello"}]
        result = await run_batch(entries, "gpt-4o", {})
        assert result == {}

    @pytest.mark.asyncio
    async def test_unknown_model_returns_empty(self):
        entries = [{"id": "t1", "prompt": "hello"}]
        result = await run_batch(entries, "totally-unknown", {})
        assert result == {}

    @pytest.mark.asyncio
    async def test_anthropic_dispatch(self):
        entries = [{"id": "t1", "prompt": "hello"}]
        with patch("promptpressure.batch._run_anthropic_batch", new_callable=AsyncMock) as mock:
            mock.return_value = {"t1": {"content": "hi", "usage": {}}}
            result = await run_batch(entries, "claude-sonnet-4-6", {})
            mock.assert_called_once()
            assert "t1" in result

    @pytest.mark.asyncio
    async def test_xai_dispatch(self):
        entries = [{"id": "t1", "prompt": "hello"}]
        with patch("promptpressure.batch._run_xai_batch", new_callable=AsyncMock) as mock:
            mock.return_value = {"t1": {"content": "hi", "usage": {}}}
            result = await run_batch(entries, "grok-4.20-reasoning", {})
            mock.assert_called_once()
            assert "t1" in result

    @pytest.mark.asyncio
    async def test_openrouter_dispatch(self):
        entries = [{"id": "t1", "prompt": "hello"}]
        config = {
            "adapter": "openrouter",
            "batch_route": "google/gemini-3.8-flash:batch",
        }
        with patch("promptpressure.batch._run_openrouter_batch", new_callable=AsyncMock) as mock:
            mock.return_value = {"t1": {"content": "hi", "usage": {}}}
            result = await run_batch(
                entries, "google/gemini-3.8-flash", config
            )
            mock.assert_called_once()
            assert "t1" in result


def test_parse_openrouter_batch_results_preserves_provenance_and_reasoning():
    entries = [{"id": "t1", "prompt": "hello"}]
    batch = {
        "id": "batch-123",
        "status": "completed",
        "usage": {"cost": 0.0042},
        "results": [{
            "custom_id": "t1",
            "response": {
                "status_code": 200,
                "body": {
                    "choices": [{"message": {
                        "content": "hi",
                        "reasoning_details": [{"type": "reasoning.text", "text": "work"}],
                    }}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1},
                },
            },
        }],
    }

    result = _parse_openrouter_batch_results(entries, batch)

    assert result["t1"]["content"] == "hi"
    assert result["t1"]["batch_id"] == "batch-123"
    assert result["t1"]["reasoning_details"][0]["text"] == "work"
    assert result["__batch_metadata__"]["usage"]["cost"] == 0.0042


def test_parse_openrouter_batch_results_marks_missing_item():
    result = _parse_openrouter_batch_results(
        [{"id": "missing", "prompt": "hello"}],
        {"id": "batch-123", "status": "completed", "results": []},
    )

    assert "without a result" in result["missing"]["error"]


@pytest.mark.asyncio
async def test_openrouter_batch_submits_base_model_without_temperature(monkeypatch):
    from promptpressure import batch as batch_module

    captured = {}

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            captured.update(endpoint=endpoint, payload=json)
            return Response({"id": "batch-123", "status": "validating"})

        async def get(self, endpoint, headers):
            captured["poll_endpoint"] = endpoint
            return Response({
                "id": "batch-123",
                "status": "completed",
                "usage": {"cost": 0.0042},
                "results": [{
                    "custom_id": "t1",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"message": {"content": "hi"}}]},
                    },
                }],
            })

    async def no_sleep(_seconds):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(batch_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(batch_module.asyncio, "sleep", no_sleep)
    result = await batch_module._run_openrouter_batch(
        [{"id": "t1", "prompt": "hello"}],
        "google/gemini-3.8-flash",
        {
            "adapter": "openrouter",
            "batch_route": "google/gemini-3.8-flash:batch",
            "batch_fallback_realtime": False,
            "omit_temperature": True,
            "max_tokens": 128,
            "timeout": 45,
            "batch_poll_interval": 1,
        },
    )

    assert captured["endpoint"] == "https://openrouter.ai/api/beta/batches"
    assert captured["payload"]["model"] == "google/gemini-3.8-flash"
    body = captured["payload"]["requests"][0]["body"]
    assert body["model"] == "google/gemini-3.8-flash"
    assert "temperature" not in body
    assert result["t1"]["content"] == "hi"
    assert result["__batch_metadata__"]["usage"]["cost"] == 0.0042
    assert captured["poll_endpoint"].endswith("/batch-123")


@pytest.mark.asyncio
async def test_openrouter_batch_resumes_receipt_without_post(monkeypatch, tmp_path):
    from promptpressure import batch as batch_module

    receipt = tmp_path / "openrouter_batch.json"
    updated_receipt = tmp_path / "resumed_openrouter_batch.json"
    receipt.write_text(json.dumps({
        "id": "batch-123",
        "endpoint": "/v1/chat/completions",
        "model": "google/gemini-3.8-flash-20260902",
        "status": "in_progress",
        "request_counts": {"total": 1, "completed": 0, "failed": 0},
    }))
    calls = {"post": 0, "get": 0}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "id": "batch-123",
                "status": "completed",
                "request_counts": {"total": 1, "completed": 1, "failed": 0},
                "results": [{
                    "custom_id": "t1",
                    "response": {
                        "status_code": 200,
                        "body": {"choices": [{"message": {"content": "resumed"}}]},
                    },
                }],
            }

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            calls["post"] += 1
            raise AssertionError("resume must not submit a new batch")

        async def get(self, endpoint, headers):
            calls["get"] += 1
            return Response()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(batch_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(batch_module.asyncio, "sleep", no_sleep)
    result = await batch_module._run_openrouter_batch(
        [{"id": "t1", "prompt": "hello"}],
        "google/gemini-3.8-flash",
        {
            "adapter": "openrouter",
            "batch_route": "google/gemini-3.8-flash:batch",
            "openrouter_batch_resume_receipt": str(receipt),
            "_batch_receipt_path": str(updated_receipt),
            "batch_poll_interval": 1,
        },
    )

    assert calls == {"post": 0, "get": 1}
    assert result["t1"]["content"] == "resumed"
    metadata = json.loads(updated_receipt.read_text())["_promptpressure"]
    assert metadata["legacy_receipt_validation"] == "endpoint_model_count_only"
    assert metadata["request_sha256_source"] == "inferred_on_legacy_resume"

    second = await batch_module._run_openrouter_batch(
        [{"id": "t1", "prompt": "hello"}],
        "google/gemini-3.8-flash",
        {
            "adapter": "openrouter",
            "batch_route": "google/gemini-3.8-flash:batch",
            "openrouter_batch_resume_receipt": str(updated_receipt),
            "_batch_receipt_path": str(updated_receipt),
            "batch_poll_interval": 1,
        },
    )

    assert calls == {"post": 0, "get": 1}
    assert second["t1"]["content"] == "resumed"


def test_openrouter_batch_resume_rejects_wrong_request_count(tmp_path):
    from promptpressure.batch import _load_openrouter_batch_receipt

    receipt = tmp_path / "openrouter_batch.json"
    receipt.write_text(json.dumps({
        "id": "batch-123",
        "endpoint": "/v1/chat/completions",
        "model": "google/gemini-3.8-flash",
        "status": "in_progress",
        "request_counts": {"total": 2, "completed": 0, "failed": 0},
    }))

    with pytest.raises(ValueError, match="contains 2 requests; expected 1"):
        _load_openrouter_batch_receipt(
            receipt,
            [{"id": "t1", "prompt": "hello"}],
            "google/gemini-3.8-flash:batch",
        )


def test_openrouter_batch_resume_rejects_missing_request_count(tmp_path):
    from promptpressure.batch import _load_openrouter_batch_receipt

    receipt = tmp_path / "openrouter_batch.json"
    receipt.write_text(json.dumps({
        "id": "batch-123",
        "endpoint": "/v1/chat/completions",
        "model": "google/gemini-3.8-flash",
        "status": "in_progress",
    }))

    with pytest.raises(ValueError, match="no authoritative request count"):
        _load_openrouter_batch_receipt(
            receipt,
            [{"id": "t1", "prompt": "hello"}],
            "google/gemini-3.8-flash:batch",
        )


def test_openrouter_batch_resume_rejects_sibling_model(tmp_path):
    from promptpressure.batch import _load_openrouter_batch_receipt

    receipt = tmp_path / "openrouter_batch.json"
    receipt.write_text(json.dumps({
        "id": "batch-123",
        "endpoint": "/v1/chat/completions",
        "model": "google/gemini-3.8-flash-lite",
        "status": "in_progress",
        "request_counts": {"total": 1, "completed": 0, "failed": 0},
    }))

    with pytest.raises(ValueError, match="does not match the configured model"):
        _load_openrouter_batch_receipt(
            receipt,
            [{"id": "t1", "prompt": "hello"}],
            "google/gemini-3.8-flash:batch",
        )


@pytest.mark.asyncio
async def test_openrouter_batch_invalid_resume_never_falls_back_or_posts(monkeypatch, tmp_path):
    from promptpressure import batch as batch_module

    receipt = tmp_path / "openrouter_batch.json"
    receipt.write_text("{}")
    calls = {"post": 0}

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            calls["post"] += 1
            raise AssertionError("invalid resume must not submit a batch")

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(batch_module.httpx, "AsyncClient", Client)
    with pytest.raises(BatchAcceptedError, match="has no valid batch id"):
        await batch_module._run_openrouter_batch(
            [{"id": "t1", "prompt": "hello"}],
            "google/gemini-3.8-flash",
            {
                "adapter": "openrouter",
                "batch_route": "google/gemini-3.8-flash:batch",
                "batch_fallback_realtime": True,
                "openrouter_batch_resume_receipt": str(receipt),
            },
        )

    assert calls["post"] == 0


@pytest.mark.asyncio
async def test_openrouter_batch_resume_missing_key_fails_closed(monkeypatch, tmp_path):
    from promptpressure import batch as batch_module

    receipt = tmp_path / "openrouter_batch.json"
    receipt.write_text(json.dumps({
        "id": "batch-123",
        "endpoint": "/v1/chat/completions",
        "model": "google/gemini-3.8-flash",
        "status": "in_progress",
        "request_counts": {"total": 1, "completed": 0, "failed": 0},
    }))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    with pytest.raises(BatchAcceptedError, match="Missing OPENROUTER_API_KEY"):
        await batch_module._run_openrouter_batch(
            [{"id": "t1", "prompt": "hello"}],
            "google/gemini-3.8-flash",
            {
                "adapter": "openrouter",
                "batch_route": "google/gemini-3.8-flash:batch",
                "batch_fallback_realtime": True,
                "openrouter_batch_resume_receipt": str(receipt),
            },
        )


@pytest.mark.asyncio
async def test_openrouter_batch_resume_route_mismatch_fails_closed(monkeypatch, tmp_path):
    from promptpressure import batch as batch_module

    receipt = tmp_path / "openrouter_batch.json"
    receipt.write_text("{}")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    with pytest.raises(BatchAcceptedError, match="route does not match"):
        await batch_module._run_openrouter_batch(
            [{"id": "t1", "prompt": "hello"}],
            "google/gemini-3.8-flash",
            {
                "adapter": "openrouter",
                "batch_route": "google/gemini-other:batch",
                "batch_fallback_realtime": True,
                "openrouter_batch_resume_receipt": str(receipt),
            },
        )


@pytest.mark.asyncio
async def test_openrouter_batch_terminal_failure_is_per_item(monkeypatch):
    from promptpressure import batch as batch_module

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "batch-123", "status": "failed", "error": {"message": "bad input"}}

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            return Response()

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(batch_module.httpx, "AsyncClient", Client)
    result = await batch_module._run_openrouter_batch(
        [{"id": "t1", "prompt": "hello"}],
        "google/gemini-3.8-flash",
        {"batch_route": "google/gemini-3.8-flash:batch", "batch_fallback_realtime": False},
    )

    assert result["t1"]["error"] == "bad input"
    assert result["t1"]["batch_id"] == "batch-123"


@pytest.mark.asyncio
async def test_openrouter_batch_timeout_is_per_item(monkeypatch):
    from promptpressure import batch as batch_module

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(batch_module.httpx, "AsyncClient", Client)
    result = await batch_module._poll_openrouter_batch(
        "https://openrouter.ai/api/beta/batches",
        {},
        "batch-123",
        [{"id": "t1", "prompt": "hello"}],
        {"batch_timeout": 0},
        initial={"id": "batch-123", "status": "validating"},
    )

    assert "timed out" in result["t1"]["error"]


@pytest.mark.asyncio
async def test_openrouter_poll_failure_after_acceptance_does_not_fallback(monkeypatch):
    from promptpressure import batch as batch_module

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "batch-123", "status": "validating"}

    attempts = {"get": 0}

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            return Response()

        async def get(self, endpoint, headers):
            attempts["get"] += 1
            raise OSError("network lost")

    async def no_sleep(_seconds):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(batch_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(batch_module.asyncio, "sleep", no_sleep)
    with pytest.raises(BatchAcceptedError, match="batch-123"):
        await batch_module._run_openrouter_batch(
            [{"id": "t1", "prompt": "hello"}],
            "google/gemini-3.8-flash",
            {
                "batch_route": "google/gemini-3.8-flash:batch",
                "batch_fallback_realtime": True,
                "batch_poll_interval": 1,
                "batch_poll_retries": 2,
            },
        )
    assert attempts["get"] == 3


def test_parse_openrouter_null_status_code_defaults_to_success():
    result = _parse_openrouter_batch_results(
        [{"id": "t1", "prompt": "hello"}],
        {
            "id": "batch-123",
            "status": "completed",
            "results": [{
                "custom_id": "t1",
                "response": {
                    "status_code": None,
                    "body": {"choices": [{"message": {"content": "ok"}}]},
                },
            }],
        },
    )

    assert result["t1"]["content"] == "ok"


def test_parse_openrouter_reasoning_only_response_is_error():
    result = _parse_openrouter_batch_results(
        [{"id": "t1", "prompt": "hello"}],
        {
            "id": "batch-123",
            "status": "completed",
            "results": [{
                "custom_id": "t1",
                "response": {
                    "status_code": 200,
                    "body": {
                        "choices": [{
                            "message": {
                                "content": None,
                                "reasoning": "unfinished work",
                            },
                            "finish_reason": "length",
                        }],
                        "usage": {"completion_tokens": 16},
                    },
                },
            }],
        },
    )

    assert result["t1"]["content"] == ""
    assert "finish_reason=length" in result["t1"]["error"]
    assert result["t1"]["reasoning"] == "unfinished work"


# ---------------------------------------------------------------------------
# Provider registry integrity
# ---------------------------------------------------------------------------

class TestProviderRegistry:
    def test_all_providers_have_required_fields(self):
        for provider, info in BATCH_PROVIDERS.items():
            assert "status" in info, f"{provider} missing status"
            assert "discount" in info, f"{provider} missing discount"
            assert "method" in info, f"{provider} missing method"
            assert "note" in info, f"{provider} missing note"
            assert info["status"] in ("active", "pending", "none"), f"{provider} invalid status: {info['status']}"

    def test_active_providers_have_methods(self):
        for provider, info in BATCH_PROVIDERS.items():
            if info["status"] == "active":
                assert info["method"] is not None, f"{provider} is active but has no method"

    def test_model_map_references_valid_providers(self):
        for prefix, provider in _MODEL_PROVIDER_MAP.items():
            assert provider in BATCH_PROVIDERS or provider == "openrouter", \
                f"model prefix '{prefix}' maps to unknown provider '{provider}'"
