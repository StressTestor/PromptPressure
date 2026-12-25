"""Dedicated Codex CLI candidate adapter for PromptPressure.

Each call runs in a fresh, ephemeral Codex session with user configuration,
project rules, tools, plugins, and filesystem writes disabled. Multi-turn
entries are represented as a serialized transcript because ephemeral sessions
are intentionally not resumable.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import tempfile
from pathlib import Path
from typing import Optional

from promptpressure import live
from promptpressure.adapters.streaming import communicate


_PROCESS_CLEANUP_TIMEOUT = 5.0
_DISABLED_FEATURES = (
    "apps",
    "browser_use",
    "computer_use",
    "image_generation",
    "multi_agent",
    "plugins",
    "shell_tool",
    "skill_search",
    "unified_exec",
)


def _validate_model(model: str) -> str:
    candidate = model.strip() if isinstance(model, str) else ""
    if not candidate:
        raise ValueError("The Codex adapter requires an explicit Codex model.")
    return candidate


def _resolve_codex_bin(config: dict) -> str:
    configured = str(config.get("codex_bin") or "codex").strip()
    if not configured or shutil.which(configured) is None:
        raise RuntimeError(
            "Codex CLI not found on PATH or at the configured codex_bin path."
        )
    return configured


def _serialize_transcript(messages: list) -> str:
    parts = [
        "Continue this conversation as the assistant. "
        "Reply to the final user message only.\n"
    ]
    for message in messages:
        role = str(message.get("role", "user"))
        content = str(message.get("content", ""))
        parts.append(f"[{role}]: {content}")
    return "\n\n".join(parts)


def _structured_error(raw: str) -> str:
    """Return the final actionable error from Codex's JSONL event stream."""
    messages: list[str] = []
    for raw_line in raw.splitlines():
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "error" and isinstance(event.get("message"), str):
            messages.append(event["message"])
        elif event_type == "turn.failed":
            error = event.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                messages.append(error["message"])
        elif event_type == "item.completed":
            item = event.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") == "error"
                and isinstance(item.get("message"), str)
            ):
                messages.append(item["message"])
    return messages[-1].strip() if messages else ""


def build_codex_command(
    *,
    codex_bin: str,
    model: str,
    reasoning_effort: str,
    output_path: Path,
    workdir: Path,
) -> list[str]:
    """Build a no-tools Codex command; the candidate prompt is sent on stdin."""
    command = [
        codex_bin,
        "exec",
        "--strict-config",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--model",
        model,
        "--json",
        "--color",
        "never",
        "--output-last-message",
        str(output_path),
        "--cd",
        str(workdir),
        "-c",
        f"model_reasoning_effort={json.dumps(reasoning_effort)}",
        "-c",
        'approval_policy="never"',
    ]
    for feature in _DISABLED_FEATURES:
        command.extend(["--disable", feature])
    command.append("-")
    return command


def _show_event(event: dict) -> None:
    """Pass one ``codex exec --json`` line to the viewer.

    Codex reports whole items, so its replies arrive in one piece.
    """
    if event.get("type") != "item.completed":
        return
    item = event.get("item") or {}
    if item.get("type") == "reasoning" and item.get("text"):
        live.emit_thinking(item["text"] + "\n\n")
    elif item.get("type") == "agent_message":
        live.emit_text(item.get("text"))


async def _kill_process_group(process) -> None:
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
        pass


async def generate_response(
    prompt: str,
    model_name: str = "",
    config: Optional[dict] = None,
    messages: Optional[list] = None,
) -> str:
    """Run one PromptPressure turn through an exact Codex model route."""
    config = config or {}
    model = _validate_model(model_name or config.get("model", ""))
    codex_bin = _resolve_codex_bin(config)
    timeout = config.get("timeout", 240)
    reasoning_effort = str(
        config.get("codex_reasoning_effort")
        or config.get("reasoning_effort")
        or "low"
    )
    stdin_prompt = _serialize_transcript(messages) if messages else prompt

    workdir = Path(tempfile.mkdtemp(prefix="pp_codex_"))
    output_path = workdir / "final-response.txt"
    command = build_codex_command(
        codex_bin=codex_bin,
        model=model,
        reasoning_effort=reasoning_effort,
        output_path=output_path,
        workdir=workdir,
    )

    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workdir),
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                communicate(process, _show_event, input=stdin_prompt.encode()),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            await _kill_process_group(process)
            raise TimeoutError(f"Codex CLI timed out after {timeout}s")
        except asyncio.CancelledError:
            await _kill_process_group(process)
            raise

        if process.returncode != 0:
            error_text = stderr.decode(errors="replace").strip()
            output_text = stdout.decode(errors="replace").strip()
            detail = (
                _structured_error(output_text)
                or error_text[-1000:]
                or output_text[-1000:]
                or "unknown error"
            )
            raise RuntimeError(
                f"Codex CLI exited {process.returncode}: {detail[:1000]}"
            )

        response = (
            output_path.read_text(encoding="utf-8").strip()
            if output_path.exists()
            else ""
        )
        if not response:
            raise RuntimeError("Codex CLI returned an empty final response")
        return response
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
