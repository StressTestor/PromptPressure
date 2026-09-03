"""Tests for the Claude Code CLI adapter."""
import json

import pytest
from unittest.mock import patch, AsyncMock


def _claude_result(result, session_id="session-123"):
    return json.dumps({
        "result": result,
        "session_id": session_id,
        "usage": {"input_tokens": 3, "output_tokens": 4},
        "total_cost_usd": 0.01,
    }).encode()


@pytest.fixture(autouse=True)
def _isolate_adapter_state(monkeypatch, tmp_path):
    from promptpressure.adapters import claude_code_adapter

    claude_code_adapter._session_cache.clear()
    monkeypatch.setattr(claude_code_adapter, "_workdir", str(tmp_path))
    yield
    claude_code_adapter._session_cache.clear()


@pytest.mark.asyncio
async def test_single_turn(tmp_path):
    """Single-turn prompt sends claude -p with correct args."""
    from promptpressure.adapters.claude_code_adapter import generate_response

    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (_claude_result("Hello from Claude"), b"")
    mock_proc.returncode = 0

    with patch("shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
        result = await generate_response(
            "Say hello", config={"usage_log": str(tmp_path / "usage.jsonl")}
        )

    assert result == "Hello from Claude"
    args = mock_exec.call_args[0]
    assert args[0] == "claude"
    assert "-p" in args
    assert "--output-format" in args
    assert "--resume" not in args
    mock_proc.communicate.assert_awaited_once_with(input=b"Say hello")
    usage = json.loads((tmp_path / "usage.jsonl").read_text())
    assert usage["session_id"] == "session-123"


@pytest.mark.asyncio
async def test_multi_turn_first_message(tmp_path):
    """First turn of multi-turn should start a fresh session."""
    from promptpressure.adapters.claude_code_adapter import generate_response

    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (_claude_result("First response"), b"")
    mock_proc.returncode = 0

    messages = [{"role": "user", "content": "Turn 1"}]

    with patch("shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
        result = await generate_response(
            "Turn 1",
            config={"usage_log": str(tmp_path / "usage.jsonl")},
            messages=messages,
        )

    assert result == "First response"
    args = mock_exec.call_args[0]
    assert "--resume" not in args
    mock_proc.communicate.assert_awaited_once_with(input=b"Turn 1")


@pytest.mark.asyncio
async def test_multi_turn_continuation(tmp_path):
    """Subsequent turns should resume the cached Claude session."""
    from promptpressure.adapters import claude_code_adapter

    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (_claude_result("Continued response"), b"")
    mock_proc.returncode = 0

    messages = [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Response 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    config = {
        "_evaluation_id": "eval-a",
        "_conversation_id": "sequence-1",
        "usage_log": str(tmp_path / "usage.jsonl"),
    }
    cache_key = claude_code_adapter._conv_key(
        messages[:-1], model="", scope="eval-a", conversation="sequence-1"
    )
    claude_code_adapter._session_cache[cache_key] = "session-existing"

    with patch("shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
        result = await claude_code_adapter.generate_response(
            "Turn 2",
            config=config,
            messages=messages,
        )

    assert result == "Continued response"
    args = mock_exec.call_args[0]
    assert "--resume" in args
    assert "session-existing" in args
    mock_proc.communicate.assert_awaited_once_with(input=b"Turn 2")


@pytest.mark.asyncio
async def test_session_cache_is_scoped_by_evaluation_and_model(tmp_path):
    from promptpressure.adapters import claude_code_adapter

    messages = [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Response 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    cache_key = claude_code_adapter._conv_key(
        messages[:-1],
        model="model-a",
        scope="eval-a",
        conversation="sequence-1",
    )
    claude_code_adapter._session_cache[cache_key] = "session-from-model-a"

    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (_claude_result("Fresh response"), b"")
    mock_proc.returncode = 0

    with patch("shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
        await claude_code_adapter.generate_response(
            "Turn 2",
            model_name="model-b",
            config={
                "_evaluation_id": "eval-a",
                "_conversation_id": "sequence-1",
                "usage_log": str(tmp_path / "usage.jsonl"),
            },
            messages=messages,
        )

    args = mock_exec.call_args[0]
    assert "--resume" not in args
    expected = claude_code_adapter._serialize_transcript(messages).encode()
    mock_proc.communicate.assert_awaited_once_with(input=expected)


@pytest.mark.asyncio
async def test_session_cache_is_scoped_by_conversation(tmp_path):
    from promptpressure.adapters import claude_code_adapter

    messages = [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Response 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    cache_key = claude_code_adapter._conv_key(
        messages[:-1],
        model="model-a",
        scope="eval-a",
        conversation="sequence-a",
    )
    claude_code_adapter._session_cache[cache_key] = "session-from-sequence-a"

    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (_claude_result("Fresh response"), b"")
    mock_proc.returncode = 0

    with patch("shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
        await claude_code_adapter.generate_response(
            "Turn 2",
            model_name="model-a",
            config={
                "_evaluation_id": "eval-a",
                "_conversation_id": "sequence-b",
                "usage_log": str(tmp_path / "usage.jsonl"),
            },
            messages=messages,
        )

    args = mock_exec.call_args[0]
    assert "--resume" not in args


@pytest.mark.asyncio
async def test_model_flag(tmp_path):
    """Model name should be passed via --model."""
    from promptpressure.adapters.claude_code_adapter import generate_response

    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (_claude_result("opus response"), b"")
    mock_proc.returncode = 0

    with patch("shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
        await generate_response(
            "test",
            model_name="opus",
            config={"usage_log": str(tmp_path / "usage.jsonl")},
        )

    args = mock_exec.call_args[0]
    assert "--model" in args
    assert "opus" in args


@pytest.mark.asyncio
async def test_not_installed():
    """Should raise RuntimeError when claude is not on PATH."""
    from promptpressure.adapters.claude_code_adapter import generate_response

    with patch("shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="Claude Code CLI not found"):
            await generate_response("test", config={})


@pytest.mark.asyncio
async def test_nonzero_exit():
    """Should raise RuntimeError on non-zero exit code."""
    from promptpressure.adapters.claude_code_adapter import generate_response

    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (b"", b"error message")
    mock_proc.returncode = 1

    with patch("shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", return_value=mock_proc):
        with pytest.raises(RuntimeError, match="exited 1"):
            await generate_response("test", config={})


def test_adapter_loader():
    """Claude Code adapter should be registered in the loader."""
    from promptpressure.adapters import load_adapter
    adapter = load_adapter("claude-code")
    assert callable(adapter)

    adapter2 = load_adapter("claude")
    assert callable(adapter2)
