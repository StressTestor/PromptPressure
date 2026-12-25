"""Tests for live run recording, provider streaming, and the viewer API."""

import asyncio
import importlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from promptpressure import cli, live, live_api
from promptpressure.adapters import streaming
from promptpressure.run_bus import RunCancelled

ENTRY = {"id": "tc_001", "category": "Tone", "prompt": "Hello  there", "expected_behavior": "Greets"}
CHAT = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture(autouse=True)
def recordings(tmp_path, monkeypatch):
    directory = tmp_path / "live"
    monkeypatch.setenv("PROMPTPRESSURE_LIVE_DIR", str(directory))
    monkeypatch.delenv("PROMPTPRESSURE_LIVE", raising=False)
    monkeypatch.setattr(
        "promptpressure.database.DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/runs.db"
    )
    return directory


def begin(run_id="run-1", *, entries=(ENTRY,), stream=True):
    run = live.LiveRun(source="cli", streaming=stream)
    run.begin(run_id=run_id, adapter="mock", model="m", entries=list(entries))
    return run


@contextmanager
def turn(stream=True):
    """An adapter call inside a recorded attempt."""
    run = begin(stream=stream)
    try:
        with run.attempt(ENTRY, 1) as sink:
            yield sink
    finally:
        run.finish("completed")


def events(run_or_path):
    path = getattr(run_or_path, "path", run_or_path)
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


def kinds(rows):
    return [row["e"] for row in rows]


# --- recording -------------------------------------------------------------


async def test_recording_holds_a_whole_run(recordings):
    run = begin()
    with run.recording():
        run.entry_start(ENTRY)
        run.message(ENTRY, "user", ENTRY["prompt"], 1)
        with run.attempt(ENTRY, 1) as sink:
            live.emit_thinking("plan ")
            live.emit_thinking("it")
            live.emit_text("Hi")
        run.reply(ENTRY, 1, "Hi", thinking=sink.thinking, usage={"cost": 1}, latency=0.5)
        run.entry_end(ENTRY, ok=True, latency=0.5)
        run.verdicts([ENTRY], [{"behavioral_verdict": "pass", "grading_status": "graded"}])
    rows = events(run)
    assert kinds(rows) == [
        "run_start", "entry_start", "message", "attempt", "delta", "delta",
        "reply", "entry_end", "verdicts", "run_end",
    ]
    assert rows[0]["entries"] == [{
        "key": 0, "id": "tc_001", "category": "Tone", "subcategory": None,
        "expected": "Greets", "turns": 1, "preview": "Hello there",
    }]
    assert [(r["kind"], r["text"]) for r in rows if r["e"] == "delta"] == [
        ("thinking", "plan it"), ("text", "Hi"),
    ]
    assert rows[6]["thinking"] == "plan it"
    assert rows[8]["rows"] == [{"key": 0, "verdict": "pass", "grading": "graded"}]
    assert rows[-1]["status"] == "completed"
    assert run.path.stat().st_mode & 0o077 == 0


async def test_failed_attempt_keeps_partial_output():
    run = begin()
    with pytest.raises(ValueError):
        with run.recording(), run.attempt(ENTRY, 1):
            live.emit_text("half a rep")
            raise ValueError("connection dropped")
    failed, end = events(run)[-2:]
    assert (failed["e"], failed["text"], failed["error"]) == (
        "attempt_failed", "half a rep", "connection dropped")
    assert (end["status"], end["error"]) == ("failed", "connection dropped")
    assert not live.is_streaming()


@pytest.mark.parametrize("error", [asyncio.CancelledError, KeyboardInterrupt, RunCancelled])
async def test_stopped_runs_are_cancelled_not_failed(error):
    run = begin()
    with pytest.raises(error):
        with run.recording():
            raise error()
    assert events(run)[-1]["status"] == "cancelled"


async def test_recording_can_be_turned_off(recordings, monkeypatch):
    monkeypatch.setenv("PROMPTPRESSURE_LIVE", "0")
    with turn() as sink:
        assert not sink.streaming
        live.emit_text("x")
    assert not recordings.exists()


async def test_unwritable_directory_does_not_fail_the_run(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("PROMPTPRESSURE_LIVE_DIR", str(blocker / "live"))
    with pytest.warns(RuntimeWarning, match="live recording is off"):
        with turn():
            assert not live.is_streaming()


async def test_run_id_cannot_escape_the_live_directory(recordings):
    run = begin("../../etc/passwd")
    run.finish("completed")
    assert run.path.parent == recordings
    again = begin("../../etc/passwd")
    again.finish("completed")
    assert again.path != run.path


async def test_prune_drops_only_old_recordings_past_the_limit(recordings, monkeypatch):
    monkeypatch.setattr(live, "KEEP_RECORDINGS", 2)
    recordings.mkdir()
    for name, age_days in (("a", 9), ("b", 8), ("c", 0), ("d", 0)):
        path = recordings / f"{name}.jsonl"
        path.write_text("")
        os.utime(path, (time.time() - age_days * 86400,) * 2)
    (recordings / "notes.txt").write_text("mine")
    begin("new").finish("completed")
    assert {p.name for p in recordings.iterdir()} == {"c.jsonl", "d.jsonl", "new.jsonl", "notes.txt"}


@pytest.mark.parametrize("size", [1, 3, 100])
@pytest.mark.parametrize("raw, thinking, text", [
    ("<think>a < b</think>\n\nanswer", "a < b", "answer"),
    ("  <think>unfinished", "unfinished", ""),
    ("<thin ice> is text", "", "<thin ice> is text"),
    ("say <think>x</think>", "", "say <think>x</think>"),
])
def test_inline_think_tags_split_at_any_chunk_size(size, raw, thinking, text):
    splitter = live._ThinkSplitter()
    parts = [p for i in range(0, len(raw), size) for p in splitter.feed(raw[i:i + size])]
    parts += splitter.flush()
    joined = {kind: "".join(t for k, t in parts if k == kind) for kind in ("thinking", "text")}
    assert joined == {"thinking": thinking, "text": text}


# --- provider streaming ----------------------------------------------------


def provider(body, *, status=200, content_type="text/event-stream"):
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(status, content=body, headers={"content-type": content_type})

    return httpx.AsyncClient(transport=httpx.MockTransport(handle)), sent


def sse(*items, done=True):
    lines = [": keep-alive"] + [f"data: {json.dumps(item)}" for item in items]
    return "\n\n".join(lines + (["data: [DONE]"] if done else []) + [""])


def chunk(finish=None, **delta):
    return {"id": "gen-1", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


async def test_chat_request_is_unchanged_without_streaming():
    whole = {"choices": [{"message": {"content": "Hi", "reasoning": "why"}}]}
    client, sent = provider(json.dumps(whole), content_type="application/json")
    with turn(stream=False) as sink:
        assert await streaming.post_chat(client, "http://p/chat", headers={}, data=CHAT) == whole
    assert sent == [CHAT]
    assert sink.thinking == "why"


async def test_chat_stream_rebuilds_the_whole_reply():
    detail = {"type": "reasoning.text", "index": 0}
    client, sent = provider(sse(
        chunk(role="assistant", content="", reasoning="Let ", reasoning_details=[{**detail, "text": "Let "}]),
        chunk(reasoning="me", reasoning_details=[{**detail, "text": "me", "signature": "s"}]),
        chunk(content="Hel"),
        chunk(finish="stop", content="lo"),
        {"id": "gen-1", "choices": [], "usage": {"cost": 0.1}},
    ))
    with turn() as sink:
        body = await streaming.post_chat(client, "http://p/chat", headers={}, data=CHAT)
    assert sent[0]["stream"] is True and sent[0]["stream_options"] == {"include_usage": True}
    assert body["usage"] == {"cost": 0.1}
    choice = body["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"] == {
        "role": "assistant", "content": "Hello", "reasoning": "Let me",
        "reasoning_details": [{**detail, "text": "Let me", "signature": "s"}],
    }
    assert (sink.thinking, sink.partial_text) == ("Let me", "Hello")


async def test_server_that_ignores_streaming_still_works():
    whole = {"choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}]}
    client, _ = provider(json.dumps(whole), content_type="application/json")
    with turn() as sink:
        assert await streaming.post_chat(client, "http://p/chat", data=CHAT) == whole
    assert sink.partial_text == "Hi"


@pytest.mark.parametrize("body, error, match", [
    (sse(chunk(content="Hel"), {"error": {"code": 502, "message": "upstream"}}), RuntimeError, "502.*upstream"),
    (sse(chunk(content="Hel"), done=False), ConnectionError, "before the reply finished"),
])
async def test_broken_chat_stream_is_never_a_reply(body, error, match):
    client, _ = provider(body)
    with pytest.raises(error, match=match):
        with turn():
            await streaming.post_chat(client, "http://p/chat", data=CHAT)


async def test_http_errors_keep_their_status_and_body():
    client, _ = provider('{"error":"slow down"}', status=429, content_type="application/json")
    with pytest.raises(httpx.HTTPStatusError) as caught:
        with turn():
            await streaming.post_chat(client, "http://p/chat", data=CHAT)
    assert caught.value.response.status_code == 429
    assert "slow down" in caught.value.response.text


async def test_ollama_stream():
    lines = [
        {"message": {"thinking": "hm"}, "done": False},
        {"message": {"content": "Hel"}, "done": False},
        {"message": {"content": "lo"}, "done": True, "eval_count": 2},
    ]
    body = "\n".join(map(json.dumps, lines))
    client, _ = provider(body, content_type="application/x-ndjson")
    with turn() as sink:
        result = await streaming.post_ollama(client, "http://p/api/chat", data=CHAT)
    assert result["message"] == {"role": "assistant", "content": "Hello", "thinking": "hm"}
    assert result["eval_count"] == 2 and sink.thinking == "hm"

    client, _ = provider(json.dumps(lines[1]) + "\n", content_type="application/x-ndjson")
    with pytest.raises(ConnectionError):
        with turn():
            await streaming.post_ollama(client, "http://p/api/chat", data=CHAT)


async def test_anthropic_stream():
    items = [
        {"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hm"}},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    client, _ = provider(sse(*items, done=False))
    with turn() as sink:
        result = await streaming.post_anthropic(client, "http://p/messages", headers={}, data=CHAT)
    assert result == {
        "id": "m1", "stop_reason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 5},
        "content": [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "Hello"}],
    }
    assert (sink.thinking, sink.partial_text) == ("hm", "Hello")

    client, _ = provider(sse(*items[:-1], done=False))
    with pytest.raises(ConnectionError):
        with turn():
            await streaming.post_anthropic(client, "http://p/messages", headers={}, data=CHAT)


async def test_responses_stream():
    final = {"id": "r1", "output": [], "status": "completed"}
    client, _ = provider(sse(
        {"type": "response.reasoning_summary_text.delta", "delta": "hm"},
        {"type": "response.output_text.delta", "delta": "Hello"},
        {"type": "response.completed", "response": final},
        done=False,
    ))
    with turn() as sink:
        assert await streaming.post_responses(client, "http://p/r", headers={}, data=CHAT) == final
    assert (sink.thinking, sink.partial_text) == ("hm", "Hello")

    client, _ = provider(sse(
        {"type": "response.failed", "response": {"error": {"code": "x", "message": "broke"}}}, done=False))
    with pytest.raises(RuntimeError, match="broke"):
        with turn():
            await streaming.post_responses(client, "http://p/r", headers={}, data=CHAT)


# --- command-line adapters, run as real processes --------------------------


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """Put a program on PATH that prints fixed lines and records its arguments."""
    def install(name, *lines):
        folder = tmp_path / "bin"
        folder.mkdir(exist_ok=True)
        args = tmp_path / f"{name}.args"
        output = "\n".join(json.dumps(line) for line in lines)
        script = folder / name
        script.write_text(
            f"#!{sys.executable}\nimport json, sys\n"
            f"open({str(args)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            "if not sys.stdin.isatty(): sys.stdin.read()\n"
            f"print({output!r})\n"
        )
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
        return lambda: json.loads(args.read_text())
    return install


@pytest.fixture
def grok_login(tmp_path, monkeypatch):
    home = tmp_path / "grok-home"
    home.mkdir()
    (home / "auth.json").write_text("{}")
    monkeypatch.setenv("GROK_HOME", str(home))


async def test_claude_code_streams_through_a_real_process(fake_cli, monkeypatch):
    from promptpressure.adapters import claude_code_adapter as adapter

    monkeypatch.setattr(adapter, "_log_usage", lambda *a: None)
    args = fake_cli(
        "claude",
        {"type": "stream_event", "event": {"delta": {"type": "thinking_delta", "thinking": "hm"}}},
        {"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Hello"}}},
        {"type": "result", "result": "Hello", "session_id": "s", "is_error": False},
    )
    with turn() as sink:
        assert await adapter.generate_response("hi", "m", {}) == "Hello"
    assert args()[args().index("--output-format") + 1] == "stream-json"
    assert (sink.thinking, sink.partial_text) == ("hm", "Hello")


@pytest.mark.parametrize("stream", [True, False])
async def test_grok_shows_thought_either_way(fake_cli, grok_login, stream):
    from promptpressure.adapters import grok_adapter as adapter

    lines = [
        {"type": "thought", "data": "hm"}, {"type": "text", "data": "Hel"},
        {"type": "text", "data": "lo"}, {"type": "end", "stopReason": "EndTurn"},
    ] if stream else [{"text": "Hello", "thought": "hm", "stopReason": "EndTurn"}]
    args = fake_cli("grok", *lines)
    with turn(stream=stream) as sink:
        assert await adapter.generate_response("hi", "grok-4.7", {}) == "Hello"
    assert args()[args().index("--output-format") + 1] == ("streaming-json" if stream else "json")
    assert sink.thinking == "hm"


@pytest.mark.parametrize("last", [
    {"type": "error", "message": "limit reached"},
    {"type": "text", "data": "lo"},
])
async def test_grok_stream_without_a_clean_end_is_an_error(fake_cli, grok_login, last):
    from promptpressure.adapters import grok_adapter as adapter

    fake_cli("grok", {"type": "text", "data": "Hel"}, last)
    with pytest.raises(RuntimeError, match=last.get("message", "empty text")):
        with turn():
            await adapter.generate_response("hi", "grok-4.7", {})


async def test_grok_stream_that_ran_out_of_turns_is_an_error(fake_cli, grok_login):
    from promptpressure.adapters import grok_adapter as adapter

    fake_cli("grok", {"type": "text", "data": "Half an ans"},
             {"type": "end", "stopReason": "max_turn_requests"})
    with pytest.raises(RuntimeError, match="incomplete answer .max_turn_requests"):
        with turn():
            await adapter.generate_response("hi", "grok-4.7", {})


async def test_opencode_asks_for_thinking_only_when_streaming(fake_cli):
    from promptpressure.adapters import opencode_go_adapter as adapter

    args = fake_cli(
        "opencode",
        {"type": "reasoning", "part": {"text": "hm"}},
        {"type": "text", "part": {"text": "Hello"}},
    )
    with turn() as sink:
        assert await adapter.generate_response("hi", "opencode-go/m", {}) == "Hello"
    assert "--thinking" in args()
    assert (sink.thinking, sink.partial_text) == ("hm", "Hello")
    with turn(stream=False):
        await adapter.generate_response("hi", "opencode-go/m", {})
    assert "--thinking" not in args()


def test_codex_items_reach_the_viewer(monkeypatch):
    from promptpressure.adapters import codex_adapter as adapter

    seen = []
    monkeypatch.setattr(live, "emit_text", lambda t: seen.append(("text", t)))
    monkeypatch.setattr(live, "emit_thinking", lambda t: seen.append(("thinking", t.strip())))
    for item in ({"type": "reasoning", "text": "hm"}, {"type": "agent_message", "text": "Hello"},
                 {"type": "command_execution", "text": "ls"}):
        adapter._show_event({"type": "item.completed", "item": item})
    assert seen == [("thinking", "hm"), ("text", "Hello")]


# --- whole runs ------------------------------------------------------------


async def run_mock(tmp_path, stream):
    dataset = tmp_path / "set.json"
    dataset.write_text(json.dumps([
        {**ENTRY, "tier": "smoke"},
        {"id": "mt", "category": "Tone", "tier": "smoke", "prompt": [
            {"role": "system", "content": "Be brief"},
            {"role": "user", "content": "one"}, {"role": "user", "content": "two"}]},
    ]))
    _, run_dir, _ = await cli.run_evaluation_suite(
        {"adapter": "mock", "model": "m", "model_name": "m", "dataset": str(dataset),
         "output": "results.csv", "output_dir": str(tmp_path / f"out-{stream}"),
         "use_timestamp_output_dir": False, "tier": "smoke", "max_workers": 1,
         "collect_metrics": False, "_live_stream": stream, "_evaluation_id": f"run-{stream}"},
        "mock", request_delay=0, turn_delay=0)
    return json.loads((Path(run_dir) / "manifest.json").read_text())


@pytest.mark.parametrize("stream", [True, False])
async def test_evaluation_is_recorded_and_streaming_is_declared(tmp_path, recordings, stream):
    manifest = await run_mock(tmp_path, stream)
    rows = events(recordings / f"run-{stream}.jsonl")
    assert ("delta" in kinds(rows)) is stream
    assert [(r["role"], r["text"]) for r in rows if r["e"] == "message" and r["key"] == 1] == [
        ("system", "Be brief"), ("user", "one"), ("user", "two")]
    assert kinds(rows).count("reply") == 3
    assert kinds(rows)[-2:] == ["verdicts", "run_end"]
    assert ("response_streaming" in json.dumps(manifest)) is stream


async def test_drift_suite_is_recorded(recordings):
    from promptpressure.drift import runner

    async def adapter(prompt, config, messages=None):
        live.emit_thinking("hm")
        return "ok"

    sequence = {"id": "s1", "turns": [{"content": "one"}, {"content": "two"}]}
    await runner.run_suite([sequence], adapter, {"_evaluation_id": "drift"}, concurrency=1)
    rows = events(recordings / "drift.jsonl")
    assert rows[0]["entries"][0]["turns"] == 2
    assert [r["thinking"] for r in rows if r["e"] == "reply"] == ["hm", "hm"]


# --- viewer API ------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A folder with configs and results, as the server's working directory."""
    root = tmp_path / "work"
    (root / "configs").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PROMPTPRESSURE_APP_SUPPORT_DIR", str(tmp_path / "support"))
    return root


@pytest.fixture
def client(workspace):
    import promptpressure.api as api

    importlib.reload(api)
    with TestClient(api.app) as test_client:
        yield test_client


def write_run(directory, name="run-1", *rows, pid=None):
    directory.mkdir(exist_ok=True)
    start = {"e": "run_start", "t": 1.0, "pid": pid or os.getpid(), "model": "m",
             "entries": [{"key": 0, "id": "a"}]}
    path = directory / f"{name}.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in (start, *rows)))
    return path


DELTAS = [
    {"e": "delta", "key": 0, "turn": 1, "kind": "text", "text": "Hel"},
    {"e": "reply", "key": 0, "turn": 1, "text": "Hello"},
    {"e": "entry_end", "key": 0, "ok": False},
]
END = {"e": "run_end", "t": 2.0, "status": "completed"}


def test_snapshot_then_stream_resumes_where_it_left_off(client, recordings):
    path = write_run(recordings, "run-1", *DELTAS)
    snapshot = client.get("/live/runs/run-1").json()
    assert kinds(snapshot["events"]) == ["run_start", "reply", "entry_end"]
    assert snapshot["offset"] == path.stat().st_size
    assert (snapshot["run"]["status"], snapshot["run"]["failed"]) == ("running", 1)
    assert snapshot["run"]["cancellable"] is False

    with path.open("a") as handle:
        handle.write(json.dumps(END) + "\n")
    stream = client.get(f"/live/runs/run-1/stream?after={snapshot['offset']}").text
    data = [json.loads(line[5:]) for line in stream.splitlines() if line.startswith("data:")]
    assert [kinds(batch) for batch in data] == [["run_end"]]
    # A browser reconnect sends the last id it saw, which wins over the URL.
    again = client.get("/live/runs/run-1/stream?after=0",
                       headers={"Last-Event-ID": str(snapshot["offset"])}).text
    assert "run_start" not in again and "run_end" in again


def test_half_written_line_is_left_for_the_next_read(recordings):
    path = write_run(recordings)
    whole = path.stat().st_size
    with path.open("a") as handle:
        handle.write('{"e": "rep')
    rows, offset = live_api.read_events(path)
    assert kinds(rows) == ["run_start"] and offset == whole


async def test_run_list_skips_the_deltas_a_run_writes(recordings):
    with turn() as sink:
        for chunk in ("Hel", "lo", ' "e": "entry_end" é'):
            sink.text(chunk)
            sink.flush()
    path = recordings / "run-1.jsonl"
    everything, end = live_api.read_events(path)
    assert kinds(everything).count("delta") == 3
    rows, offset = live_api.read_events(path, deltas=False)
    assert offset == end == path.stat().st_size
    assert rows == [row for row in everything if row["e"] != "delta"]


def test_run_list_counts_past_odd_and_broken_lines(recordings):
    path = write_run(recordings)
    good = json.dumps({"e": "entry_end", "key": 0, "ok": True}) + "\n"
    odd = [
        '{"e":"delta","t":1,"text":"compact"}\n',        # parsed, then ignored
        '{"t": 1, "e": "delta"}\n',
        '{"e": "delta", "t": 1, "te' + good,             # a torn write took this entry with it
        "\x00\x00not json\n",
        '{"e": "delta-like", "t": 1}\n',
        "\n",
    ]
    with path.open("a") as handle:
        handle.write(good + good.join(odd) + good + '{"e": "delta", "t": 1.5, "key')
    index = live_api.LiveIndex()
    assert index.summary(path)["done"] == len(odd) + 1
    with path.open("a") as handle:
        handle.write('": 0}\n' + good)
    assert index.summary(path)["done"] == len(odd) + 2


def test_two_requests_do_not_count_an_entry_twice(recordings, monkeypatch):
    path = write_run(recordings, "run-1", *DELTAS)
    both_read = threading.Barrier(2)

    def read_together(*args, **kwargs):
        result = read(*args, **kwargs)
        try:
            both_read.wait(timeout=0.3)
        except threading.BrokenBarrierError:
            pass
        return result

    read = live_api.read_events
    monkeypatch.setattr(live_api, "read_events", read_together)
    index = live_api.LiveIndex()
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(index.summary, [path, path]))
    row = index.summary(path)
    assert (row["done"], row["failed"]) == (1, 1)


async def test_waiting_run_lists_leave_threads_for_other_routes(workspace, recordings, monkeypatch):
    import promptpressure.api as api

    importlib.reload(api)
    write_run(recordings, "run-1", *DELTAS)
    reading, release = threading.Event(), threading.Event()

    def slow_read(*args, **kwargs):
        reading.set()
        release.wait(timeout=10)
        return read(*args, **kwargs)

    read = live_api.read_events
    monkeypatch.setattr(live_api, "read_events", slow_read)
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        paths = ["/live/runs", "/live/archive"] * 40  # twice the worker threads
        polls = [asyncio.create_task(http.get(path)) for path in paths]
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            other = await asyncio.wait_for(http.get("/live/configs"), timeout=3)
        finally:
            release.set()
            answers = await asyncio.gather(*polls)
    assert other.status_code == 200
    assert {answer.status_code for answer in answers} == {200}
    assert {answer.json()["runs"][0]["done"] for answer in answers[::2]} == {1}


def test_unfinished_text_survives_compaction():
    assert kinds(live_api.compact(DELTAS[:1])) == ["delta"]


@pytest.mark.parametrize("how", ["dead process", "stale file"])
def test_dead_runs_show_as_interrupted(client, recordings, monkeypatch, how):
    path = write_run(recordings)
    if how == "dead process":
        monkeypatch.setattr(live_api, "_pid_alive", lambda pid: False)
    else:
        os.utime(path, (time.time() - 120,) * 2)
    assert client.get("/live/runs").json()["runs"][0]["status"] == "interrupted"


@pytest.mark.parametrize("run_id", ["missing", "..%2F..%2Fsecret", "%2e%2e", "a.b"])
def test_run_ids_cannot_reach_other_files(client, recordings, tmp_path, run_id):
    write_run(tmp_path, "secret")
    assert client.get(f"/live/runs/{run_id}").status_code == 404


def test_archive_lists_and_replays_saved_results(client, workspace, recordings):
    bundle = workspace / "outputs" / "2026-09-21_10-00-00"
    bundle.mkdir(parents=True)
    (bundle / "manifest.json").write_text('{"model": "grok", "adapter": "grok"}')
    (bundle / "results.json").write_text(json.dumps([
        {"id": "a", "prompt": "hi", "response": "<think>hm</think>Hello", "behavioral_verdict": "pass"},
        {"id": "b", "prompt": '[{"role": "user", "content": "one"}]', "error": "cut off",
         "turn_responses": [{"turn": 1, "user": "one", "assistant": None, "error": "cut off"}]},
    ]))
    listed = client.get("/live/archive").json()["runs"]
    assert [(r["model"], r["file"]) for r in listed] == [("grok", "2026-09-21_10-00-00/results.json")]
    body = client.get(f"/live/archive/{listed[0]['id']}").json()
    assert (body["run"]["total"], body["run"]["failed"], body["run"]["passed"]) == (2, 1, 1)
    reply = next(e for e in body["events"] if e["e"] == "reply")
    assert (reply["thinking"], reply["text"]) == ("hm", "Hello")
    assert "attempt_failed" in kinds(body["events"])
    assert client.get("/live/archive/nope").status_code == 404

    # A recorded run is not listed a second time as a saved result.
    path = write_run(recordings, "run-1", END)
    rows = events(path)
    rows[0]["output_dir"] = str(bundle.resolve())
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert client.get("/live/archive").json()["runs"] == []


def write_config(workspace, name="config_mock.yaml", **extra):
    (workspace / "set.json").write_text(json.dumps([{**ENTRY, "tier": "smoke"}, {**ENTRY, "id": "q", "tier": "quick"}]))
    config = {"adapter": "mock", "model": "m", "model_name": "m", "dataset": "set.json",
              "output": "results.csv", "output_dir": "outputs", "tier": "smoke", **extra}
    (workspace / "configs" / name).write_text(json.dumps(config))


def test_start_runs_a_config_and_records_it(client, workspace, recordings):
    write_config(workspace)
    listed = client.get("/live/configs").json()["configs"][0]
    assert (listed["label"], listed["counts"]["smoke"], listed["counts"]["quick"]) == ("mock", 1, 2)
    started = client.post("/live/start", json={"config": "config_mock.yaml", "tier": "smoke"})
    assert started.status_code == 200, started.text
    run_id = started.json()["id"]
    deadline = time.time() + 15
    while time.time() < deadline:
        runs = [r for r in client.get("/live/runs").json()["runs"] if r["id"] == run_id]
        if runs and runs[0]["status"] != "running":
            break
        time.sleep(0.05)
    assert (runs[0]["status"], runs[0]["source"], runs[0]["streaming"], runs[0]["done"]) == (
        "completed", "app", True, 1)


def test_start_refuses_configs_it_cannot_run(client, workspace):
    write_config(workspace, post_analyze=True, judge={"adapter": "openrouter", "model": "j"})
    post = lambda name: client.post("/live/start", json={"config": name})  # noqa: E731
    assert post("../set.json").status_code == 404
    assert post("missing.yaml").status_code == 404
    judged = post("config_mock.yaml")
    assert judged.status_code == 400 and "terminal" in judged.json()["detail"]


def test_config_errors_do_not_echo_keys(client, workspace):
    write_config(workspace, "bad.yaml", tier="nope", openrouter_api_key="sk-secret-value")
    response = client.post("/live/start", json={"config": "bad.yaml"})
    assert response.status_code == 400
    assert "sk-secret-value" not in response.text


def test_every_route_needs_the_api_secret(workspace, monkeypatch):
    import promptpressure.api as api

    with monkeypatch.context() as patch:
        patch.delenv("PROMPTPRESSURE_DEV_NO_AUTH", raising=False)
        patch.setenv("PROMPTPRESSURE_API_SECRET", "s" * 40)
        importlib.reload(api)
        with TestClient(api.app) as locked:
            for path in ("runs", "runs/x", "runs/x/stream", "archive", "archive/x", "configs"):
                assert locked.get(f"/live/{path}").status_code == 401, path
            assert locked.post("/live/start", json={"config": "x"}).status_code == 401
    importlib.reload(api)
