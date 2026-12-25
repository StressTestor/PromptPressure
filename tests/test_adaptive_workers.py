"""``max_workers: auto``: the limit, its retry budget, and whole runs using it."""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from promptpressure import cli, rate_limit
from promptpressure.adapters import openrouter_adapter
from promptpressure.compare import assert_comparable
from promptpressure.config import Settings
from promptpressure.launcher_translate import LauncherRequest, launcher_to_settings_dict
from promptpressure.rate_limit import AdaptiveLimit, resolve_auto_workers
from promptpressure.repair import write_repaired_bundle
from promptpressure.resilience import is_rate_limited, retry_with_backoff

real_sleep = asyncio.sleep


def refused(status=429, **headers):
    request = httpx.Request("POST", "http://provider/v1")
    response = httpx.Response(status, request=request, headers=headers)
    return httpx.HTTPStatusError(f"error '{status}'", request=request, response=response)


async def settle():
    for _ in range(5):
        await real_sleep(0)


async def fail(limit, error):
    with pytest.raises(type(error)):
        async with limit.slot():
            raise error


# --- the limit -------------------------------------------------------------


async def test_limit_grows_to_the_ceiling_and_never_past_it():
    limit = AdaptiveLimit(ceiling=5)
    running = most = 0

    async def call():
        nonlocal running, most
        async with limit.slot():
            running += 1
            most = max(most, running)
            assert running <= int(limit.limit)
            await real_sleep(0)
            running -= 1

    await asyncio.gather(*(call() for _ in range(40)))
    assert most == 5
    assert limit.stats() == {"peak": 5, "final_limit": 5, "rate_limit_errors": 0}


async def test_only_rate_limit_errors_halve_the_limit():
    limit = AdaptiveLimit()
    limit.limit = 8.0
    for error in (ValueError("bad"), refused(401), refused(500), httpx.ReadError("429")):
        await fail(limit, error)
    assert limit.limit == 8
    await fail(limit, refused(429))
    assert limit.limit == 4
    async with limit.slot():
        pass
    assert limit.limit == 4.25  # slow growth after the first rejection


@pytest.mark.parametrize("header, pause", [
    ("0.05", 0.05), ("86400", 60), ("soon", None), ("-1", None), ("nan", None),
])
async def test_retry_after_pauses_every_call(header, pause):
    limit = AdaptiveLimit()
    limit.limit = 8.0
    now = asyncio.get_running_loop().time()
    await fail(limit, refused(429, **{"retry-after": header}))
    if pause is None:
        assert limit._resume is None
        return
    assert limit._resume.when() == pytest.approx(now + pause, abs=1)
    if pause < 1:
        async with limit.slot() as queued:
            assert queued >= pause * 0.9
    else:
        limit._resume.cancel()


async def test_rejection_at_the_lowest_limit_pauses_without_retry_after():
    limit = AdaptiveLimit()
    await fail(limit, refused())
    assert (limit.limit, limit._resume) == (1, None)
    await fail(limit, refused())
    assert limit.limit == 1
    assert limit._resume is not None
    limit._resume.cancel()


async def test_gives_up_when_only_rejections_come_back_until_a_success(monkeypatch):
    monkeypatch.setattr(rate_limit, "GIVE_UP_SECONDS", 0)
    limit = AdaptiveLimit()
    limit.limit = 8.0
    async with limit.slot():
        for _ in range(3):
            await fail(limit, refused())
            await real_sleep(0.001)
        assert limit.recoverable  # the outer call may still succeed
    limit.limit = 8.0
    await fail(limit, refused())
    await real_sleep(0.001)
    assert limit.recoverable
    await fail(limit, refused(429, **{"retry-after": "60"}))
    assert not limit.recoverable
    assert limit._resume is None  # remaining prompts fail at once, without a pause
    async with limit.slot():
        pass
    assert limit.recoverable


async def test_highest_priority_goes_first():
    limit = AdaptiveLimit(ceiling=1)
    limit.limit = 1.0
    order = []

    async def call(name, priority):
        async with limit.slot(priority):
            order.append(name)
            await settle()

    await asyncio.gather(
        call("first", 1), call("short", 1), call("long", 9), call("short 2", 1)
    )
    assert order == ["first", "long", "short", "short 2"]


@pytest.mark.parametrize("granted", [False, True])
async def test_cancelled_waiter_gives_its_slot_back(granted):
    limit = AdaptiveLimit(ceiling=1)
    limit.limit = 1.0
    release = asyncio.Event()

    async def hold():
        async with limit.slot():
            await release.wait()
        # The slot is the waiter's now, but the waiter has not woken up yet.
        waiter.cancel()

    async def wait():
        async with limit.slot():
            raise AssertionError("cancelled call must not run")

    holder, waiter = asyncio.create_task(hold()), asyncio.create_task(wait())
    await settle()
    if not granted:
        waiter.cancel()
        await settle()
    release.set()
    await holder
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert limit._active == 0
    async with limit.slot() as queued:
        assert queued < 1


# --- retry budget ----------------------------------------------------------


@pytest.mark.parametrize("error, expected", [
    (refused(429), True), (refused(503), True), (refused(529), True), (refused(401), False),
    (RuntimeError("provider error mid-stream (429): slow down"), True),
    (RuntimeError("401 Unauthorized: rate limit"), False),
    (httpx.ReadError("reset by 429"), False),
])
def test_rate_limit_errors_are_recognised(error, expected):
    assert is_rate_limited(error) is expected


async def test_rate_limit_errors_do_not_use_up_max_retries(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr("promptpressure.resilience.asyncio.sleep", sleep)
    errors = [refused(429), httpx.ReadError(""), refused(429), refused(429)]
    numbers = []

    async def call():
        if errors:
            raise errors.pop(0)
        return "ok"

    assert await retry_with_backoff(
        call, max_retries=1, keep_waiting=lambda: True,
        on_retry=lambda error, number: numbers.append(number),
    ) == ("ok", 4)
    assert numbers == [1, 2, 3, 4]
    assert waits == [5, 5, 10, 20]

    errors.extend(refused(429) for _ in range(9))
    answers = [True] * 6 + [False]
    with pytest.raises(httpx.HTTPStatusError) as failure:
        await retry_with_backoff(call, max_retries=1, keep_waiting=lambda: answers.pop(0))
    assert failure.value.promptpressure_retries_used == 6


async def test_waiting_out_rate_limits_still_respects_a_custom_retryable():
    calls = []

    async def call():
        calls.append(1)
        raise refused()

    with pytest.raises(httpx.HTTPStatusError):
        await retry_with_backoff(
            call, keep_waiting=lambda: True, retryable=lambda error: False
        )
    assert len(calls) == 1


# --- configuration ---------------------------------------------------------


@pytest.mark.parametrize("adapter, expected", [
    ("openrouter", "auto"), ("groq", "auto"), ("deepseek-native", "auto"), ("mock", "auto"),
    ("opencode-go", 1), ("ollama", 1), ("lmstudio", 1),
])
def test_what_auto_means_per_adapter(adapter, expected):
    assert resolve_auto_workers(adapter) == expected


@pytest.mark.parametrize("adapter", [
    "litellm", "deepseek-r1", "deepseek", "codex", "grok", "claude-code", "claude", "new-one",
])
def test_adapters_not_known_to_be_safe_refuse_auto(adapter):
    fields = {"model_name": "m", "dataset": "d.json", "output": "r.csv", "adapter": adapter}
    with pytest.raises(ValueError, match="auto is not supported"):
        Settings(max_workers="auto", **fields)
    assert Settings(max_workers=3, **fields).max_workers == 3


@pytest.mark.parametrize("value, expected", [("auto", "auto"), ("3", 3), (10, 10)])
def test_settings_accept_auto_or_a_number(value, expected):
    fields = {"model_name": "m", "dataset": "d.json", "output": "r.csv", "adapter": "mock"}
    assert Settings(max_workers=value, **fields).max_workers == expected
    for bad in (0, 11, "fast"):
        with pytest.raises(ValueError):
            Settings(max_workers=bad, **fields)


def test_unset_max_workers_stays_distinguishable():
    fields = {"model_name": "m", "dataset": "d.json", "output": "r.csv", "adapter": "codex"}
    assert Settings(**fields).model_dump()["max_workers"] is None


@pytest.mark.parametrize("flags, expected", [
    ([], 2), (["--max-workers", "auto"], "auto"), (["--max-workers", "7"], 7),
])
async def test_max_workers_flag_overrides_the_config(monkeypatch, tmp_path, flags, expected):
    config = tmp_path / "config.yaml"
    config.write_text(
        "{adapter: mock, model_name: m, dataset: d.json, output: r.csv, max_workers: 2}"
    )
    seen = []

    async def run(config, *args, **kwargs):
        seen.append(config["max_workers"])
        return [], str(tmp_path), None

    monkeypatch.setattr(cli, "run_evaluation_suite", run)
    monkeypatch.setattr(cli, "start_metrics_server", lambda: None)
    monkeypatch.setattr(cli, "stop_metrics_server", lambda: None)
    monkeypatch.setattr(sys, "argv", ["promptpressure", "--multi-config", str(config), *flags])
    await cli.main_async()
    assert seen == [expected]


@pytest.mark.parametrize("adapter, value", [("mock", "0"), ("mock", "11"), ("mock", "x"), ("codex", "auto")])
async def test_bad_max_workers_flag_stops_before_any_run(monkeypatch, tmp_path, adapter, value):
    config = tmp_path / "config.yaml"
    config.write_text(f"{{adapter: {adapter}, model_name: m, dataset: d.json, output: r.csv}}")
    monkeypatch.setattr(cli, "run_evaluation_suite", None)
    monkeypatch.setattr(
        sys, "argv", ["promptpressure", "--multi-config", str(config), "--max-workers", value]
    )
    with pytest.raises(SystemExit) as stop:
        await cli.main_async()
    assert stop.value.code == 2


# --- whole runs ------------------------------------------------------------


UNSET = object()


def users(*texts):
    return [{"role": "user", "content": text} for text in texts]


ENTRIES = [
    {"id": "one", "prompt": "one"},
    {"id": "two", "prompt": "two"},
    {"id": "three", "prompt": "three"},
    {"id": "long", "prompt": users("l1", "l2", "l3")},  # last, so only priority starts it early
]


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setenv("PROMPTPRESSURE_LIVE_DIR", str(tmp_path / "live"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr("promptpressure.plugins.PluginManager.load_plugins", lambda self: None)

    async def go(adapter_fn, name, entries=ENTRIES, adapter="openrouter", max_workers="auto", **config):
        database = f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}"
        monkeypatch.setattr("promptpressure.database.DATABASE_URL", database)
        monkeypatch.setattr(cli, "load_adapter", lambda _: adapter_fn)
        dataset = tmp_path / "evals.json"
        dataset.write_text(json.dumps([{**e, "tier": "smoke"} for e in entries]))
        options = {key: config.pop(key) for key in ("batch_mode", "max_retries") if key in config}
        if max_workers is not UNSET:
            config["max_workers"] = max_workers
        results, out, _ = await cli.run_evaluation_suite(
            {
                "adapter": adapter, "model": "m", "model_name": "m", "dataset": str(dataset),
                "output": "results.csv", "output_dir": str(tmp_path / name),
                "use_timestamp_output_dir": False, "tier": "smoke",
                "_evaluation_id": name, **config,
            },
            adapter, request_delay=0, turn_delay=0, **options,
        )
        return results, Path(out)

    return go


def manifest(out):
    return json.loads((out / "manifest.json").read_text())


async def test_auto_run_matches_a_serial_run_and_two_auto_runs_compare(run, monkeypatch):
    calls = []

    async def adapter(prompt, config, messages=None):
        calls.append((prompt, messages))
        openrouter_adapter._last_usage.set({"prompt_tokens": len(prompt), "cost": 0.01})
        await real_sleep(0)
        return f"re {prompt}"

    admitted = []
    slot = AdaptiveLimit.slot

    @asynccontextmanager
    async def recorded_slot(self, priority=0):
        async with slot(self, priority) as queued:
            admitted.append(priority)
            yield queued

    monkeypatch.setattr(AdaptiveLimit, "slot", recorded_slot)
    serial, serial_out = await run(adapter, "serial", max_workers=1)
    serial_calls, calls[:] = list(calls), []
    auto, auto_out = await run(adapter, "auto")

    # "one" and "two" take the two free slots, then the prompt with the most calls
    # left goes before "three". This is the order slots are given out. Calls admitted
    # together can reach the adapter in either order: before Python 3.12, wait_for
    # starts a multi-turn call in a new task.
    assert admitted[:3] == [1, 1, 3]
    key = lambda call: json.dumps(call)
    assert sorted(calls, key=key) == sorted(serial_calls, key=key)
    for row in (*serial, *auto):
        for changing in ("manifest_digest", "result_digest"):
            row.pop(changing)
    assert auto == serial  # same rows, usage and attempts, in dataset order
    costs = [json.loads((out / "cost.json").read_text()) for out in (serial_out, auto_out)]
    assert costs[0]["total_cost_usd"] == pytest.approx(costs[1]["total_cost_usd"])

    runtime = manifest(auto_out)["generation_runtime"]
    assert (runtime["max_workers"], runtime["max_workers_ceiling"]) == ("auto", 10)
    fixed = manifest(serial_out)["generation_runtime"]
    assert fixed["max_workers"] == 1 and "max_workers_ceiling" not in fixed
    assert fixed["prompt_order_sha256"] == runtime["prompt_order_sha256"]

    monkeypatch.setattr("promptpressure.resilience.asyncio.sleep", settle_instead_of_sleep)
    refusals = [refused(), refused()]

    async def busy(prompt, config, messages=None):
        if refusals:
            raise refusals.pop()
        return await adapter(prompt, config, messages)

    monkeypatch.setattr(rate_limit.AdaptiveLimit, "_cut", without_pause(rate_limit.AdaptiveLimit._cut))
    _, busy_out = await run(busy, "busy")
    observed = [
        json.loads((out / "run.jsonl").read_text().splitlines()[-1])["adaptive_concurrency"]
        for out in (auto_out, busy_out)
    ]
    assert observed[0] != observed[1] and observed[1]["rate_limit_errors"] == 2
    assert json.loads((busy_out / "metrics.json").read_text())["adaptive_concurrency"] == observed[1]
    assert_comparable(manifest(auto_out), manifest(busy_out))
    with pytest.raises(ValueError, match="generation_runtime"):
        assert_comparable(manifest(auto_out), manifest(serial_out))


async def settle_instead_of_sleep(seconds):
    await real_sleep(0)


def without_pause(cut):
    return lambda self, pause: cut(self, 0.001)


async def test_queueing_is_outside_the_turn_timeout_and_the_reported_latency(run, monkeypatch):
    monkeypatch.setattr(cli, "AdaptiveLimit", lambda: AdaptiveLimit(ceiling=1))

    async def adapter(prompt, config, messages=None):
        await real_sleep(0.1)
        return "ok"

    # 24 calls, one or two at a time, queue for longer than the 1.5 s a turn may take.
    entries = [{"id": str(i), "prompt": users("a", "b") if i % 2 else "a"} for i in range(16)]
    results, out = await run(adapter, "queued", entries, timeout=1)
    assert [r["error"] for r in results] == [None] * 16
    requests = [json.loads(line) for line in (out / "run.jsonl").read_text().splitlines()]
    latencies = [r["latency_s"] for r in requests if r["type"] == "request"]
    assert min(latencies) >= 0.09
    assert max(latencies) < 1


async def test_permanent_auth_error_is_tried_once_per_prompt(run):
    calls = []

    async def adapter(prompt, config, messages=None):
        calls.append(prompt)
        raise refused(401)

    results, _ = await run(adapter, "auth")
    assert len(calls) == len(ENTRIES)
    assert {r["error_type"] for r in results} == {"model"}


async def test_max_retries_zero_turns_off_rate_limit_retries(run):
    calls = []

    async def adapter(prompt, config, messages=None):
        calls.append(prompt)
        raise refused(429, **{"retry-after": "0.001"})

    results, _ = await run(adapter, "none", max_retries=0)
    assert len(calls) == len(ENTRIES)
    assert [r["error_type"] for r in results] == ["infra"] * 4


async def test_cancelled_run_starts_no_new_calls(run, tmp_path):
    calls, started, stop = [], asyncio.Event(), []

    async def adapter(prompt, config, messages=None):
        calls.append(prompt)
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(run(adapter, "stopped", _is_cancelled=lambda: bool(stop)))
    await asyncio.wait_for(started.wait(), 10)
    await settle()
    stop.append(True)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert len(calls) == 2
    recording = [json.loads(line) for line in (tmp_path / "live" / "stopped.jsonl").open()]
    assert recording[-1]["status"] == "cancelled"
    # Every prompt was open; only the two that held a slot had made an attempt.
    kinds = [event["e"] for event in recording]
    assert (kinds.count("entry_start"), kinds.count("attempt")) == (4, 2)


async def test_local_server_runs_one_at_a_time_and_says_so(run, capsys):
    running = most = 0

    async def adapter(prompt, config, messages=None):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await real_sleep(0)
        running -= 1
        return "ok"

    _, out = await run(adapter, "local", adapter="lmstudio")
    assert most == 1
    assert "auto runs lmstudio one request at a time" in capsys.readouterr().out
    assert manifest(out)["generation_runtime"]["max_workers"] == 1


@pytest.mark.parametrize("adapter, expected", [
    ("openrouter", "auto"), ("groq", "auto"), ("deepseek-native", "auto"),
    ("litellm", 1), ("deepseek-r1", 1), ("opencode-go", 1), ("ollama", 1), ("lmstudio", 1),
    ("codex", 1), ("grok", 1), ("claude-code", 1), ("mock", 1),
])
@pytest.mark.parametrize("started_from", ["terminal", "app"])
async def test_unset_max_workers_depends_on_the_adapter(run, adapter, expected, started_from):
    async def reply(prompt, config, messages=None):
        return "ok"

    # A terminal run passes None from Settings; an app run has no such key at all.
    if started_from == "app":
        request = LauncherRequest(provider=adapter, model="m", eval_set_ids=["evals_dataset.json"])
        assert "max_workers" not in launcher_to_settings_dict(request, run_id="r")
        config = {"max_workers": UNSET}
    else:
        config = {"max_workers": None}
    _, out = await run(reply, "default", adapter=adapter, **config)
    assert manifest(out)["generation_runtime"]["max_workers"] == expected


async def test_batch_results_make_no_call_and_failed_ones_fall_back(run, monkeypatch):
    calls = []

    async def adapter(prompt, config, messages=None):
        calls.append(prompt)
        return "live"

    async def run_batch(entries, model, config):
        return {str(e["id"]): {"content": "batched", "usage": {}} if e["id"] != "two" else
                {"content": "", "error": "failed", "usage": {}} for e in entries}

    monkeypatch.setattr(cli, "run_batch", run_batch)
    results, _ = await run(
        adapter, "batch", batch_mode=True, batch=True, batch_route="m:batch",
    )
    assert [r["id"] for r in results] == ["one", "two", "three", "long"]
    assert [bool(r.get("batch")) for r in results] == [True, False, True, False]
    assert sorted(calls) == ["l1", "l2", "l3", "two"]


async def test_batch_results_are_not_all_written_at_once(run, monkeypatch):
    running = most = 0

    async def run_batch(entries, model, config):
        return {str(e["id"]): {"content": "batched", "usage": {}} for e in entries}

    async def watch(event, data):
        nonlocal running, most
        running += 1 if event == "start_prompt" else -1
        most = max(most, running)
        await settle()

    monkeypatch.setattr(cli, "run_batch", run_batch)
    entries = [{"id": str(i), "prompt": "a"} for i in range(30)]
    await run(None, "batch", entries, batch_mode=True, batch=True,
              batch_route="m:batch", _callback=watch)
    assert most == 10


async def test_failed_prompt_of_an_auto_run_can_be_repaired(run, tmp_path):
    broken = {"two"}

    async def adapter(prompt, config, messages=None):
        if prompt in broken:
            raise refused(400)
        return "ok"

    _, base = await run(adapter, "base")
    broken.clear()
    _, repair = await run(adapter, "repair", entry_ids=["two"])
    out = write_repaired_bundle(
        base / "results.json", [repair / "results.json"], tmp_path / "repaired"
    )
    rows = json.loads((out / "results_repaired.json").read_text())
    assert [r["error"] for r in rows] == [None] * 4
