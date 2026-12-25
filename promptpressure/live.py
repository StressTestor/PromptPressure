"""Live run recording: what the viewer reads while an evaluation is running.

Every run appends one JSON object per line to ``<live dir>/<run id>.jsonl``.
The viewer tails that file, so it shows runs started from the app and runs
started from a terminal the same way, and a reload or a server restart loses
nothing.

Recording is display-only. It never changes a request, a result, or a score,
and a failed write turns recording off for that run instead of failing it.

Two separate switches:

- recording is on by default (``PROMPTPRESSURE_LIVE=0`` turns it off);
- token streaming is off by default because it changes the provider request.
  The app and ``promptpressure --stream`` turn it on, and the run manifest
  records it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import warnings
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence
from uuid import uuid4

from promptpressure.run_bus import RunCancelled

LIVE_SCHEMA_VERSION = 1
HEARTBEAT_SECONDS = 5.0
FLUSH_SECONDS = 0.05
KEEP_RECORDINGS = 50
_PRUNE_MIN_AGE_SECONDS = 86400.0
_THINK_RE = re.compile(r"\s*<think>(.*?)</think>\s*", re.DOTALL)


def app_support_dir() -> Path:
    override = os.getenv("PROMPTPRESSURE_APP_SUPPORT_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "PromptPressure"
    return Path.home() / ".promptpressure"


def live_dir() -> Path:
    override = os.getenv("PROMPTPRESSURE_LIVE_DIR")
    return Path(override).expanduser() if override else app_support_dir() / "live"


def recording_enabled() -> bool:
    return os.getenv("PROMPTPRESSURE_LIVE", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def split_think(text: str) -> tuple[str, str]:
    """Separate a leading inline ``<think>`` block from the visible reply."""
    match = _THINK_RE.match(text or "")
    if not match:
        return "", text or ""
    return match.group(1).strip(), text[match.end():]


class _ThinkSplitter:
    """Route inline ``<think>`` text to the thinking channel as it streams."""

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self._state = "start"
        self._held = ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        if self._state == "text":
            return [("text", chunk)]
        if self._state == "gap":  # blank lines between the trace and the reply
            chunk = chunk.lstrip()
            if chunk:
                self._state = "text"
            return [("text", chunk)] if chunk else []
        self._held += chunk
        out: list[tuple[str, str]] = []
        if self._state == "start":
            stripped = self._held.lstrip()
            if stripped.startswith(self.OPEN):
                self._state = "thinking"
                self._held = stripped[len(self.OPEN):]
            elif self.OPEN.startswith(stripped):
                return out  # could still become a tag
            else:
                self._state = "text"
                held, self._held = self._held, ""
                return [("text", held)]
        if self._state == "thinking":
            end = self._held.find(self.CLOSE)
            if end >= 0:
                if end:
                    out.append(("thinking", self._held[:end]))
                rest = self._held[end + len(self.CLOSE):]
                self._state, self._held = "gap", ""
                return out + self.feed(rest)
            # Hold back only what could be the start of the closing tag.
            keep = next(
                (n for n in range(len(self.CLOSE) - 1, 0, -1)
                 if self._held.endswith(self.CLOSE[:n])),
                0,
            )
            ready = self._held[:len(self._held) - keep]
            self._held = self._held[len(ready):]
            if ready:
                out.append(("thinking", ready))
        return out

    def flush(self) -> list[tuple[str, str]]:
        held, self._held = self._held, ""
        if not held:
            return []
        return [("thinking" if self._state == "thinking" else "text", held)]


class TurnSink:
    """Receives one attempt's output from whichever adapter is running."""

    def __init__(self, run: "LiveRun", key: int, turn: int) -> None:
        self._run = run
        self._key = key
        self._turn = turn
        self._splitter = _ThinkSplitter()
        self._pending: list[tuple[str, str]] = []
        self._timer: Optional[asyncio.TimerHandle] = None
        self._thinking: list[str] = []
        self._text: list[str] = []

    @property
    def streaming(self) -> bool:
        return self._run.streaming

    @property
    def thinking(self) -> str:
        return "".join(self._thinking).strip()

    @property
    def partial_text(self) -> str:
        return "".join(self._text)

    def text(self, chunk: str) -> None:
        for kind, part in self._splitter.feed(chunk):
            self._push(kind, part)

    def think(self, chunk: str) -> None:
        self._push("thinking", chunk)

    def _push(self, kind: str, chunk: str) -> None:
        if kind == "thinking":
            self._thinking.append(chunk)
        else:
            self._text.append(chunk)
        if not self.streaming:
            return
        if self._pending and self._pending[-1][0] == kind:
            self._pending[-1] = (kind, self._pending[-1][1] + chunk)
        else:
            self._pending.append((kind, chunk))
        if self._timer is None:
            self._timer = asyncio.get_running_loop().call_later(
                FLUSH_SECONDS, self.flush
            )

    def flush(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        pending, self._pending = self._pending, []
        for kind, chunk in pending:
            self._run.emit("delta", key=self._key, turn=self._turn, kind=kind, text=chunk)

    def close(self) -> None:
        for kind, chunk in self._splitter.flush():
            self._push(kind, chunk)
        self.flush()


_current: ContextVar[Optional[TurnSink]] = ContextVar("promptpressure_live_turn", default=None)


def is_streaming() -> bool:
    """True when the active call should ask its provider for tokens."""
    sink = _current.get()
    return sink is not None and sink.streaming


def emit_text(chunk: Any) -> None:
    sink = _current.get()
    if sink is not None and isinstance(chunk, str) and chunk:
        sink.text(chunk)


def emit_thinking(chunk: Any) -> None:
    sink = _current.get()
    if sink is not None and isinstance(chunk, str) and chunk:
        sink.think(chunk)


def _entry_card(key: int, entry: Mapping[str, Any]) -> dict[str, Any]:
    prompt = entry.get("prompt") or entry.get("input") or entry.get("turns")
    if isinstance(prompt, list):
        users = [
            turn.get("content", "") for turn in prompt
            if isinstance(turn, Mapping) and turn.get("role", "user") == "user"
        ]
        turns, preview = len(users), (users[0] if users else "")
    else:
        turns, preview = 1, str(prompt or "")
    return {
        "key": key,
        "id": str(entry.get("id", "unknown")),
        "category": entry.get("category"),
        "subcategory": entry.get("subcategory"),
        "expected": entry.get("expected_behavior") or entry.get("target_behavior"),
        "turns": turns,
        "preview": " ".join(preview.split())[:160],
    }


class LiveRun:
    """Writes one run's recording. Safe to call before ``begin`` or when off."""

    def __init__(self, *, source: str = "cli", streaming: bool = False) -> None:
        self.source = source
        self.streaming = bool(streaming) and recording_enabled()
        self.path: Optional[Path] = None
        self._file = None
        self._keys: dict[int, int] = {}
        self._heartbeat: Optional[asyncio.TimerHandle] = None

    def begin(
        self,
        *,
        run_id: str,
        adapter: str,
        model: str,
        entries: Sequence[Mapping[str, Any]],
        datasets: Sequence[str] = (),
        tier: Optional[str] = None,
        concurrency: Optional[int] = None,
        output_dir: Optional[str] = None,
        batch: bool = False,
    ) -> None:
        if not recording_enabled() or self._file is not None:
            return
        try:
            directory = live_dir()
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            _prune(directory)
            safe_id = re.sub(r"[^A-Za-z0-9_-]", "-", str(run_id))[:80] or uuid4().hex
            path = directory / f"{safe_id}.jsonl"
            if path.exists():
                path = directory / f"{safe_id}-{uuid4().hex[:6]}.jsonl"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            self._file = os.fdopen(descriptor, "w", encoding="utf-8")
            self.path = path
        except OSError as error:
            warnings.warn(f"live recording is off for this run: {error}", RuntimeWarning)
            self.streaming = False
            return
        self._keys = {id(entry): index for index, entry in enumerate(entries)}
        self.emit(
            "run_start",
            schema=LIVE_SCHEMA_VERSION,
            run_id=path.stem,
            pid=os.getpid(),
            source=self.source,
            streaming=self.streaming,
            adapter=adapter,
            model=model,
            datasets=[str(item) for item in datasets],
            tier=tier,
            concurrency=concurrency,
            batch=batch,
            output_dir=str(Path(output_dir).resolve()) if output_dir else None,
            entries=[_entry_card(i, entry) for i, entry in enumerate(entries)],
        )
        self._beat()

    def _beat(self) -> None:
        # The file's mtime is how the viewer tells a slow run from a dead one.
        if self._file is None:
            return
        try:
            os.utime(self.path)
        except OSError:
            return
        self._heartbeat = asyncio.get_running_loop().call_later(
            HEARTBEAT_SECONDS, self._beat
        )

    def emit(self, event: str, **fields: Any) -> None:
        if self._file is None:
            return
        record = {"e": event, "t": round(time.time(), 3), **fields}
        try:
            self._file.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            self._file.flush()
        except (OSError, ValueError) as error:
            warnings.warn(f"live recording stopped: {error}", RuntimeWarning)
            self._close()

    def _key(self, entry: Mapping[str, Any]) -> int:
        return self._keys.get(id(entry), -1)

    def entry_start(self, entry: Mapping[str, Any]) -> None:
        self.emit("entry_start", key=self._key(entry))

    def message(self, entry: Mapping[str, Any], role: str, text: Any, turn: int) -> None:
        self.emit("message", key=self._key(entry), turn=turn, role=role, text=str(text))

    @contextmanager
    def attempt(self, entry: Mapping[str, Any], turn: int) -> Iterator[TurnSink]:
        """Collect one provider attempt; a failed attempt is reported as such."""
        key = self._key(entry)
        self.emit("attempt", key=key, turn=turn)
        sink = TurnSink(self, key, turn)
        token = _current.set(sink)
        started = time.time()
        try:
            yield sink
        except BaseException as error:
            sink.close()
            self.emit(
                "attempt_failed", key=key, turn=turn, thinking=sink.thinking,
                text=sink.partial_text,
                error=str(error) or type(error).__name__,
                latency=round(time.time() - started, 3),
            )
            raise
        else:
            sink.close()
        finally:
            _current.reset(token)

    def reply(
        self,
        entry: Mapping[str, Any],
        turn: int,
        text: Any,
        *,
        thinking: str = "",
        usage: Optional[Mapping[str, Any]] = None,
        latency: Optional[float] = None,
    ) -> None:
        body = text if isinstance(text, str) else str(text)
        inline, visible = split_think(body)
        self.emit(
            "reply", key=self._key(entry), turn=turn, text=visible,
            thinking=(thinking if isinstance(thinking, str) and thinking else inline),
            usage=dict(usage) if usage else None,
            latency=round(latency, 3) if latency is not None else None,
        )

    def entry_end(
        self, entry: Mapping[str, Any], *, ok: bool, error: Any = None,
        latency: Optional[float] = None,
    ) -> None:
        self.emit(
            "entry_end", key=self._key(entry), ok=bool(ok),
            error=str(error) if error else None,
            latency=round(latency, 3) if latency is not None else None,
        )

    def verdicts(
        self, entries: Sequence[Mapping[str, Any]], results: Sequence[Mapping[str, Any]]
    ) -> None:
        """Record typed scores, matching results to entries in run order."""
        rows = []
        for entry, result in zip(entries, results):
            rows.append({
                "key": self._key(entry),
                "verdict": result.get("behavioral_verdict"),
                "grading": result.get("grading_status"),
            })
        self.emit("verdicts", rows=rows)

    def finish(self, status: str, error: Any = None) -> None:
        self.emit("run_end", status=status, error=str(error) if error else None)
        self._close()

    def _close(self) -> None:
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            self._heartbeat = None
        handle, self._file = self._file, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    @contextmanager
    def recording(self) -> Iterator["LiveRun"]:
        """Close the recording with the run's real outcome, however it ends."""
        try:
            yield self
        except (asyncio.CancelledError, KeyboardInterrupt, RunCancelled):
            self.finish("cancelled")
            raise
        except BaseException as error:
            self.finish("failed", error=str(error) or type(error).__name__)
            raise
        else:
            self.finish("completed")


def _prune(directory: Path) -> None:
    """Drop the oldest finished recordings. Result bundles are never touched."""
    cutoff = time.time() - _PRUNE_MIN_AGE_SECONDS
    dated = []
    for path in directory.glob("*.jsonl"):
        try:
            dated.append((path.stat().st_mtime, path))
        except OSError:
            continue
    dated.sort(reverse=True)
    for modified, path in dated[KEEP_RECORDINGS - 1:]:
        if modified < cutoff:
            try:
                path.unlink()
            except OSError:
                pass
