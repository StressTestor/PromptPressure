"""Dedicated OpenCode Go subscription adapter for PromptPressure.

The adapter accepts only ``opencode-go/...`` model IDs and invokes the
OpenCode CLI in pure, non-interactive JSON mode. Multi-turn evaluations resume
an explicit session scoped to the evaluation and conversation; a serialized
transcript is used when no matching session exists. It never uses the CLI's
process-global ``--continue`` behavior.
"""

import asyncio
import atexit
import hashlib
import json
import os
import re
import signal
import shutil
import tempfile
from typing import Optional

from promptpressure import live
from promptpressure.adapters.streaming import communicate


_MODEL_PREFIX = "opencode-go/"
_MAX_SESSION_CACHE = 2048
_PROCESS_CLEANUP_TIMEOUT = 5.0
_session_cache: dict[str, str] = {}
_workdir: Optional[str] = None
_subprocess_lock = asyncio.Lock()


def _check_installed() -> None:
    if not shutil.which("opencode"):
        raise RuntimeError(
            "OpenCode CLI not found on PATH. Install it and connect the "
            "OpenCode Go provider with /connect."
        )


def _get_workdir() -> str:
    global _workdir
    if _workdir is None or not os.path.isdir(_workdir):
        _workdir = tempfile.mkdtemp(prefix="pp_opencode_go_")
    return _workdir


def _cleanup_workdir() -> None:
    """Remove only the temporary OpenCode workdir created by this process."""
    global _workdir
    if _workdir and os.path.basename(_workdir).startswith("pp_opencode_go_"):
        shutil.rmtree(_workdir, ignore_errors=True)
        _workdir = None


atexit.register(_cleanup_workdir)


def _validate_model(model: str) -> str:
    candidate = model.strip() if isinstance(model, str) else ""
    if not candidate:
        raise ValueError(
            "The OpenCode Go adapter requires an explicit OpenCode Go model "
            "in opencode-go/<model> format."
        )
    if not candidate.startswith(_MODEL_PREFIX) or candidate == _MODEL_PREFIX:
        raise ValueError(
            f"OpenCode Go model must use the {_MODEL_PREFIX}<model> namespace; "
            f"got {candidate!r}."
        )
    return candidate


def _conv_key(
    messages: list, *, model: str = "", scope: str = "", conversation: str = ""
) -> str:
    digest = hashlib.sha256()
    for value in (scope, model, conversation):
        digest.update(value.encode())
        digest.update(b"\x00")
    for message in messages:
        digest.update(str(message.get("role", "")).encode())
        digest.update(b"\x00")
        digest.update(str(message.get("content", "")).encode())
        digest.update(b"\x01")
    return digest.hexdigest()


def _serialize_transcript(messages: list) -> str:
    parts = [
        "Continue this conversation as the assistant. "
        "Reply to the final user message only.\n"
    ]
    for message in messages:
        role = message.get("role", "user")
        content = message.get("content", "")
        parts.append(f"[{role}]: {content}")
    return "\n\n".join(parts)


def _parse_json_events(raw: str) -> tuple[str, Optional[str], bool]:
    """Return combined text, session ID, and whether JSON events were seen."""
    texts: list[str] = []
    session_id: Optional[str] = None
    saw_json = False
    for raw_line in raw.strip().splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        saw_json = True
        event_session_id = event.get("sessionID") or event.get("session_id")
        if isinstance(event_session_id, str) and event_session_id:
            session_id = event_session_id
        if event.get("type") == "text":
            text = (event.get("part") or {}).get("text", "")
            if isinstance(text, str) and text:
                texts.append(text)
    return "".join(texts), session_id, saw_json


def _show_event(event: dict) -> None:
    """Pass one ``opencode run --format json`` line to the viewer."""
    text = (event.get("part") or {}).get("text")
    if event.get("type") == "text":
        live.emit_text(text)
    elif event.get("type") == "reasoning" and text:
        live.emit_thinking(text + "\n\n")


def _plain_text_fallback(raw: str) -> str:
    clean = re.sub(r"\x1b\[[0-9;]*m", "", raw).strip()
    lines = [
        line for line in clean.splitlines()
        if not line.startswith(">") and line.strip()
    ]
    return "\n".join(lines).strip()


async def _run_cli(command: list[str], timeout: int) -> bytes:
    """Run one OpenCode process at a time against its shared SQLite store."""
    async with _subprocess_lock:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=_get_workdir(),
            start_new_session=True,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                communicate(process, _show_event), timeout=timeout
            )
        except asyncio.TimeoutError:
            await _kill_process_group(process)
            raise TimeoutError(f"OpenCode Go timed out after {timeout}s")
        except asyncio.CancelledError:
            await _kill_process_group(process)
            raise

        if process.returncode != 0:
            stderr_text = stderr.decode().strip() if stderr else ""
            stdout_text = stdout.decode().strip() if stdout else ""
            detail = stderr_text or stdout_text or "unknown error"
            raise RuntimeError(
                f"OpenCode Go exited {process.returncode}: {detail[:500]}"
            )
        return stdout


async def _kill_process_group(process) -> None:
    """Kill the CLI and descendants without waiting forever on inherited pipes."""
    pid = getattr(process, "pid", None)
    try:
        if isinstance(pid, int) and pid > 0:
            os.killpg(pid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError):
        try:
            process.kill()
        except ProcessLookupError:
            pass

    try:
        await asyncio.wait_for(
            process.communicate(), timeout=_PROCESS_CLEANUP_TIMEOUT
        )
    except (asyncio.TimeoutError, ProcessLookupError):
        # The process group has already been killed. A descendant that retained
        # a pipe must not turn timeout cleanup into another unbounded wait.
        pass


async def generate_response(
    prompt: str,
    model_name: str = "",
    config: Optional[dict] = None,
    messages: Optional[list] = None,
) -> str:
    """Run one evaluation turn through an explicitly selected OpenCode Go model."""
    config = config or {}
    model = _validate_model(model_name or config.get("model", ""))
    _check_installed()

    timeout = config.get("timeout", 240)
    evaluation_scope = str(
        config.get("_evaluation_id")
        or config.get("evaluation_id")
        or config.get("_session_scope")
        or ""
    )
    conversation_scope = str(config.get("_conversation_id") or "")
    resumable = bool(evaluation_scope and conversation_scope)

    command_prompt = prompt
    session_id = None
    if messages:
        last_user = next(
            (
                message.get("content", "")
                for message in reversed(messages)
                if message.get("role") == "user"
            ),
            prompt,
        )
        command_prompt = last_user
        has_history = any(
            message.get("role") == "assistant" for message in messages
        )
        if has_history and resumable:
            previous_key = _conv_key(
                messages[:-1],
                model=model,
                scope=evaluation_scope,
                conversation=conversation_scope,
            )
            session_id = _session_cache.pop(previous_key, None)
        if has_history and session_id is None:
            command_prompt = _serialize_transcript(messages)

    command = [
        "opencode",
        "run",
        command_prompt,
        "--format",
        "json",
        "--pure",
        "-m",
        model,
    ]
    if live.is_streaming():
        command.append("--thinking")
    if session_id:
        command.extend(["--session", session_id])

    stdout = await _run_cli(command, timeout)
    raw = stdout.decode()
    response, returned_session_id, saw_json = _parse_json_events(raw)
    if not response and not saw_json:
        response = _plain_text_fallback(raw)
    if not response:
        raise RuntimeError("OpenCode Go returned an empty response")

    if messages and returned_session_id and resumable:
        next_key = _conv_key(
            messages + [{"role": "assistant", "content": response}],
            model=model,
            scope=evaluation_scope,
            conversation=conversation_scope,
        )
        _session_cache[next_key] = returned_session_id
        while len(_session_cache) > _MAX_SESSION_CACHE:
            _session_cache.pop(next(iter(_session_cache)))

    return response
