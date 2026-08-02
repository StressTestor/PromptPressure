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
to a JSONL sidecar (config "usage_log", default /dev/shm/pp_claude_usage.jsonl).
"""

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from typing import Optional

_session_cache: dict = {}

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


def _conv_key(messages: list) -> str:
    h = hashlib.sha256()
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
    path = (config or {}).get("usage_log") or "/dev/shm/pp_claude_usage.jsonl"
    try:
        with open(path, "a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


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

    stdin_prompt = prompt
    resume_sid = None
    cache_key_prev = None

    if messages:
        last_user = next(
            (m["content"] for m in reversed(messages) if m.get("role") == "user"),
            prompt,
        )
        stdin_prompt = last_user
        has_history = any(m.get("role") == "assistant" for m in messages)
        if has_history:
            cache_key_prev = _conv_key(messages[:-1])
            resume_sid = _session_cache.get(cache_key_prev)
            if resume_sid is None:
                stdin_prompt = _serialize_transcript(messages)

    cmd = [
        "claude", "-p",
        "--output-format", "json",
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
            proc.communicate(input=stdin_prompt.encode()), timeout=timeout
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
        data = json.loads(stdout.decode())
    except json.JSONDecodeError:
        raise RuntimeError(
            f"Claude Code returned non-JSON output: {stdout.decode()[:300]}"
        )

    if data.get("is_error"):
        raise RuntimeError(f"Claude Code error result: {str(data)[:500]}")

    result_text = (data.get("result") or "").strip()
    sid = data.get("session_id")

    if messages and sid:
        next_key = _conv_key(
            messages + [{"role": "assistant", "content": result_text}]
        )
        _session_cache[next_key] = sid

    _log_usage(config, {
        "session_id": sid,
        "model": model,
        "resumed": bool(resume_sid),
        "transcript_fallback": bool(messages and cache_key_prev and not resume_sid),
        "usage": data.get("usage", {}),
        "total_cost_usd": data.get("total_cost_usd"),
        "duration_ms": data.get("duration_ms"),
        "num_turns": data.get("num_turns"),
    })

    if not result_text:
        raise RuntimeError(f"Claude Code returned empty result: {str(data)[:300]}")

    return result_text
