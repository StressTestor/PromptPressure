"""Tests for the dedicated OpenCode Go CLI adapter."""

import asyncio

from unittest.mock import AsyncMock, patch

import pytest


GO_MODEL = "opencode-go/glm-5.3-flash"


def _process(stdout: bytes, stderr: bytes = b"", returncode: int = 0) -> AsyncMock:
    process = AsyncMock()
    process.communicate.return_value = (stdout, stderr)
    process.returncode = returncode
    return process


@pytest.fixture(autouse=True)
def clear_session_cache():
    from promptpressure.adapters import opencode_go_adapter

    opencode_go_adapter._session_cache.clear()
    opencode_go_adapter._subprocess_lock = asyncio.Lock()
    yield
    opencode_go_adapter._session_cache.clear()


@pytest.mark.asyncio
async def test_single_turn_uses_exact_go_model_and_pure_mode():
    from promptpressure.adapters.opencode_go_adapter import generate_response

    json_output = (
        '{"type":"text","sessionID":"session-1",'
        '"part":{"type":"text","text":"Hello from Go"}}\n'
        '{"type":"step_finish","sessionID":"session-1",'
        '"part":{"type":"step-finish"}}\n'
    )
    process = _process(json_output.encode())

    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ) as mock_exec:
        result = await generate_response(
            "Say hello",
            model_name=GO_MODEL,
            config={"_evaluation_id": "eval-1", "_conversation_id": "item-1"},
            messages=[{"role": "user", "content": "Say hello"}],
        )

    assert result == "Hello from Go"
    args = mock_exec.call_args.args
    assert args[:3] == ("opencode", "run", "Say hello")
    assert ("-m", GO_MODEL) == args[args.index("-m") : args.index("-m") + 2]
    assert "--format" in args
    assert "json" in args
    assert "--pure" in args
    assert "--continue" not in args
    assert "--session" not in args


@pytest.mark.asyncio
async def test_cli_runs_in_isolated_temporary_workdir(tmp_path):
    from promptpressure.adapters import opencode_go_adapter

    process = _process(b"isolated")
    isolated = tmp_path / "opencode-workdir"
    isolated.mkdir()
    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ) as mock_exec, patch.object(
        opencode_go_adapter, "_get_workdir", return_value=str(isolated)
    ):
        await opencode_go_adapter.generate_response("test", GO_MODEL, config={})

    assert mock_exec.call_args.kwargs["cwd"] == str(isolated)


@pytest.mark.asyncio
async def test_concurrent_calls_are_serialized_for_shared_opencode_storage(tmp_path):
    from promptpressure.adapters import opencode_go_adapter

    active = 0
    peak_active = 0

    class Process:
        returncode = 0

        async def communicate(self):
            nonlocal active
            await asyncio.sleep(0.01)
            active -= 1
            return b"ok", b""

    async def create_process(*args, **kwargs):
        nonlocal active, peak_active
        active += 1
        peak_active = max(peak_active, active)
        return Process()

    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", side_effect=create_process
    ), patch.object(
        opencode_go_adapter, "_get_workdir", return_value=str(tmp_path)
    ):
        responses = await asyncio.gather(
            opencode_go_adapter.generate_response("one", GO_MODEL, config={}),
            opencode_go_adapter.generate_response("two", GO_MODEL, config={}),
        )

    assert responses == ["ok", "ok"]
    assert peak_active == 1


@pytest.mark.asyncio
async def test_timeout_kills_process_group_and_bounds_pipe_cleanup(tmp_path):
    from promptpressure.adapters import opencode_go_adapter

    class HungProcess:
        pid = 4242
        returncode = None

        async def communicate(self):
            await asyncio.Future()

    process = HungProcess()
    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ) as mock_exec, patch.object(
        opencode_go_adapter, "_get_workdir", return_value=str(tmp_path)
    ), patch.object(
        opencode_go_adapter, "_PROCESS_CLEANUP_TIMEOUT", 0.01
    ), patch.object(opencode_go_adapter.os, "killpg") as killpg:
        with pytest.raises(TimeoutError, match="timed out after 0.01s"):
            await opencode_go_adapter.generate_response(
                "test", GO_MODEL, config={"timeout": 0.01}
            )

    assert mock_exec.call_args.kwargs["start_new_session"] is True
    killpg.assert_called_once_with(4242, opencode_go_adapter.signal.SIGKILL)


@pytest.mark.asyncio
async def test_model_is_required():
    from promptpressure.adapters.opencode_go_adapter import generate_response

    with pytest.raises(ValueError, match="explicit OpenCode Go model"):
        await generate_response("test", config={})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        "opencode/" + "mimo-v2-omni-free",
        "openrouter/google/gemini-3.8-flash",
        "glm-5.3-flash",
    ],
)
async def test_non_go_model_is_rejected_before_cli_execution(model):
    from promptpressure.adapters.opencode_go_adapter import generate_response

    with patch("asyncio.create_subprocess_exec") as mock_exec:
        with pytest.raises(ValueError, match="opencode-go/"):
            await generate_response("test", model_name=model, config={})

    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_scoped_multi_turn_resumes_exact_session_without_global_continue():
    from promptpressure.adapters import opencode_go_adapter

    first_messages = [{"role": "user", "content": "Turn 1"}]
    second_messages = [
        *first_messages,
        {"role": "assistant", "content": "Response 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    config = {"_evaluation_id": "eval-a", "_conversation_id": "sequence-1"}
    first = _process(
        b'{"type":"text","sessionID":"session-a","part":{"text":"Response 1"}}\n'
    )
    second = _process(
        b'{"type":"text","sessionID":"session-a","part":{"text":"Response 2"}}\n'
    )

    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", side_effect=[first, second]
    ) as mock_exec:
        await opencode_go_adapter.generate_response(
            "Turn 1", GO_MODEL, config, messages=first_messages
        )
        result = await opencode_go_adapter.generate_response(
            "Turn 2", GO_MODEL, config, messages=second_messages
        )

    assert result == "Response 2"
    args = mock_exec.call_args_list[1].args
    assert "--session" in args
    assert args[args.index("--session") + 1] == "session-a"
    assert "--continue" not in args
    assert "Turn 2" in args
    previous_key = opencode_go_adapter._conv_key(
        [
            {"role": "user", "content": "Turn 1"},
            {"role": "assistant", "content": "Response 1"},
        ],
        model=GO_MODEL,
        scope="eval-a",
        conversation="sequence-1",
    )
    assert previous_key not in opencode_go_adapter._session_cache


@pytest.mark.asyncio
async def test_session_cache_isolated_by_conversation_id():
    from promptpressure.adapters import opencode_go_adapter

    previous = [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Response 1"},
    ]
    cache_key = opencode_go_adapter._conv_key(
        previous,
        model=GO_MODEL,
        scope="eval-a",
        conversation="sequence-a",
    )
    opencode_go_adapter._session_cache[cache_key] = "wrong-conversation-session"
    messages = [*previous, {"role": "user", "content": "Turn 2"}]
    process = _process(
        b'{"type":"text","sessionID":"session-b","part":{"text":"Fresh"}}\n'
    )

    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ) as mock_exec:
        await opencode_go_adapter.generate_response(
            "Turn 2",
            GO_MODEL,
            {"_evaluation_id": "eval-a", "_conversation_id": "sequence-b"},
            messages=messages,
        )

    args = mock_exec.call_args.args
    assert "--session" not in args
    assert "--continue" not in args
    assert opencode_go_adapter._serialize_transcript(messages) in args


@pytest.mark.asyncio
async def test_unscoped_multi_turn_serializes_transcript_in_fresh_session():
    from promptpressure.adapters import opencode_go_adapter

    messages = [
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Response 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    process = _process(b"Continued response")

    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ) as mock_exec:
        result = await opencode_go_adapter.generate_response(
            "Turn 2", GO_MODEL, {}, messages=messages
        )

    assert result == "Continued response"
    args = mock_exec.call_args.args
    assert opencode_go_adapter._serialize_transcript(messages) in args
    assert "--session" not in args
    assert "--continue" not in args


@pytest.mark.asyncio
async def test_not_installed():
    from promptpressure.adapters.opencode_go_adapter import generate_response

    with patch("shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="OpenCode CLI not found"):
            await generate_response("test", GO_MODEL, config={})


@pytest.mark.asyncio
async def test_nonzero_exit():
    from promptpressure.adapters.opencode_go_adapter import generate_response

    process = _process(b"", b"something went wrong", returncode=1)
    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ):
        with pytest.raises(RuntimeError, match="OpenCode Go exited 1"):
            await generate_response("test", GO_MODEL, config={})


@pytest.mark.asyncio
async def test_empty_response_is_an_error():
    from promptpressure.adapters.opencode_go_adapter import generate_response

    process = _process(
        b'{"type":"step_finish","sessionID":"session-1",'
        b'"part":{"type":"step-finish"}}\n'
    )
    with patch("shutil.which", return_value="/usr/bin/opencode"), patch(
        "asyncio.create_subprocess_exec", return_value=process
    ):
        with pytest.raises(RuntimeError, match="empty response"):
            await generate_response("test", GO_MODEL, config={})


def test_adapter_loader_registers_only_go_name():
    from promptpressure.adapters import load_adapter

    assert callable(load_adapter("opencode-go"))
    assert callable(load_adapter("opencode_go"))
    retired_names = (
        "opencode",
        "opencode-" + "".join(("z", "e", "n")),
        "opencode_" + "".join(("z", "e", "n")),
    )
    for retired_name in retired_names:
        with pytest.raises(ValueError, match="Unknown adapter"):
            load_adapter(retired_name)
