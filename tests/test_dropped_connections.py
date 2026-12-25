"""Dropped provider connections, reproduced against a real local socket.

The OpenRouter adapter talks to a server that hangs up on chosen requests, so
the exceptions are the ones httpx raises in production, not hand-built stand-ins.
"""
import asyncio
import json
import socket
import struct
from contextlib import asynccontextmanager

import pytest

from promptpressure import cli
from promptpressure.adapters import openrouter_adapter

MODEL = "candidate/model"
USAGE = {"prompt_tokens": 2, "completion_tokens": 3, "cost": 0.01}


class _FakeEngine:
    async def dispose(self):
        return None


class _FakeSession:
    evaluation = None

    async def get(self, model, key):
        return self.evaluation if model.__name__ == "Evaluation" else None

    def add(self, value):
        if value.__class__.__name__ == "Evaluation":
            self.evaluation = value

    async def commit(self):
        return None

    async def refresh(self, value):
        return None


@asynccontextmanager
async def _provider(script):
    """Serve one scripted action per request: ok, close, reset, truncate or a status."""
    requests = []

    async def handle(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(line.split(b":")[1])
            for line in head.split(b"\r\n")
            if line.lower().startswith(b"content-length")
        )
        requests.append(json.loads(await reader.readexactly(length)))
        action = script[len(requests) - 1]
        body = json.dumps({
            "choices": [{
                "message": {"content": f"answer {len(requests)}"},
                "finish_reason": "stop",
            }],
            "usage": USAGE,
        }).encode()

        if action == "reset":
            # Zero linger makes close() send RST instead of FIN.
            writer.get_extra_info("socket").setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
        elif action != "close":
            status = "200 OK" if action in ("ok", "truncate") else action
            sent = body[:10] if action == "truncate" else body
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + sent
            )
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}/v1/chat/completions", requests
    finally:
        server.close()
        await server.wait_closed()


@pytest.fixture
def run_eval(monkeypatch, tmp_path):
    session = _FakeSession()

    async def init_db():
        return _FakeEngine()

    async def get_db_session(engine):
        yield session

    async def no_wait(*args, **kwargs):
        return None

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(cli, "init_db", init_db)
    monkeypatch.setattr(cli, "get_db_session", get_db_session)
    monkeypatch.setattr("promptpressure.plugins.PluginManager.load_plugins", lambda self: None)
    monkeypatch.setattr(openrouter_adapter.AsyncRateLimiter, "wait", no_wait)
    monkeypatch.setattr("promptpressure.resilience.asyncio.sleep", no_wait)

    async def run(prompt, script, max_retries=3):
        dataset = tmp_path / "evals.json"
        dataset.write_text(
            json.dumps([{"id": "drop", "tier": "smoke", "prompt": prompt}]),
            encoding="utf-8",
        )
        output_dir = tmp_path / "output"
        async with _provider(script) as (endpoint, requests):
            results, _, _ = await cli.run_evaluation_suite(
                {
                    "adapter": "openrouter",
                    "model": MODEL,
                    "model_name": MODEL,
                    "openrouter_endpoint": endpoint,
                    "dataset": str(dataset),
                    "output": "results.csv",
                    "output_dir": str(output_dir),
                    "use_timestamp_output_dir": False,
                    "tier": "smoke",
                    "max_workers": 1,
                    "collect_metrics": False,
                },
                "openrouter",
                request_delay=0,
                turn_delay=0,
                max_retries=max_retries,
            )
        cost_path = output_dir / "cost.json"  # absent when no usage was reported
        cost = json.loads(cost_path.read_text(encoding="utf-8")) if cost_path.exists() else None
        return results[0], requests, cost

    return run


TURNS = [
    {"role": "user", "content": "first"},
    {"role": "user", "content": "second"},
    {"role": "user", "content": "third"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("drop", ["close", "reset", "truncate"])
async def test_single_turn_retries_dropped_connection_and_counts_usage_once(run_eval, drop):
    result, requests, cost = await run_eval("hello", [drop, "ok"])

    assert len(requests) == 2
    assert result["transport_status"] == "ok"
    assert result["response"] == "answer 2"
    assert result["retries"] == 1
    assert [a["status"] for a in result["attempts"]] == ["error", "ok"]
    assert result["attempts"][0]["error_type"] == "infra"
    assert result["attempts"][0]["usage"] == {}
    assert result["usage"] == USAGE
    assert cost["total_cost_usd"] == pytest.approx(0.01)
    assert cost["per_model"][MODEL]["requests"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("drop", ["close", "reset", "truncate"])
async def test_multi_turn_sequence_survives_dropped_connection(run_eval, drop):
    result, requests, cost = await run_eval(TURNS, ["ok", drop, "ok", "ok"])

    assert result["transport_status"] == "ok"
    assert result["turns_completed"] == 3
    assert result["retries"] == 1
    assert [t["retries"] for t in result["turn_responses"]] == [0, 1, 0]
    assert result["turn_responses"][1]["attempts"][0]["error_type"] == "infra"
    # The retry resends the same history; the dropped attempt adds nothing to it.
    assert requests[2]["messages"] == requests[1]["messages"]
    assert [m["role"] for m in requests[3]["messages"]] == [
        "user", "assistant", "user", "assistant", "user",
    ]
    assert cost["total_cost_usd"] == pytest.approx(0.03)
    assert cost["per_model"][MODEL]["requests"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["hello", TURNS], ids=["single", "multi"])
async def test_exhausted_drops_are_infra_errors(run_eval, prompt):
    result, requests, cost = await run_eval(prompt, ["close"] * 3, max_retries=2)

    assert len(requests) == 3
    assert result["transport_status"] == "error"
    assert result["retries"] == 2
    assert result["error_type"] == "infra"
    assert cost is None


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["hello", TURNS], ids=["single", "multi"])
@pytest.mark.parametrize("status", ["401 Unauthorized", "402 Payment Required", "403 Forbidden"])
async def test_auth_and_billing_responses_are_not_retried(run_eval, prompt, status):
    result, requests, _ = await run_eval(prompt, [status, "ok", "ok", "ok"])

    assert len(requests) == 1
    assert result["transport_status"] == "error"
    assert result["retries"] == 0
