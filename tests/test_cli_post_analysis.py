import json

import pytest

from promptpressure import cli
from promptpressure.manifest import manifest_digest, stamp_manifest_digest


def _config(model, *, post_analyze=False, judge=None):
    return {
        "model": model,
        "model_name": model,
        "adapter": "mock",
        "output": f"{model}.csv",
        "post_analyze": post_analyze,
        "judge": judge,
        "openrouter_api_key": "test-key",
    }


def _judge(model="judge-model"):
    return {
        "adapter": "openrouter",
        "model": model,
        "temperature": 0.0,
        "seed": 0,
        "repeats": 2,
        "max_tokens": 2048,
        "timeout": 60.0,
    }


def test_multiple_configs_never_trigger_an_implicit_judge():
    configs = [_config("a"), _config("b")]

    assert cli.resolve_post_analysis_adapter(configs, None) is None


def test_cli_post_analysis_requires_explicit_judge_before_generation():
    configs = [_config("a"), _config("b")]

    with pytest.raises(ValueError, match="explicit judge"):
        cli.resolve_post_analysis_adapter(configs, "openrouter")


def test_cli_verifies_judge_credential_before_generation(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    config = _config("candidate", post_analyze=True, judge=_judge())
    config.pop("openrouter_api_key")

    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        cli.resolve_post_analysis_adapter([config], None)


def test_multi_config_post_analysis_requires_identical_judge_contracts():
    configs = [
        _config("a", post_analyze=True, judge=_judge("judge-a")),
        _config("b", post_analyze=True, judge=_judge("judge-b")),
    ]

    with pytest.raises(ValueError, match="identical judge"):
        cli.resolve_post_analysis_adapter(configs, None)


def test_multi_config_post_analysis_rejects_different_judge_endpoints():
    configs = [
        _config("a", post_analyze=True, judge=_judge()),
        _config("b", post_analyze=True, judge=_judge()),
    ]
    configs[0]["openrouter_endpoint"] = "https://judge-a.example/v1"
    configs[1]["openrouter_endpoint"] = "https://judge-b.example/v1"

    with pytest.raises(ValueError, match="identical judge"):
        cli.resolve_post_analysis_adapter(configs, None)


def test_config_driven_post_analysis_cannot_be_enabled_for_only_one_run():
    configs = [
        _config("a", post_analyze=True, judge=_judge()),
        _config("b", post_analyze=False, judge=_judge()),
    ]

    with pytest.raises(ValueError, match="every config"):
        cli.resolve_post_analysis_adapter(configs, None)


def test_matching_explicit_judge_is_accepted_for_all_runs():
    configs = [
        _config("a", post_analyze=True, judge=_judge()),
        _config("b", post_analyze=True, judge=_judge()),
    ]

    assert cli.resolve_post_analysis_adapter(configs, None) == "openrouter"
    assert cli.resolve_post_analysis_adapter(configs, "openrouter") == "openrouter"


@pytest.mark.asyncio
async def test_post_analysis_uses_exact_run_directory_and_rewrites_canonical_json(
    monkeypatch, tmp_path
):
    run_dir = tmp_path / "outputs" / "timestamped-run"
    run_dir.mkdir(parents=True)
    config = _config("candidate", post_analyze=True, judge=_judge())
    manifest = {
        "manifest_version": 1,
        "model": "candidate",
        "judge": _judge(),
    }
    digest = manifest_digest(manifest)
    manifest["manifest_digest"] = digest
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    results = stamp_manifest_digest([{
        "id": "one",
        "response": "candidate response",
        "transport_status": "ok",
        "grading_status": "not_run",
        "behavioral_verdict": None,
    }], digest)
    captured = {}

    async def fake_post_analyze(rows, runtime_config):
        captured["config"] = runtime_config
        return [{
            **rows[0],
            "grading_status": "scored",
            "behavioral_verdict": "pass",
        }]

    monkeypatch.setattr(cli, "post_analyze_openrouter", fake_post_analyze)

    scored = await cli.post_analyze_run(results, config, run_dir, "openrouter")

    assert captured["config"]["output_dir"] == str(run_dir)
    assert scored[0]["manifest_digest"] == digest
    persisted = json.loads((run_dir / "candidate.json").read_text())
    assert persisted == scored


@pytest.mark.asyncio
async def test_post_analysis_refuses_judge_that_differs_from_run_manifest(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    config = _config("candidate", post_analyze=True, judge=_judge("judge-b"))
    manifest = {
        "manifest_version": 1,
        "model": "candidate",
        "judge": _judge("judge-a"),
    }
    digest = manifest_digest(manifest)
    manifest["manifest_digest"] = digest
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    results = stamp_manifest_digest([{"id": "one"}], digest)

    with pytest.raises(ValueError, match="does not match the run manifest"):
        await cli.post_analyze_run(results, config, run_dir, "openrouter")
