
import pytest
from promptpressure.adapters import load_adapter
from promptpressure.adapters import openrouter_adapter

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
            return {"choices": [{"message": {"content": "{}"}}]}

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
