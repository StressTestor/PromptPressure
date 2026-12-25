"""Tests for the headless Grok CLI candidate adapter."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


MODEL = "grok-4.7"


def test_command_builder_is_headless_grok_without_api(tmp_path):
    from promptpressure.adapters.grok_adapter import build_grok_command

    cwd = tmp_path / "pp_grok_cwd"
    cwd.mkdir()
    command = build_grok_command(
        grok_bin="grok",
        model=MODEL,
        cwd=cwd,
        prompt="Reply with the single word pong.",
    )
    joined = " ".join(command)

    assert Path(command[0]).name == "grok"
    assert command[command.index("--model") + 1] == MODEL
    assert "--no-subagents" in command
    assert command[command.index("--max-turns") + 1] == "1"
    assert command[command.index("--cwd") + 1] == str(cwd)
    assert "pp_grok_cwd" in command[command.index("--cwd") + 1]
    assert command[command.index("--sandbox") + 1] == "read-only"
    assert "--verbatim" in command
    assert "-p" in command
    assert "api.x.ai" not in joined
    assert "api_key" not in joined.lower()
    assert "XAI_API_KEY" not in joined
    assert "Authorization" not in joined


def test_large_prompt_uses_prompt_file_not_argv(tmp_path):
    from promptpressure.adapters.grok_adapter import build_grok_command

    prompt_file = tmp_path / "prompt.txt"
    command = build_grok_command(
        grok_bin="/usr/bin/grok",
        model=MODEL,
        cwd=tmp_path,
        prompt_file=prompt_file,
    )
    assert command[command.index("--prompt-file") + 1] == str(prompt_file)
    assert "-p" not in command
    assert "api.x.ai" not in " ".join(command)


@pytest.mark.asyncio
async def test_generate_response_uses_temp_cwd_and_strips_api_routing(tmp_path):
    from promptpressure.adapters import grok_adapter

    seen = {}

    async def create_process(*command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        grok_home = Path(kwargs["env"]["GROK_HOME"])
        seen["auth_target"] = (grok_home / "auth.json").resolve()
        seen["has_config"] = (grok_home / "config.toml").is_file()
        process = AsyncMock()
        process.pid = 4242
        process.returncode = 0
        process.communicate.return_value = (
            json.dumps({"text": "pong", "stopReason": "end_turn"}).encode(),
            b"",
        )
        return process

    auth = tmp_path / "auth.json"
    auth.write_text("{}\n", encoding="utf-8")

    with patch.object(grok_adapter, "_signed_in_auth_path", return_value=auth), patch(
        "shutil.which", return_value="/usr/bin/grok"
    ), patch("asyncio.create_subprocess_exec", side_effect=create_process):
        result = await grok_adapter.generate_response(
            "Reply with the single word pong.",
            model_name=MODEL,
            config={"timeout": 5},
        )

    assert result == "pong"
    command = seen["command"]
    assert Path(command[0]).name == "grok"
    assert command[command.index("--model") + 1] == MODEL
    assert "--no-subagents" in command
    assert command[command.index("--max-turns") + 1] == "1"
    cwd = command[command.index("--cwd") + 1]
    assert cwd.startswith("/tmp/pp_grok_cwd_")
    assert seen["kwargs"]["cwd"] == cwd
    assert seen["kwargs"]["start_new_session"] is True
    env = seen["kwargs"]["env"]
    assert "XAI_API_KEY" not in env
    assert "XAI_API_BASE_URL" not in env
    assert "api.x.ai" not in " ".join(command)
    # The read-only sandbox refuses to start when GROK_HOME is HOME or above it.
    assert env["HOME"].startswith("/tmp/pp_grok_home_")
    assert Path(env["GROK_HOME"]).parent == Path(env["HOME"])
    assert seen["auth_target"] == auth.resolve()
    assert seen["has_config"]
    assert not Path(cwd).exists()
    assert not Path(env["HOME"]).exists()


@pytest.mark.parametrize(
    "extra",
    [
        {"stopReason": "max_turn_requests", "subtype": "error", "is_error": True},
        {"stopReason": "max_tokens", "subtype": "success", "is_error": False},
        {"stopReason": "MaxTokens"},
        {"is_error": True},
    ],
)
def test_partial_text_is_not_accepted_as_an_answer(extra):
    from promptpressure.adapters.grok_adapter import _assistant_text

    with pytest.raises(RuntimeError, match="incomplete answer"):
        _assistant_text(json.dumps({"text": "Let me look that up.", **extra}))


@pytest.mark.parametrize(
    "extra",
    [{}, {"stopReason": "end_turn"}, {"stopReason": "EndTurn"}, {"stopReason": "refusal"}],
)
def test_complete_answers_are_accepted(extra):
    from promptpressure.adapters.grok_adapter import _assistant_text

    assert _assistant_text(json.dumps({"text": "pong", **extra})) == "pong"


def test_adapter_loader_registers_grok_name():
    from promptpressure.adapters import load_adapter

    assert callable(load_adapter("grok"))
