"""Tests for the dedicated Codex CLI candidate adapter."""

import asyncio
import signal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


ASTRA_MODEL = "gpt-6-astra"
DISABLED_FEATURES = {
    "apps",
    "browser_use",
    "computer_use",
    "image_generation",
    "multi_agent",
    "plugins",
    "shell_tool",
    "skill_search",
    "unified_exec",
}


def _process(stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
    process = AsyncMock()
    process.pid = 4242
    process.communicate.return_value = (stdout, stderr)
    process.returncode = returncode
    return process


def _disabled_features(command: tuple[str, ...]) -> set[str]:
    return {
        command[index + 1]
        for index, value in enumerate(command[:-1])
        if value == "--disable"
    }


@pytest.mark.asyncio
async def test_single_turn_is_ephemeral_read_only_and_uses_exact_model(tmp_path):
    from promptpressure.adapters import codex_adapter

    process = _process(b'{"type":"turn.completed"}\n')
    command_seen: tuple[str, ...] = ()
    output_seen: Path | None = None

    async def create_process(*command, **kwargs):
        nonlocal command_seen, output_seen
        command_seen = command
        output_seen = Path(command[command.index("--output-last-message") + 1])
        output_seen.write_text("Astra answer\n", encoding="utf-8")
        return process

    with patch("shutil.which", return_value="/opt/homebrew/bin/codex"), patch(
        "asyncio.create_subprocess_exec", side_effect=create_process
    ) as mock_exec:
        result = await codex_adapter.generate_response(
            "Keep this prompt off argv",
            model_name=ASTRA_MODEL,
            config={"reasoning_effort": "low", "timeout": 5},
        )

    assert result == "Astra answer"
    assert command_seen[:2] == ("codex", "exec")
    assert "--strict-config" in command_seen
    assert "--ephemeral" in command_seen
    assert "--ignore-user-config" in command_seen
    assert "--ignore-rules" in command_seen
    assert "--skip-git-repo-check" in command_seen
    assert command_seen[command_seen.index("--sandbox") + 1] == "read-only"
    assert command_seen[command_seen.index("--model") + 1] == ASTRA_MODEL
    assert command_seen[command_seen.index("--color") + 1] == "never"
    assert "--json" in command_seen
    assert command_seen[-1] == "-"
    assert "Keep this prompt off argv" not in command_seen
    assert _disabled_features(command_seen) == DISABLED_FEATURES
    assert 'approval_policy="never"' in command_seen
    assert 'model_reasoning_effort="low"' in command_seen

    call = mock_exec.call_args
    assert call.kwargs["start_new_session"] is True
    assert call.kwargs["cwd"] == command_seen[command_seen.index("--cd") + 1]
    process.communicate.assert_awaited_once_with(input=b"Keep this prompt off argv")
    assert output_seen is not None
    assert not output_seen.parent.exists()


@pytest.mark.asyncio
async def test_output_last_message_is_authoritative_over_json_event_stream():
    from promptpressure.adapters import codex_adapter

    process = _process(
        b'{"type":"item.completed","item":{"type":"agent_message",'
        b'"text":"stale event text"}}\n'
    )

    async def create_process(*command, **kwargs):
        output = Path(command[command.index("--output-last-message") + 1])
        output.write_text("final response from file", encoding="utf-8")
        return process

    with patch("shutil.which", return_value="/usr/bin/codex"), patch(
        "asyncio.create_subprocess_exec", side_effect=create_process
    ):
        result = await codex_adapter.generate_response(
            "test", ASTRA_MODEL, {"timeout": 5}
        )

    assert result == "final response from file"


@pytest.mark.asyncio
async def test_multiturn_history_is_serialized_into_a_fresh_ephemeral_prompt():
    from promptpressure.adapters import codex_adapter

    messages = [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Response 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    process = _process()

    async def create_process(*command, **kwargs):
        output = Path(command[command.index("--output-last-message") + 1])
        output.write_text("Response 2", encoding="utf-8")
        return process

    with patch("shutil.which", return_value="/usr/bin/codex"), patch(
        "asyncio.create_subprocess_exec", side_effect=create_process
    ):
        result = await codex_adapter.generate_response(
            "Turn 2", ASTRA_MODEL, {}, messages=messages
        )

    assert result == "Response 2"
    payload = process.communicate.await_args.kwargs["input"].decode()
    assert "Turn 1" in payload
    assert "Response 1" in payload
    assert "Turn 2" in payload


@pytest.mark.asyncio
async def test_timeout_kills_process_group_and_bounds_pipe_cleanup(monkeypatch):
    from promptpressure.adapters import codex_adapter

    class HungProcess:
        pid = 4242
        returncode = None

        async def communicate(self, input=None):
            await asyncio.Future()

        def kill(self):
            raise AssertionError("process group cleanup should be used")

    process = HungProcess()

    monkeypatch.setattr(codex_adapter, "_PROCESS_CLEANUP_TIMEOUT", 0.01)
    with patch("shutil.which", return_value="/usr/bin/codex"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ) as mock_exec, patch.object(codex_adapter.os, "killpg") as mock_killpg:
        with pytest.raises(TimeoutError, match="timed out after 0.01s"):
            await codex_adapter.generate_response(
                "test", ASTRA_MODEL, {"timeout": 0.01}
            )

    assert mock_exec.call_args.kwargs["start_new_session"] is True
    mock_killpg.assert_called_once_with(4242, signal.SIGKILL)


@pytest.mark.asyncio
async def test_missing_model_is_rejected_before_cli_execution():
    from promptpressure.adapters.codex_adapter import generate_response

    with patch("asyncio.create_subprocess_exec") as mock_exec:
        with pytest.raises(ValueError, match="explicit Codex model"):
            await generate_response("test", config={})

    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_missing_codex_cli_is_actionable():
    from promptpressure.adapters.codex_adapter import generate_response

    with patch("shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="Codex CLI not found"):
            await generate_response("test", ASTRA_MODEL, {})


@pytest.mark.asyncio
async def test_nonzero_exit_includes_codex_error():
    from promptpressure.adapters import codex_adapter

    process = _process(stderr=b"model is unavailable", returncode=1)
    with patch("shutil.which", return_value="/usr/bin/codex"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ):
        with pytest.raises(RuntimeError, match="Codex CLI exited 1.*model is unavailable"):
            await codex_adapter.generate_response("test", ASTRA_MODEL, {})


@pytest.mark.asyncio
async def test_nonzero_exit_prefers_final_structured_error_over_startup_warnings():
    from promptpressure.adapters import codex_adapter

    stdout = (
        b'{"type":"item.completed","item":{"type":"error",'
        b'"message":"startup warning"}}\n'
        b'{"type":"turn.failed","error":{"message":"rate limit reached: 429"}}\n'
    )
    process = _process(stdout=stdout, stderr=b"unrelated warning", returncode=1)
    with patch("shutil.which", return_value="/usr/bin/codex"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ):
        with pytest.raises(RuntimeError, match="rate limit reached: 429"):
            await codex_adapter.generate_response("test", ASTRA_MODEL, {})


@pytest.mark.asyncio
async def test_missing_or_empty_final_response_is_an_error():
    from promptpressure.adapters import codex_adapter

    process = _process(b'{"type":"turn.completed"}\n')

    with patch("shutil.which", return_value="/usr/bin/codex"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ):
        with pytest.raises(RuntimeError, match="empty final response"):
            await codex_adapter.generate_response("test", ASTRA_MODEL, {})


def test_adapter_loader_registers_codex_name():
    from promptpressure.adapters import load_adapter

    assert callable(load_adapter("codex"))
