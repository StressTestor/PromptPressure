import json

import pytest

from promptpressure.manifest import build_manifest
from promptpressure.run_log import RunLog


def test_run_log_persists_identical_manifest_in_exact_run_directory(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    run_dir = tmp_path / "outputs" / "2026-07-13_04-00-00"
    manifest = build_manifest(
        {
            "model": "candidate/model",
            "temperature": 0,
            "timeout": 60,
            "judge": {"model": "judge/model", "api_key": "do-not-log"},
        },
        dataset,
        scorer_schema_version=1,
    )

    log = RunLog(run_dir, manifest=manifest)
    log.record(entry_id="tc_001", model="candidate/model")
    log.close()

    manifest_path = run_dir / "manifest.json"
    run_log_path = run_dir / "run.jsonl"
    persisted_manifest = json.loads(manifest_path.read_text())
    lines = [json.loads(line) for line in run_log_path.read_text().splitlines()]

    assert persisted_manifest == manifest
    assert lines[0]["type"] == "header"
    assert lines[0]["manifest"] == manifest
    assert lines[0]["manifest_digest"] == manifest["manifest_digest"]
    assert lines[1]["type"] == "request"
    assert lines[-1] == {
        "type": "summary",
        "ts": lines[-1]["ts"],
        "total_requests": 1,
    }
    assert "do-not-log" not in run_log_path.read_text()
    assert manifest_path.parent == run_dir


def test_run_log_snapshots_manifest_before_caller_mutation(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    manifest = build_manifest({}, dataset, scorer_schema_version=1)

    log = RunLog(tmp_path / "run", manifest=manifest)
    manifest["corpus_sha256"] = "mutated"
    log.close()

    persisted = json.loads((tmp_path / "run" / "manifest.json").read_text())
    header = json.loads((tmp_path / "run" / "run.jsonl").read_text().splitlines()[0])

    assert persisted == header["manifest"]
    assert persisted["corpus_sha256"] != "mutated"


def test_run_log_preserves_zero_cost_as_reported_value(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    manifest = build_manifest({}, dataset, scorer_schema_version=2)

    log = RunLog(tmp_path / "run", manifest=manifest)
    log.record(entry_id="free-route", model="candidate/model", cost=0.0)
    log.close()

    request = json.loads(
        (tmp_path / "run" / "run.jsonl").read_text().splitlines()[1]
    )
    assert request["cost_usd"] == 0.0


def test_manifest_mismatch_does_not_truncate_existing_run_log(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    run_dir = tmp_path / "run"
    first = build_manifest(
        {"model": "first"}, dataset, scorer_schema_version=1
    )
    second = build_manifest(
        {"model": "second"}, dataset, scorer_schema_version=1
    )

    initial = RunLog(run_dir, manifest=first)
    initial.close()
    run_log_path = run_dir / "run.jsonl"
    original_log = run_log_path.read_text()

    with pytest.raises(FileExistsError):
        RunLog(run_dir, manifest=second)

    assert run_log_path.read_text() == original_log


def test_matching_manifest_cannot_reuse_and_truncate_an_existing_run(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    run_dir = tmp_path / "run"
    manifest = build_manifest({}, dataset, scorer_schema_version=1)

    initial = RunLog(run_dir, manifest=manifest)
    initial.record(entry_id="first", model="candidate")
    initial.close()
    run_log_path = run_dir / "run.jsonl"
    original_log = run_log_path.read_text()

    with pytest.raises(FileExistsError):
        RunLog(run_dir, manifest=manifest)

    assert run_log_path.read_text() == original_log


def test_stale_run_log_does_not_gain_a_new_manifest(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    run_log_path = run_dir / "run.jsonl"
    run_log_path.write_text("historical log\n", encoding="utf-8")
    manifest = build_manifest({}, dataset, scorer_schema_version=1)

    with pytest.raises(FileExistsError):
        RunLog(run_dir, manifest=manifest)

    assert run_log_path.read_text(encoding="utf-8") == "historical log\n"
    assert not (run_dir / "manifest.json").exists()
