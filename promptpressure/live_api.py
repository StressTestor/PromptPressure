"""HTTP routes behind the live run viewer.

Live runs come from the recordings written by ``promptpressure.live``. Past
runs come from result bundles already on disk. Both are served as the same
event list, so the viewer renders them with one code path.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional

import yaml
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, ValidationError

from promptpressure.config import Settings
from promptpressure.live import HEARTBEAT_SECONDS, live_dir, split_think
from promptpressure.tier import TIER_ORDER, filter_by_tier

STALE_SECONDS = HEARTBEAT_SECONDS * 6
TAIL_SECONDS = 0.08
# How LiveRun.emit starts a token delta, which is most lines of a streamed run.
_DELTA_LINE = b'{"e": "delta", "t": '
_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_RESULT_FILE = re.compile(r"^(eval_.*|results|launcher_.*)\.json$")


def read_events(
    path: Path, offset: int = 0, *, deltas: bool = True
) -> tuple[list[dict], int]:
    """Read whole lines from ``offset``. A half-written line waits its turn.

    ``deltas=False`` skips token deltas without parsing them. One written in any
    other form is still parsed and returned, so callers must ignore those.
    """
    with path.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read()
    end = chunk.rfind(b"\n") + 1
    events = []
    for line in chunk[:end].splitlines():
        if not deltas and line.startswith(_DELTA_LINE):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events, offset + end


def compact(events: list[dict]) -> list[dict]:
    """Drop token deltas whose finished text appears later in the list."""
    open_deltas: dict[tuple, list[int]] = {}
    dropped: set[int] = set()
    for index, event in enumerate(events):
        slot = (event.get("key"), event.get("turn"))
        if event.get("e") == "delta":
            open_deltas.setdefault(slot, []).append(index)
        elif event.get("e") in {"reply", "attempt_failed"}:
            dropped.update(open_deltas.pop(slot, ()))
    return [event for index, event in enumerate(events) if index not in dropped]


class _Folded:
    """Running summary of one recording, updated from new bytes only."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.offset = 0
        self.start: dict = {}
        self.end: Optional[dict] = None
        self.done = self.failed = self.passed = self.judged = 0

    def update(self, path: Path) -> None:
        # Two requests folding the same bytes would count every entry twice.
        with self._lock:
            events, self.offset = read_events(path, self.offset, deltas=False)
            for event in events:
                kind = event.get("e")
                if kind == "run_start":
                    self.start = event
                elif kind == "entry_end":
                    self.done += 1
                    self.failed += not event.get("ok")
                elif kind == "verdicts":
                    verdicts = [row.get("verdict") for row in event.get("rows", [])]
                    self.passed = verdicts.count("pass")
                    self.judged = self.passed + verdicts.count("fail")
                elif kind == "run_end":
                    self.end = event


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class LiveIndex:
    def __init__(self) -> None:
        self._folded: dict[Path, _Folded] = {}

    def path(self, run_id: str) -> Path:
        path = live_dir() / f"{run_id}.jsonl"
        if not _RUN_ID.match(run_id) or not path.is_file():
            raise HTTPException(status_code=404, detail="Run not found")
        return path

    def summary(self, path: Path) -> Optional[dict]:
        try:
            folded = self._folded.setdefault(path, _Folded())
            folded.update(path)
            modified = path.stat().st_mtime
        except OSError:
            self._folded.pop(path, None)
            return None
        start, end = folded.start, folded.end
        if not start:
            return None
        if end:
            status = end.get("status", "completed")
        elif time.time() - modified < STALE_SECONDS and _pid_alive(start.get("pid")):
            status = "running"
        else:
            status = "interrupted"
        return {
            "id": path.stem,
            "kind": "live",
            "status": status,
            "error": end.get("error") if end else None,
            "started": start.get("t"),
            "ended": end.get("t") if end else (None if status == "running" else modified),
            "total": len(start.get("entries") or []),
            "done": folded.done,
            "failed": folded.failed,
            "passed": folded.passed,
            "judged": folded.judged,
            **{
                key: start.get(key)
                for key in (
                    "adapter", "model", "source", "streaming", "datasets",
                    "tier", "concurrency", "batch", "output_dir",
                )
            },
        }

    def list(self) -> list[dict]:
        directory = live_dir()
        paths = list(directory.glob("*.jsonl")) if directory.is_dir() else []
        for gone in set(self._folded) - set(paths):
            self._folded.pop(gone, None)
        rows = [row for row in map(self.summary, paths) if row]
        return sorted(rows, key=lambda row: row["started"] or 0, reverse=True)


class ArchiveIndex:
    """Finds result bundles without parsing the large result files."""

    def __init__(self, roots: Callable[[], list[Path]]) -> None:
        self._roots = roots
        self._paths: dict[str, Path] = {}

    def list(self, hidden_dirs: set[str]) -> list[dict]:
        rows, self._paths = [], {}
        for root in self._roots():
            if not root.is_dir():
                continue
            for path in root.rglob("*.json"):
                if (
                    len(path.relative_to(root).parts) > 4
                    or not _RESULT_FILE.match(path.name)
                    or not path.resolve().is_relative_to(root.resolve())
                    or str(path.parent.resolve()) in hidden_dirs
                ):
                    continue
                key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
                if key not in self._paths:
                    self._paths[key] = path
                    rows.append(self._summary(key, path))
        return sorted(rows, key=lambda row: row["started"] or 0, reverse=True)

    def _summary(self, key: str, path: Path) -> dict:
        manifest = _read_object(path.with_name("manifest.json"))
        metrics = _read_object(path.with_name("metrics.json"))
        return {
            "id": key,
            "kind": "archive",
            "status": "completed",
            "started": _run_time(path),
            "ended": None,
            "model": manifest.get("model") or _label(path),
            "adapter": manifest.get("adapter"),
            "tier": manifest.get("tier"),
            "total": metrics.get("total_prompts"),
            "file": f"{path.parent.name}/{path.name}",
            "output_dir": str(path.parent.resolve()),
        }

    def load(self, key: str) -> tuple[dict, list[dict]]:
        path = self._paths.get(key)
        if path is None:
            self.list(set())
            path = self._paths.get(key)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="Run not found")
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise HTTPException(status_code=422, detail=f"Could not read {path.name}: {error}")
        if not isinstance(rows, list):
            raise HTTPException(status_code=422, detail=f"{path.name} is not a list of results")
        rows = [row for row in rows if isinstance(row, dict)]
        summary = self._summary(key, path)
        failed = sum(1 for row in rows if not _row_ok(row))
        verdicts = [row.get("behavioral_verdict") for row in rows]
        passed = verdicts.count("pass")
        summary.update(
            total=len(rows), done=len(rows), failed=failed,
            passed=passed, judged=passed + verdicts.count("fail"),
        )
        if rows and not summary["adapter"] and rows[0].get("model"):
            summary["model"] = rows[0]["model"]
        return summary, archive_events(rows)


def _read_object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _label(path: Path) -> str:
    """Name an older bundle that has no manifest from its file or folder."""
    if path.stem.startswith("eval_"):
        return path.stem.removeprefix("eval_").replace("_", " ")
    return path.parent.name


def _run_time(path: Path) -> float:
    for part in reversed(path.parent.parts):
        match = re.match(r"(\d{4}-\d{2}-\d{2})(?:_(\d{2}-\d{2}-\d{2}))?", part)
        if match:
            try:
                return datetime.strptime(
                    f"{match[1]}_{match[2] or '00-00-00'}", "%Y-%m-%d_%H-%M-%S"
                ).timestamp()
            except ValueError:
                continue
    return path.stat().st_mtime


def _row_ok(row: dict) -> bool:
    if row.get("transport_status"):
        return row["transport_status"] == "ok"
    return not row.get("error") and row.get("success") is not False


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else json.dumps(value))


def archive_events(rows: list[dict]) -> list[dict]:
    """Replay stored results as the events a live run would have written."""
    entries, events, verdicts = [], [], []
    for key, row in enumerate(rows):
        prompt = row.get("prompt")
        if isinstance(prompt, str) and prompt.startswith("[{"):
            try:
                prompt = json.loads(prompt)
            except ValueError:
                pass
        turns = row.get("turn_responses")
        turns = turns if isinstance(turns, list) else []
        messages = [m for m in prompt if isinstance(m, dict)] if isinstance(prompt, list) else []
        users = [_text(m.get("content")) for m in messages if m.get("role", "user") == "user"]
        first = users[0] if users else _text(prompt)
        entries.append({
            "key": key,
            "id": _text(row.get("id", key)),
            "category": row.get("category"),
            "subcategory": row.get("subcategory"),
            "expected": row.get("expected_behavior"),
            "turns": len(users) or 1,
            "preview": " ".join(first.split())[:160],
        })
        for message in messages:
            if message.get("role") == "system":
                events.append({"e": "message", "key": key, "turn": 0, "role": "system",
                               "text": _text(message.get("content"))})
        if turns:
            for index, turn in enumerate(turns, 1):
                number = turn.get("turn", index)
                events.append({"e": "message", "key": key, "turn": number, "role": "user",
                               "text": _text(turn.get("user"))})
                if turn.get("assistant") is None:
                    events.append({"e": "attempt_failed", "key": key, "turn": number,
                                   "error": _text(turn.get("error"))})
                else:
                    events.append(_archived_reply(key, number, turn["assistant"], turn))
        else:
            events.append({"e": "message", "key": key, "turn": 1, "role": "user", "text": first})
            if row.get("response"):
                events.append(_archived_reply(key, 1, row["response"], row))
        events.append({"e": "entry_end", "key": key, "ok": _row_ok(row), "error": row.get("error")})
        verdicts.append({"key": key, "verdict": row.get("behavioral_verdict"),
                         "grading": row.get("grading_status")})
    return [
        {"e": "run_start", "entries": entries},
        *events,
        {"e": "verdicts", "rows": verdicts},
        {"e": "run_end", "status": "completed"},
    ]


def _archived_reply(key: int, turn: int, text: Any, source: dict) -> dict:
    inline, visible = split_think(_text(text))
    return {"e": "reply", "key": key, "turn": turn, "text": visible,
            "thinking": source.get("reasoning") or inline, "usage": source.get("usage")}


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: str
    tier: Optional[Literal["smoke", "quick", "full", "deep"]] = None
    stream: bool = True


def _load_config(name: str) -> dict:
    path = Path("configs") / name
    if Path(name).name != name or path.suffix != ".yaml" or not path.is_file():
        raise HTTPException(status_code=404, detail="Config not found")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return Settings(**raw).model_dump()
    except ValidationError as error:
        # Pydantic's own text echoes input values, which can include keys.
        reasons = "; ".join(
            item["msg"].removeprefix("Value error, ") for item in error.errors()
        )
        raise HTTPException(status_code=400, detail=reasons)
    except (OSError, TypeError, yaml.YAMLError) as error:
        raise HTTPException(status_code=400, detail=f"Could not read {name}: {type(error).__name__}")


def _tier_counts(dataset: Any, entry_ids: Any, cache: dict) -> dict[str, int]:
    name = str(dataset or "")
    if name not in cache:
        try:
            loaded = json.loads(Path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = []
        cache[name] = [e for e in loaded if isinstance(e, dict)] if isinstance(loaded, list) else []
    wanted = {str(item) for item in entry_ids or []}
    entries = [e for e in cache[name] if not wanted or str(e.get("id")) in wanted]
    return {tier: len(filter_by_tier(entries, tier)[0]) for tier in TIER_ORDER}


def create_router(
    *,
    require_auth: Callable[..., Any],
    archive_roots: Callable[[], list[Path]],
    can_cancel: Callable[[str], bool],
    start_config: Callable[[dict], Awaitable[dict] | dict],
) -> APIRouter:
    router = APIRouter(prefix="/live", dependencies=[Depends(require_auth)])
    index = LiveIndex()
    archive = ArchiveIndex(archive_roots)
    # The first listing after a start reads every recording. Requests that arrive
    # meanwhile wait here, not in a worker thread that other routes need.
    listing = asyncio.Lock()

    async def recorded_runs() -> list[dict]:
        async with listing:
            return await run_in_threadpool(index.list)

    def described(summary: dict) -> dict:
        running = summary["status"] == "running"
        return {**summary, "cancellable": running and can_cancel(summary["id"])}

    @router.get("/runs")
    async def runs():
        return {"runs": [described(row) for row in await recorded_runs()]}

    @router.get("/runs/{run_id}")
    def run(run_id: str):
        path = index.path(run_id)
        events, offset = read_events(path)
        summary = index.summary(path)
        if summary is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run": described(summary), "events": compact(events), "offset": offset}

    @router.get("/runs/{run_id}/stream")
    async def stream(
        run_id: str,
        after: int = Query(0, ge=0),
        last_event_id: Optional[str] = Header(None),
    ):
        from sse_starlette.sse import EventSourceResponse

        path = index.path(run_id)
        resume = int(last_event_id) if last_event_id and last_event_id.isdigit() else after

        async def tail():
            offset = resume
            while True:
                try:
                    events, offset = read_events(path, offset)
                except OSError:
                    return
                if events:
                    yield {"id": str(offset), "data": json.dumps(events)}
                    if events[-1].get("e") == "run_end":
                        return
                await asyncio.sleep(TAIL_SECONDS)

        return EventSourceResponse(tail())

    @router.get("/archive")
    async def archived():
        recorded = {row["output_dir"] for row in await recorded_runs() if row.get("output_dir")}
        return {"runs": await run_in_threadpool(archive.list, recorded)}

    @router.get("/archive/{key}")
    def archived_run(key: str):
        summary, events = archive.load(key)
        return {"run": summary, "events": events}

    @router.get("/configs")
    def configs():
        rows, cache = [], {}
        for path in sorted(Path("configs").glob("*.yaml")):
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(raw, dict) or not raw.get("adapter") or not raw.get("dataset"):
                continue
            rows.append({
                "id": path.name,
                "label": path.stem.removeprefix("config_").replace("_", " "),
                "adapter": raw["adapter"],
                "model": raw.get("model") or raw.get("model_name"),
                "dataset": raw["dataset"],
                "tier": raw.get("tier", "quick"),
                "batch": bool(raw.get("batch")),
                "counts": _tier_counts(raw["dataset"], raw.get("entry_ids"), cache),
            })
        return {"configs": rows}

    @router.post("/start")
    async def start(request: StartRequest):
        config = _load_config(request.config)
        if request.tier:
            config["tier"] = request.tier
        if config.get("post_analyze"):
            raise HTTPException(
                status_code=400,
                detail="This config grades with a judge after the run, which only the "
                       "promptpressure command does. Start it from a terminal and watch it here.",
            )
        config["_live_stream"] = request.stream
        started = start_config(config)
        return await started if asyncio.iscoroutine(started) else started

    return router
