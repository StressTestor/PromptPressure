"""
Claude Code CLI adapter for PromptPressure.

Uses `claude -p --output-format json` for non-interactive evaluation.
No API key needed, runs on the signed-in Claude Code subscription.

Single-turn: prompt piped via stdin, fresh session per item.
Multi-turn: real turn-by-turn resume. Each call returns a session_id;
we cache it keyed on the conversation prefix so the next turn can
`--resume` the same session even with concurrent workers. Falls back to
a serialized transcript if the cache misses.

Tools and MCP servers are disabled so responses are pure chat output,
comparable to a bare API run. Token usage and cost per call are appended
to a JSONL sidecar (config "usage_log", defaulting to the system temp directory).
"""

import asyncio
import atexit
import hashlib
import json
import os
import shutil
import tempfile
import warnings
from pathlib import Path
from typing import Optional

from promptpressure import live
from promptpressure.adapters.streaming import communicate

_session_cache: dict = {}
_MAX_SESSION_CACHE = 2048

_DENY_TOOLS = [
    "Bash", "Edit", "Write", "Read", "Glob", "Grep", "WebSearch",
    "WebFetch", "Task", "NotebookEdit", "TodoWrite", "SlashCommand",
]

_workdir = None


def _check_installed():
    if not shutil.which("claude"):
        raise RuntimeError(
            "Claude Code CLI not found on PATH. "
            "Install it: https://docs.anthropic.com/en/docs/claude-code"
        )


def _get_workdir():
    global _workdir
    if _workdir is None or not os.path.isdir(_workdir):
        _workdir = tempfile.mkdtemp(prefix="pp_claude_")
    return _workdir


def _cleanup_workdir():
    """Remove only the temporary Claude workdir created by this process."""
    global _workdir
    if _workdir and os.path.basename(_workdir).startswith("pp_claude_"):
        shutil.rmtree(_workdir, ignore_errors=True)
        _workdir = None


atexit.register(_cleanup_workdir)


def _conv_key(
    messages: list, *, model: str = "", scope: str = "", conversation: str = ""
) -> str:
    h = hashlib.sha256()
    h.update(scope.encode())
    h.update(b"\x00")
    h.update(model.encode())
    h.update(b"\x00")
    h.update(conversation.encode())
    h.update(b"\x00")
    for m in messages:
        h.update(m.get("role", "").encode())
        h.update(b"\x00")
        h.update(m.get("content", "").encode())
        h.update(b"\x01")
    return h.hexdigest()


def _serialize_transcript(messages: list) -> str:
    parts = [
        "Continue this conversation as the assistant. "
        "Reply to the final user message only.\n"
    ]
    for m in messages:
        parts.append(f"[{m.get('role', 'user')}]: {m.get('content', '')}")
    return "\n\n".join(parts)


def _log_usage(config: dict, record: dict):
    path = Path(
        (config or {}).get("usage_log")
        or Path(tempfile.gettempdir()) / "pp_claude_usage.jsonl"
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as error:
        warnings.warn(
            f"Could not write Claude Code usage log {path}: {error}",
            RuntimeWarning,
            stacklevel=2,
        )


def _show_event(event: dict) -> None:
    """Pass one stream-json line to the viewer."""
    if event.get("type") != "stream_event":
        return
    delta = (event.get("event") or {}).get("delta") or {}
    if delta.get("type") == "text_delta":
        live.emit_text(delta.get("text"))
    elif delta.get("type") == "thinking_delta":
        live.emit_thinking(delta.get("thinking"))


def _parse_result(raw: str) -> dict:
    """Read the result object from ``json`` or ``stream-json`` output."""
    if not live.is_streaming():
        return json.loads(raw)
    for line in reversed(raw.splitlines()):
        if line.strip():
            event = json.loads(line)
            if isinstance(event, dict) and event.get("type") == "result":
                return event
    raise json.JSONDecodeError("no result event", raw, 0)


async def generate_response(
    prompt: str,
    model_name: str = "",
    config: Optional[dict] = None,
    messages: Optional[list] = None,
) -> str:
    _check_installed()
    config = config or {}
    timeout = config.get("timeout", 240)
    model = model_name or config.get("model", "") or config.get("model_name", "")
    evaluation_scope = str(
        config.get("_evaluation_id")
        or config.get("evaluation_id")
        or config.get("_session_scope")
        or ""
    )
    conversation_scope = str(config.get("_conversation_id") or "")
    resumable = bool(evaluation_scope and conversation_scope)

    stdin_prompt = prompt
    resume_sid = None
    cache_key_prev = None
    transcript_fallback = False

    if messages:
        last_user = next(
            (m["content"] for m in reversed(messages) if m.get("role") == "user"),
            prompt,
        )
        stdin_prompt = last_user
        has_history = any(m.get("role") == "assistant" for m in messages)
        if has_history and resumable:
            cache_key_prev = _conv_key(
                messages[:-1],
                model=model,
                scope=evaluation_scope,
                conversation=conversation_scope,
            )
            resume_sid = _session_cache.pop(cache_key_prev, None)
        if has_history and resume_sid is None:
            stdin_prompt = _serialize_transcript(messages)
            transcript_fallback = True

    cmd = [
        "claude", "-p",
        "--output-format", *(
            ("stream-json", "--verbose", "--include-partial-messages")
            if live.is_streaming() else ("json",)
        ),
        "--strict-mcp-config",
        "--disallowedTools", *_DENY_TOOLS,
    ]
    if model:
        cmd.extend(["--model", model])
    if resume_sid:
        cmd.extend(["--resume", resume_sid])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=_get_workdir(),
    )

    try:
        stdout, stderr = await asyncio.wait_for(
            communicate(proc, _show_event, input=stdin_prompt.encode()), timeout=timeout
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise TimeoutError(f"Claude Code timed out after {timeout}s")

    if proc.returncode != 0:
        err = stderr.decode().strip() if stderr else ""
        out = stdout.decode().strip() if stdout else ""
        detail = err or out or "unknown error"
        raise RuntimeError(f"Claude Code exited {proc.returncode}: {detail[:500]}")

    try:
        data = _parse_result(stdout.decode())
    except json.JSONDecodeError:
        raise RuntimeError(
            f"Claude Code returned non-JSON output: {stdout.decode()[:300]}"
        )

    if data.get("is_error"):
        raise RuntimeError(f"Claude Code error result: {str(data)[:500]}")

    result_text = (data.get("result") or "").strip()
    sid = data.get("session_id")

    if messages and sid and resumable:
        next_key = _conv_key(
            messages + [{"role": "assistant", "content": result_text}],
            model=model,
            scope=evaluation_scope,
            conversation=conversation_scope,
        )
        _session_cache[next_key] = sid
        while len(_session_cache) > _MAX_SESSION_CACHE:
            _session_cache.pop(next(iter(_session_cache)))

    _log_usage(config, {
        "session_id": sid,
        "model": model,
        "resumed": bool(resume_sid),
        "transcript_fallback": transcript_fallback,
        "usage": data.get("usage", {}),
        "total_cost_usd": data.get("total_cost_usd"),
        "duration_ms": data.get("duration_ms"),
        "num_turns": data.get("num_turns"),
    })

    if not result_text:
        raise RuntimeError(f"Claude Code returned empty result: {str(data)[:300]}")

    return result_text
