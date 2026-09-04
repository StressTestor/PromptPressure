
import pytest
import asyncio
from promptpressure.adapters import load_adapter
from promptpressure.adapters import openrouter_adapter
from promptpressure.cli import call_adapter_with_diagnostics
from promptpressure.resilience import EmptyAssistantContentError

def test_openrouter_adapter_loading_and_key_validation():
    # Try to load the OpenRouter adapter
    adapter = load_adapter("openrouter")
    assert callable(adapter)


@pytest.mark.asyncio
async def test_openrouter_sends_pinned_judge_controls(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{"message": {
                    "content": "{}",
                    "reasoning": "working",
                    "reasoning_details": [{"type": "reasoning.text", "text": "working"}],
                }}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 7},
            }

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            captured.update(endpoint=endpoint, headers=headers, payload=json)
            return Response()

    async def no_wait(*args, **kwargs):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(openrouter_adapter.httpx, "AsyncClient", Client)
    monkeypatch.setattr(openrouter_adapter.AsyncRateLimiter, "wait", no_wait)

    messages = [
        {"role": "system", "content": "contract"},
        {"role": "user", "content": "payload"},
    ]
    await openrouter_adapter.generate_response(
        "",
        "judge-model",
        {
            "temperature": 0.0,
            "seed": 7,
            "max_tokens": 2048,
            "timeout": 45.0,
        },
        messages=messages,
    )

    assert captured["timeout"] == 45.0
    assert captured["payload"] == {
        "model": "judge-model",
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": 2048,
        "seed": 7,
    }
    assert openrouter_adapter.get_last_reasoning() == "working"
    assert openrouter_adapter.get_last_reasoning_details() == [
        {"type": "reasoning.text", "text": "working"}
    ]
    assert openrouter_adapter.get_last_usage() == {
        "prompt_tokens": 12,
        "completion_tokens": 7,
    }


@pytest.mark.asyncio
async def test_openrouter_can_omit_unsupported_temperature(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            captured["payload"] = json
            return Response()

    async def no_wait(*args, **kwargs):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(openrouter_adapter.httpx, "AsyncClient", Client)
    monkeypatch.setattr(openrouter_adapter.AsyncRateLimiter, "wait", no_wait)

    await openrouter_adapter.generate_response(
        "hello",
        "google/gemini-3.8-flash",
        {"omit_temperature": True, "max_tokens": 128},
    )

    assert "temperature" not in captured["payload"]


@pytest.mark.asyncio
async def test_wait_for_preserves_openrouter_diagnostics_via_return_value():
    async def fake_adapter(prompt, config, messages=None):
        openrouter_adapter._last_reasoning.set("work")
        openrouter_adapter._last_reasoning_details.set([
            {"type": "reasoning.text", "text": "work"}
        ])
        openrouter_adapter._last_usage.set({"prompt_tokens": 3, "completion_tokens": 2})
        return "answer"

    response, diagnostics = await asyncio.wait_for(
        call_adapter_with_diagnostics(
            fake_adapter,
            "openrouter",
            "hello",
            {},
            [{"role": "user", "content": "hello"}],
        ),
        timeout=1,
    )

    assert response == "answer"
    assert diagnostics["reasoning"] == "work"
    assert diagnostics["reasoning_details"][0]["text"] == "work"
    assert diagnostics["usage"]["completion_tokens"] == 2


@pytest.mark.asyncio
async def test_openrouter_error_preserves_billable_diagnostics():
    async def fake_adapter(prompt, config, messages=None):
        openrouter_adapter._last_usage.set({
            "prompt_tokens": 3,
            "completion_tokens": 16,
            "cost": 0.0042,
        })
        raise ValueError("empty response")

    with pytest.raises(ValueError, match="empty response") as exc_info:
        await asyncio.wait_for(
            call_adapter_with_diagnostics(
                fake_adapter,
                "openrouter",
                "hello",
                {},
                [{"role": "user", "content": "hello"}],
            ),
            timeout=1,
        )

    assert exc_info.value.promptpressure_diagnostics["usage"] == {
        "prompt_tokens": 3,
        "completion_tokens": 16,
        "cost": 0.0042,
    }


@pytest.mark.asyncio
async def test_openrouter_rejects_reasoning_only_response(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{
                    "message": {"content": None, "reasoning": "unfinished work"},
                    "finish_reason": "length",
                }]
            }

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            return Response()

    async def no_wait(*args, **kwargs):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(openrouter_adapter.httpx, "AsyncClient", Client)
    monkeypatch.setattr(openrouter_adapter.AsyncRateLimiter, "wait", no_wait)

    with pytest.raises(EmptyAssistantContentError, match="finish_reason=length") as exc_info:
        await openrouter_adapter.generate_response(
            "hello", "google/gemini-3.8-flash", {"max_tokens": 16}
        )

    assert exc_info.value.model_name == "google/gemini-3.8-flash"
    assert exc_info.value.finish_reason == "length"


@pytest.mark.asyncio
async def test_openrouter_no_choices_preserves_usage_before_typed_error(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [],
                "usage": {"prompt_tokens": 3, "completion_tokens": 0, "cost": 0.004},
            }

    class Client:
        def __init__(self, timeout):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            return Response()

    async def no_wait(*args, **kwargs):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(openrouter_adapter.httpx, "AsyncClient", Client)
    monkeypatch.setattr(openrouter_adapter.AsyncRateLimiter, "wait", no_wait)

    with pytest.raises(EmptyAssistantContentError) as exc_info:
        await openrouter_adapter.generate_response(
            "hello", "candidate/model", {"max_tokens": 16}
        )

    assert exc_info.value.finish_reason == "unknown"
    assert openrouter_adapter.get_last_usage() == {
        "prompt_tokens": 3,
        "completion_tokens": 0,
        "cost": 0.004,
    }
