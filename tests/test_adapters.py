
import pytest
from promptpressure.adapters import load_adapter
from promptpressure.adapters import groq_adapter

def test_load_mock_adapter():
    adapter = load_adapter("mock")
    assert adapter is not None
    assert callable(adapter)

@pytest.mark.asyncio
async def test_mock_adapter_response():
    adapter = load_adapter("mock")
    response = await adapter("Test prompt", {"is_simulation": True})
    assert "[SIMULATED RESPONSE" in response
    assert "PromptPressure Mock Adapter" in response

def test_load_invalid_adapter():
    with pytest.raises(ValueError):
        load_adapter("nonexistent_adapter")

def test_groq_adapter_loading():
    # Just verify it loads, not calling API without keys
    adapter = load_adapter("groq")
    assert callable(adapter)


@pytest.mark.asyncio
async def test_groq_sends_pinned_judge_controls(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "{}"}}]}

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, endpoint, headers, json):
            captured.update(payload=json)
            return Response()

    async def no_wait(*args, **kwargs):
        return None

    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(groq_adapter.httpx, "AsyncClient", Client)
    monkeypatch.setattr(groq_adapter.AsyncRateLimiter, "wait", no_wait)

    messages = [
        {"role": "system", "content": "contract"},
        {"role": "user", "content": "payload"},
    ]
    await groq_adapter.generate_response(
        "",
        "judge-model",
        {"temperature": 0.0, "seed": 9, "max_tokens": 1024, "timeout": 30},
        messages=messages,
    )

    assert captured["timeout"] == 30
    assert captured["payload"] == {
        "model": "judge-model",
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": 1024,
        "seed": 9,
    }

def test_lmstudio_adapter_loading():
    adapter = load_adapter("lmstudio")
    assert callable(adapter)
