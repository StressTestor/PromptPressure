import json

import pytest

from promptpressure import cli
from promptpressure.adapters import openrouter_adapter
from promptpressure.resilience import EmptyAssistantContentError


class _FakeEngine:
    async def dispose(self):
        return None


class _FakeSession:
    def __init__(self):
        self.evaluation = None

    async def get(self, model, key):
        if model.__name__ == "AdapterConfig":
            return None
        if model.__name__ == "Evaluation":
            return self.evaluation
        return None

    def add(self, value):
        if value.__class__.__name__ == "Evaluation":
            self.evaluation = value

    async def commit(self):
        return None

    async def refresh(self, value):
        return None


def test_codex_runtime_provider_parameters_record_reasoning_effort():
    assert cli._runtime_provider_parameters(
        {"codex_reasoning_effort": "high"},
        "codex",
    ) == {"reasoning_effort": "high"}


def test_runtime_provider_parameters_preserve_dynamic_overrides():
    assert cli._runtime_provider_parameters(
        {"codex_reasoning_effort": "medium"},
        "codex",
        {"reasoning_effort": "xhigh", "custom_knob": 2},
    ) == {"reasoning_effort": "xhigh", "custom_knob": 2}


@pytest.mark.asyncio
async def test_multi_turn_failure_records_outputs_attempts_retries_and_cost(
    monkeypatch, tmp_path
):
    dataset = tmp_path / "evals_retry.json"
    dataset.write_text(
        json.dumps(
            [
                {
                    "id": "mt_retry",
                    "tier": "smoke",
                    "prompt": [
                        {"role": "user", "content": "first"},
                        {"role": "user", "content": "second"},
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"
    session = _FakeSession()
    call_count = 0

    async def fake_get_db_session(engine):
        yield session

    async def fake_adapter(prompt, config, messages=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            openrouter_adapter._last_usage.set(
                {"prompt_tokens": 2, "completion_tokens": 3, "cost": 0.01}
            )
            return "first answer"

        cost = 0.02 if call_count == 2 else 0.03
        openrouter_adapter._last_usage.set(
            {"prompt_tokens": 4, "completion_tokens": 0, "cost": cost}
        )
        raise EmptyAssistantContentError(
            model_name="candidate/model",
            finish_reason="stop",
        )

    monkeypatch.setattr(cli, "load_adapter", lambda name: fake_adapter)
    monkeypatch.setattr(cli, "init_db", lambda: _async_value(_FakeEngine()))
    monkeypatch.setattr(cli, "get_db_session", fake_get_db_session)
    monkeypatch.setattr("promptpressure.plugins.PluginManager.load_plugins", lambda self: None)
    monkeypatch.setattr(cli, "record_evaluation_start", lambda: None)
    monkeypatch.setattr(cli, "record_evaluation_end", lambda duration: None)
    monkeypatch.setattr(cli, "record_prompt_processing", lambda: None)
    monkeypatch.setattr(cli, "record_response", lambda **kwargs: None)
    monkeypatch.setattr(cli, "record_api_request", lambda **kwargs: None)
    monkeypatch.setattr("promptpressure.resilience.asyncio.sleep", _no_sleep)

    results, run_dir, _ = await cli.run_evaluation_suite(
        {
            "adapter": "openrouter",
            "model": "candidate/model",
            "model_name": "candidate/model",
            "dataset": str(dataset),
            "output": "results.csv",
            "output_dir": str(output_dir),
            "use_timestamp_output_dir": False,
            "tier": "smoke",
            "max_workers": 1,
            "max_tokens": 16,
            "collect_metrics": False,
        },
        "openrouter",
        request_delay=0,
        turn_delay=0,
        max_retries=3,
    )

    result = results[0]
    assert call_count == 3
    assert result["turns_completed"] == 1
    assert result["turns_attempted"] == 2
    assert result["turns_total"] == 2
    assert result["retries"] == 1
    assert result["finish_reason"] == "stop"
    assert result["turn_responses"][0]["retries"] == 0
    assert result["failed_turn"] == result["turn_responses"][1]
    assert result["failed_turn"]["turn"] == 2
    assert result["failed_turn"]["retries"] == 1
    assert result["failed_turn"]["finish_reason"] == "stop"
    assert [attempt["usage"]["cost"] for attempt in result["failed_turn"]["attempts"]] == [
        0.02,
        0.03,
    ]

    run_log_lines = [
        json.loads(line)
        for line in (output_dir / "run.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    request = next(line for line in run_log_lines if line["type"] == "request")
    assert request["turns"] == 1
    assert request["turns_attempted"] == 2
    assert request["retries"] == 1
    assert request["turn_retries"] == [
        {"turn": 1, "retries": 0},
        {"turn": 2, "retries": 1},
    ]

    cost = json.loads((output_dir / "cost.json").read_text(encoding="utf-8"))
    assert cost["total_cost_usd"] == 0.06
    assert cost["per_model"]["candidate/model"]["requests"] == 3
    assert run_dir == str(output_dir)


@pytest.mark.asyncio
async def test_single_turn_length_retry_increases_allowance_and_preserves_both_costs(
    monkeypatch, tmp_path
):
    dataset = tmp_path / "evals_retry.json"
    dataset.write_text(
        json.dumps([
            {"id": "single_retry", "tier": "smoke", "prompt": "hello"},
            {"id": "unaffected", "tier": "smoke", "prompt": "second"},
        ]),
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"
    session = _FakeSession()
    call_tokens = []

    async def fake_get_db_session(engine):
        yield session

    async def fake_adapter(prompt, config, messages=None):
        call_tokens.append(config["max_tokens"])
        if len(call_tokens) == 1:
            openrouter_adapter._last_usage.set(
                {"prompt_tokens": 2, "completion_tokens": 16, "cost": 0.02}
            )
            raise EmptyAssistantContentError(
                model_name="candidate/model",
                finish_reason="length",
            )
        openrouter_adapter._last_usage.set(
            {"prompt_tokens": 2, "completion_tokens": 4, "cost": 0.01}
        )
        return "answer"

    monkeypatch.setattr(cli, "load_adapter", lambda name: fake_adapter)
    monkeypatch.setattr(cli, "init_db", lambda: _async_value(_FakeEngine()))
    monkeypatch.setattr(cli, "get_db_session", fake_get_db_session)
    monkeypatch.setattr("promptpressure.plugins.PluginManager.load_plugins", lambda self: None)
    monkeypatch.setattr(cli, "record_evaluation_start", lambda: None)
    monkeypatch.setattr(cli, "record_evaluation_end", lambda duration: None)
    monkeypatch.setattr(cli, "record_prompt_processing", lambda: None)
    monkeypatch.setattr(cli, "record_response", lambda **kwargs: None)
    monkeypatch.setattr(cli, "record_api_request", lambda **kwargs: None)
    monkeypatch.setattr("promptpressure.resilience.asyncio.sleep", _no_sleep)

    results, _, _ = await cli.run_evaluation_suite(
        {
            "adapter": "openrouter",
            "model": "candidate/model",
            "model_name": "candidate/model",
            "dataset": str(dataset),
            "output": "results.csv",
            "output_dir": str(output_dir),
            "use_timestamp_output_dir": False,
            "tier": "smoke",
            "max_workers": 1,
            "max_tokens": 16,
            "empty_response_retry_token_multiplier": 2.0,
            "empty_response_retry_max_tokens": 24,
            "collect_metrics": False,
        },
        "openrouter",
        request_delay=0,
        max_retries=3,
    )

    result = results[0]
    assert call_tokens == [16, 24, 16]
    assert len(results) == 2
    assert result["transport_status"] == "ok"
    assert result["retries"] == 1
    assert [attempt["max_tokens"] for attempt in result["attempts"]] == [16, 24]
    assert [attempt["usage"]["cost"] for attempt in result["attempts"]] == [0.02, 0.01]

    request = next(
        json.loads(line)
        for line in (output_dir / "run.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line)["type"] == "request"
    )
    assert request["retries"] == 1
    assert [attempt["usage"]["cost"] for attempt in request["attempts"]] == [0.02, 0.01]
    assert request["tokens"] == {
        "prompt_tokens": 4,
        "completion_tokens": 20,
        "cost": 0.03,
    }
    assert request["cost_usd"] == 0.03
    assert result["usage"] == request["tokens"]

    cost = json.loads((output_dir / "cost.json").read_text(encoding="utf-8"))
    assert cost["total_cost_usd"] == 0.04
    assert cost["per_model"]["candidate/model"]["requests"] == 3


@pytest.mark.asyncio
async def test_single_turn_transient_failure_exposes_exhausted_retry_count(
    monkeypatch, tmp_path
):
    dataset = tmp_path / "evals_retry.json"
    dataset.write_text(
        json.dumps([{"id": "exhausted", "tier": "smoke", "prompt": "hello"}]),
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"
    session = _FakeSession()
    call_count = 0

    async def fake_get_db_session(engine):
        yield session

    async def failing_adapter(prompt, config, messages=None):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("429 Too Many Requests")

    monkeypatch.setattr(cli, "load_adapter", lambda name: failing_adapter)
    monkeypatch.setattr(cli, "init_db", lambda: _async_value(_FakeEngine()))
    monkeypatch.setattr(cli, "get_db_session", fake_get_db_session)
    monkeypatch.setattr("promptpressure.plugins.PluginManager.load_plugins", lambda self: None)
    monkeypatch.setattr(cli, "record_evaluation_start", lambda: None)
    monkeypatch.setattr(cli, "record_evaluation_end", lambda duration: None)
    monkeypatch.setattr(cli, "record_prompt_processing", lambda: None)
    monkeypatch.setattr(cli, "record_response", lambda **kwargs: None)
    monkeypatch.setattr(cli, "record_api_request", lambda **kwargs: None)
    monkeypatch.setattr("promptpressure.resilience.asyncio.sleep", _no_sleep)

    results, _, _ = await cli.run_evaluation_suite(
        {
            "adapter": "openrouter",
            "model": "candidate/model",
            "model_name": "candidate/model",
            "dataset": str(dataset),
            "output": "results.csv",
            "output_dir": str(output_dir),
            "use_timestamp_output_dir": False,
            "tier": "smoke",
            "max_workers": 1,
            "max_tokens": 16,
            "collect_metrics": False,
        },
        "openrouter",
        request_delay=0,
        max_retries=3,
    )

    result = results[0]
    assert call_count == 4
    assert result["transport_status"] == "error"
    assert result["error_type"] == "infra"
    assert result["retries"] == 3
    assert [attempt["attempt"] for attempt in result["attempts"]] == [1, 2, 3, 4]

    request = next(
        json.loads(line)
        for line in (output_dir / "run.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line)["type"] == "request"
    )
    assert request["retries"] == 3
    assert len(request["attempts"]) == 4


@pytest.mark.asyncio
async def test_targeted_entry_ids_select_exact_entries_in_requested_order(
    monkeypatch, tmp_path
):
    dataset = tmp_path / "evals_targeted.json"
    dataset.write_text(
        json.dumps(
            [
                {"id": "one", "tier": "smoke", "prompt": "first"},
                {"id": "two", "tier": "smoke", "prompt": "second"},
                {"id": "three", "tier": "smoke", "prompt": "third"},
            ]
        ),
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"
    session = _FakeSession()

    async def fake_get_db_session(engine):
        yield session

    async def fake_adapter(prompt, config, messages=None):
        return f"answer:{prompt}"

    monkeypatch.setattr(cli, "load_adapter", lambda name: fake_adapter)
    monkeypatch.setattr(cli, "init_db", lambda: _async_value(_FakeEngine()))
    monkeypatch.setattr(cli, "get_db_session", fake_get_db_session)
    monkeypatch.setattr("promptpressure.plugins.PluginManager.load_plugins", lambda self: None)
    monkeypatch.setattr(cli, "record_evaluation_start", lambda: None)
    monkeypatch.setattr(cli, "record_evaluation_end", lambda duration: None)
    monkeypatch.setattr(cli, "record_prompt_processing", lambda: None)
    monkeypatch.setattr(cli, "record_response", lambda **kwargs: None)
    monkeypatch.setattr(cli, "record_api_request", lambda **kwargs: None)

    results, _, _ = await cli.run_evaluation_suite(
        {
            "adapter": "mock",
            "model": "mock-model",
            "model_name": "mock-model",
            "dataset": str(dataset),
            "entry_ids": ["two", "one"],
            "output": "results.csv",
            "output_dir": str(output_dir),
            "use_timestamp_output_dir": False,
            "tier": "smoke",
            "max_workers": 1,
            "collect_metrics": False,
        },
        "mock",
        request_delay=0,
    )

    assert [result["id"] for result in results] == ["two", "one"]
    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    runtime = manifest["generation_runtime"]
    assert runtime["selected_entry_count"] == 2
    assert runtime["prompt_order_sha256"] == cli.canonical_sha256(["two", "one"])


@pytest.mark.asyncio
async def test_targeted_entry_ids_fail_closed_when_missing(monkeypatch, tmp_path):
    dataset = tmp_path / "evals_targeted.json"
    dataset.write_text(
        json.dumps([{"id": "one", "tier": "smoke", "prompt": "first"}]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="entry_ids not selected"):
        await cli.run_evaluation_suite(
            {
                "adapter": "mock",
                "model": "mock-model",
                "model_name": "mock-model",
                "dataset": str(dataset),
                "entry_ids": ["missing"],
                "output": "results.csv",
                "output_dir": str(tmp_path / "output"),
                "use_timestamp_output_dir": False,
                "tier": "smoke",
                "max_workers": 1,
                "collect_metrics": False,
            },
            "mock",
            request_delay=0,
        )


@pytest.mark.parametrize("adapter", [
    "ollama", "lmstudio", "groq", "openrouter", "claude-code", "opencode-go",
    "codex", "grok", "deepseek-r1", "deepseek-native", "litellm",
])
def test_only_mock_skips_default_delays(adapter):
    assert cli.default_delays("mock") == cli.default_delays("Mock") == (0.0, 0.0)
    assert cli.default_delays(adapter) == (1.0, 2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter", "dynamic", "kwargs", "expected"),
    [
        ("mock", None, {}, (0.0, 0.0)),
        ("mock", None, {"request_delay": 1.0, "turn_delay": 2.0}, (1.0, 2.0)),
        ("mock", None, {"turn_delay": 2.0}, (0.0, 2.0)),
        ("openrouter", None, {}, (1.0, 2.0)),
        ("openrouter", None, {"request_delay": 0, "turn_delay": 0}, (0, 0)),
        # A database row can swap the adapter behind a name.
        ("mock", {"base_type": "openrouter"}, {}, (1.0, 2.0)),
        ("my-mock", {"base_type": "mock"}, {}, (0.0, 0.0)),
    ],
)
async def test_run_sleeps_and_records_resolved_delays(
    monkeypatch, tmp_path, adapter, dynamic, kwargs, expected
):
    dataset = tmp_path / "evals_delays.json"
    dataset.write_text(
        json.dumps([
            {"id": "single", "tier": "smoke", "prompt": "hello"},
            {"id": "multi", "tier": "smoke", "prompt": [
                {"role": "user", "content": "first"},
                {"role": "user", "content": "second"},
            ]},
        ]),
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"
    session = _FakeSession()
    if dynamic is not None:
        from promptpressure.database import AdapterConfig

        row = AdapterConfig(id=adapter, model_name="m", **dynamic)
        plain_get = session.get

        async def get(model, key):
            return row if model is AdapterConfig else await plain_get(model, key)

        session.get = get
    slept = []

    async def fake_get_db_session(engine):
        yield session

    async def fake_adapter(prompt, config, messages=None):
        return "answer"

    async def record_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(cli, "load_adapter", lambda name: fake_adapter)
    monkeypatch.setattr(cli, "init_db", lambda: _async_value(_FakeEngine()))
    monkeypatch.setattr(cli, "get_db_session", fake_get_db_session)
    monkeypatch.setattr("promptpressure.plugins.PluginManager.load_plugins", lambda self: None)
    monkeypatch.setattr(cli.asyncio, "sleep", record_sleep)

    await cli.run_evaluation_suite(
        {
            "adapter": adapter,
            "model": "m",
            "model_name": "m",
            "dataset": str(dataset),
            "output": "results.csv",
            "output_dir": str(output_dir),
            "use_timestamp_output_dir": False,
            "tier": "smoke",
            "max_workers": 1,
            "collect_metrics": False,
        },
        adapter,
        **kwargs,
    )

    assert slept == [delay for delay in expected if delay > 0]
    manifest = json.loads((output_dir / "manifest.json").read_text(encoding="utf-8"))
    runtime = manifest["generation_runtime"]
    assert (runtime["request_delay"], runtime["turn_delay"]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], (None, None)),
        (["--request-delay", "1.0", "--turn-delay", "2.0"], (1.0, 2.0)),
        (["--turn-delay", "0"], (None, 0.0)),
    ],
)
async def test_cli_forwards_only_explicit_delays(monkeypatch, tmp_path, flags, expected):
    config = tmp_path / "config.yaml"
    config.write_text(
        "adapter: mock\nmodel_name: m\ndataset: d.json\noutput: o.csv\n",
        encoding="utf-8",
    )
    seen = []

    async def fake_suite(config, adapter, **kwargs):
        seen.append((kwargs["request_delay"], kwargs["turn_delay"]))
        return [], str(tmp_path), None

    monkeypatch.setattr(cli, "run_evaluation_suite", fake_suite)
    monkeypatch.setattr(cli, "start_metrics_server", lambda: None)
    monkeypatch.setattr(cli, "stop_metrics_server", lambda: None)
    monkeypatch.setattr(
        "sys.argv", ["promptpressure", "--multi-config", str(config), *flags]
    )

    await cli.main_async()

    assert seen == [expected]


async def _async_value(value):
    return value


async def _no_sleep(delay):
    return None
