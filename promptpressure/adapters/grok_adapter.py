"""Headless Grok CLI candidate adapter for PromptPressure.

Each call is a fresh single turn of `grok -p`. The working directory, HOME and
GROK_HOME are empty temp dirs so project and home instruction files are not
loaded. GROK_HOME is a subfolder of HOME because newer CLI builds refuse the
read-only sandbox when the two are the same folder. Tools, subagents, and plan
mode are disabled. Multi-turn entries are one serialized transcript, never a
resumed session.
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
_PROMPT_FILE_THRESHOLD = 8000
_SYSTEM_PROMPT = "Answer the user message directly."
_DISABLED_TOOLS = (
    "read_file",
    "search_replace",
    "write",
    "grep",
    "list_dir",
    "run_terminal_cmd",
    "run_terminal_command",
    "web_search",
    "web_fetch",
    "open_page",
    "open_page_with_find",
    "todo_write",
    "task",
    "spawn_subagent",
    "Agent",
    "search_tool",
    "use_tool",
    "workflow",
    "monitor",
    "scheduler_create",
    "scheduler_delete",
    "scheduler_list",
    "kill_command_or_subagent",
    "get_command_or_subagent_output",
    "wait_commands_or_subagents",
    "image_gen",
    "image_edit",
    "image_to_video",
    "reference_to_video",
    "video_gen",
    "enter_plan_mode",
    "exit_plan_mode",
    "ask_user_question",
    "x_user_search",
    "x_semantic_search",
    "x_keyword_search",
    "x_thread_fetch",
    "memory_search",
    "update_goal",
    "lsp",
    "apply_patch",
    "skill",
    "hashline_read",
    "hashline_edit",
    "hashline_grep",
    "send_subagent_message",
    "send_feedback",
    "bash",
    "create_plan",
    "await_shell",
    "view_image",
    "XSearch",
)
# Stop reasons that leave partial text. Compared without case or separators.
# A refusal is a complete answer, so it is not listed.
_INCOMPLETE_STOP_REASONS = frozenset(
    {"maxturnrequests", "maxturns", "maxtokens", "cancelled"}
)
_COMPAT_ENV = {
    "GROK_CLAUDE_AGENTS_ENABLED": "false",
    "GROK_CLAUDE_HOOKS_ENABLED": "false",
    "GROK_CLAUDE_MCPS_ENABLED": "false",
    "GROK_CLAUDE_RULES_ENABLED": "false",
    "GROK_CLAUDE_SKILLS_ENABLED": "false",
    "GROK_CURSOR_AGENTS_ENABLED": "false",
    "GROK_CURSOR_HOOKS_ENABLED": "false",
    "GROK_CURSOR_MCPS_ENABLED": "false",
    "GROK_CURSOR_RULES_ENABLED": "false",
    "GROK_CURSOR_SKILLS_ENABLED": "false",
}


def _validate_model(model: str) -> str:
    candidate = model.strip() if isinstance(model, str) else ""
    if not candidate:
        raise ValueError("The Grok adapter requires an explicit Grok model.")
    return candidate


def _resolve_grok_bin(config: dict) -> str:
    configured = str(config.get("grok_bin") or "grok").strip() or "grok"
    resolved = shutil.which(configured)
    if not resolved:
        raise RuntimeError(
            "Grok CLI not found on PATH or at the configured grok_bin path."
        )
    return resolved


def _signed_in_auth_path() -> Path:
    """Locate the existing CLI login file without reading it."""
    roots: list[Path] = []
    configured_home = os.environ.get("GROK_HOME")
    if configured_home:
        roots.append(Path(configured_home))
    roots.append(Path.home() / ".grok")
    seen: set[Path] = set()
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        candidate = root / "auth.json"
        if candidate.exists():
            return candidate
    raise RuntimeError("Grok CLI is not signed in. Run `grok login` first.")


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


def _isolated_config(home: Path) -> str:
    ignored = [
        home / "bundled" / "skills",
        home / "skills",
        home / "plugins",
    ]
    lines = [
        "[cli]",
        "auto_update = false",
        "",
        "[features]",
        "telemetry = false",
        "",
        "[compat.cursor]",
        "skills = false",
        "rules = false",
        "agents = false",
        "mcps = false",
        "hooks = false",
        "sessions = false",
        "",
        "[compat.claude]",
        "skills = false",
        "rules = false",
        "agents = false",
        "mcps = false",
        "hooks = false",
        "sessions = false",
        "",
        "[compat.codex]",
        "sessions = false",
        "",
        "[skills]",
        "ignore = [" + ", ".join(json.dumps(str(path)) for path in ignored) + "]",
        "",
        "[plugins]",
        "paths = []",
        "",
    ]
    return "\n".join(lines)


def _prepare_isolated_home(home: Path) -> None:
    auth = _signed_in_auth_path()
    (home / "skills").mkdir(exist_ok=True)
    (home / "plugins").mkdir(exist_ok=True)
    (home / "bundled" / "skills").mkdir(parents=True, exist_ok=True)
    (home / "auth.json").symlink_to(auth)
    (home / "config.toml").write_text(_isolated_config(home), encoding="utf-8")


def _subprocess_env(home: Path, grok_home: Path) -> dict[str, str]:
    env = dict(os.environ)
    # Keep the signed-in CLI session. Do not forward API routing.
    env.pop("XAI_API_KEY", None)
    env.pop("XAI_API_BASE_URL", None)
    env["HOME"] = str(home)
    env["GROK_HOME"] = str(grok_home)
    env["GROK_MEMORY"] = "0"
    env["GROK_DISABLE_AUTOUPDATER"] = "1"
    env["GROK_WORKFLOWS"] = "0"
    env.update(_COMPAT_ENV)
    return env


def build_grok_command(
    *,
    grok_bin: str,
    model: str,
    cwd: Path,
    prompt: str | None = None,
    prompt_file: Path | None = None,
) -> list[str]:
    """Build one headless no-tools Grok command. Exactly one prompt source."""
    if (prompt is None) == (prompt_file is None):
        raise ValueError("Pass exactly one of prompt or prompt_file.")
    command = [
        grok_bin,
        "--model",
        model,
        "--output-format",
        "streaming-json" if live.is_streaming() else "json",
        "--verbatim",
        "--no-subagents",
        "--max-turns",
        "1",
        "--no-plan",
        "--disable-web-search",
        "--disallowed-tools",
        ",".join(_DISABLED_TOOLS),
        "--system-prompt-override",
        _SYSTEM_PROMPT,
        "--cwd",
        str(cwd),
        "--sandbox",
        "read-only",
        "--no-auto-update",
    ]
    if prompt_file is not None:
        command.extend(["--prompt-file", str(prompt_file)])
    else:
        command.extend(["-p", prompt or ""])
    return command


def _parse_json_object(raw: str) -> dict:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start == -1 or end <= start:
            raise RuntimeError("Grok CLI stdout was not JSON")
        try:
            payload = json.loads(raw[start : end + 1])
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Grok CLI stdout was not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Grok CLI JSON response was not an object")
    return payload


def _show_event(event: dict) -> None:
    """Pass one ``streaming-json`` line to the viewer."""
    if event.get("type") == "text":
        live.emit_text(event.get("data"))
    elif event.get("type") == "thought":
        live.emit_thinking(event.get("data"))


def _join_stream(raw: str) -> dict:
    """Rebuild the ``json`` payload from ``streaming-json`` lines."""
    payload: dict = {}
    text: list[str] = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "text" and isinstance(event.get("data"), str):
            text.append(event["data"])
        elif event.get("type") == "error":
            payload["error"] = event.get("message")
        elif event.get("type") == "end":
            payload.update(event)
    # A stream that ends in an error or without `end` is not a whole reply.
    if "error" not in payload and payload.get("type") == "end":
        payload["text"] = "".join(text)
    return payload


def _assistant_text(stdout: str) -> str:
    raw = stdout.strip()
    if not raw:
        raise RuntimeError("Grok CLI returned empty stdout")
    if live.is_streaming():
        payload = _join_stream(raw)
    else:
        payload = _parse_json_object(raw)
        live.emit_thinking(payload.get("thought"))
    stop_reason = str(payload.get("stopReason") or "")
    normalized = "".join(ch for ch in stop_reason.lower() if ch.isalnum())
    if normalized in _INCOMPLETE_STOP_REASONS or (
        payload.get("is_error") is True and normalized != "refusal"
    ):
        raise RuntimeError(
            "Grok CLI returned an incomplete answer "
            f"({stop_reason or payload.get('subtype') or 'is_error'})"
        )
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        reason = payload.get("stopReason") or payload.get("error") or "empty text"
        raise RuntimeError(f"Grok CLI returned no assistant text ({reason})")
    return text.strip()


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
    """Run one PromptPressure turn through a headless Grok CLI session."""
    config = config or {}
    model = _validate_model(model_name or config.get("model", ""))
    grok_bin = _resolve_grok_bin(config)
    timeout = float(config.get("timeout", 240))
    rendered = _serialize_transcript(messages) if messages else prompt
    if not isinstance(rendered, str):
        rendered = str(rendered)

    workdir = Path(tempfile.mkdtemp(prefix="pp_grok_cwd_", dir="/tmp"))
    home = Path(tempfile.mkdtemp(prefix="pp_grok_home_", dir="/tmp"))
    grok_home = home / ".grok"
    try:
        grok_home.mkdir(mode=0o700)
        _prepare_isolated_home(grok_home)
        prompt_file = None
        inline_prompt = None
        if len(rendered) > _PROMPT_FILE_THRESHOLD or rendered.startswith("-"):
            prompt_file = workdir / "prompt.txt"
            prompt_file.write_text(rendered, encoding="utf-8")
        else:
            inline_prompt = rendered
        command = build_grok_command(
            grok_bin=grok_bin,
            model=model,
            cwd=workdir,
            prompt=inline_prompt,
            prompt_file=prompt_file,
        )
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(workdir),
            env=_subprocess_env(home, grok_home),
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                communicate(process, _show_event), timeout=timeout
            )
        except asyncio.TimeoutError:
            await _kill_process_group(process)
            raise TimeoutError(f"Grok CLI timed out after {timeout}s")
        except asyncio.CancelledError:
            await _kill_process_group(process)
            raise

        if process.returncode != 0:
            error_text = stderr.decode(errors="replace").strip()
            output_text = stdout.decode(errors="replace").strip()
            detail = error_text[-1000:] or output_text[-1000:] or "unknown error"
            raise RuntimeError(
                f"Grok CLI exited {process.returncode}: {detail[:1000]}"
            )
        return _assistant_text(stdout.decode(errors="replace"))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(home, ignore_errors=True)
