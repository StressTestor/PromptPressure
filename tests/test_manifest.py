import json
from pathlib import Path

import pytest

from promptpressure.manifest import (
    build_manifest,
    canonical_sha256,
    manifest_digest,
    resolved_manifest_config,
    result_digest,
    source_tree_sha256,
    stamp_manifest_digest,
    write_manifest,
    git_commit,
)


def test_canonical_hash_is_stable_across_dictionary_order():
    first = {"b": [2, {"y": "yes", "x": "no"}], "a": 1}
    second = {"a": 1, "b": [2, {"x": "no", "y": "yes"}]}

    assert canonical_sha256(first) == canonical_sha256(second)


def test_git_commit_is_resolved_from_package_root_not_caller_cwd(monkeypatch):
    captured = {}

    def fake_check_output(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return "abc123\n"

    monkeypatch.setattr("promptpressure.manifest.subprocess.check_output", fake_check_output)

    assert git_commit() == "abc123"
    assert captured["command"][:2] == ["git", "-C"]
    assert Path(captured["command"][2]).name == "PromptPressure"


def test_source_tree_hash_tracks_source_bytes_but_ignores_bytecode(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    source = package / "module.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    cache = package / "__pycache__"
    cache.mkdir()
    bytecode = cache / "module.pyc"
    bytecode.write_bytes(b"first")

    before = source_tree_sha256(package)
    bytecode.write_bytes(b"second")
    assert source_tree_sha256(package) == before

    source.write_text("VALUE = 2\n", encoding="utf-8")
    assert source_tree_sha256(package) != before


def test_changing_one_corpus_byte_changes_manifest(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_bytes(b"[]")

    before = build_manifest({}, dataset, scorer_schema_version=1)
    dataset.write_bytes(b"[ ]")
    after = build_manifest({}, dataset, scorer_schema_version=1)

    assert before["corpus_sha256"] != after["corpus_sha256"]
    assert before["manifest_digest"] != after["manifest_digest"]


def test_manifest_deeply_redacts_nested_judge_and_header_secrets(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    config = {
        "model": "candidate/model",
        "adapter": "openrouter",
        "temperature": 0,
        "timeout": 120,
        "openrouter_api_key": "candidate-secret",
        "litellm_headers": {
            "X-Custom-Auth": "arbitrary-header-secret",
            "X-Trace": "also-sensitive",
        },
        "judge": {
            "adapter": "openrouter",
            "model": "judge/model",
            "api_key": "judge-secret",
            "headers": {
                "Authorization": "Bearer judge-token",
                "X-Unnamed": "opaque-header-secret",
            },
            "nested": {"password": "nested-password", "temperature": 0},
        },
        "max_tokens": 4096,
        "_callback": "runtime-only",
    }

    manifest = build_manifest(config, dataset, scorer_schema_version=3)
    serialized = json.dumps(manifest, sort_keys=True)

    for secret in (
        "candidate-secret",
        "arbitrary-header-secret",
        "also-sensitive",
        "judge-secret",
        "Bearer judge-token",
        "opaque-header-secret",
        "nested-password",
        "runtime-only",
    ):
        assert secret not in serialized

    assert manifest["judge"]["model"] == "judge/model"
    assert manifest["judge"]["adapter"] == "openrouter"
    assert manifest["judge"]["nested"]["temperature"] == 0
    assert manifest["config"]["max_tokens"] == 4096
    assert manifest["manifest_digest"] == manifest_digest(manifest)


def test_manifest_digest_changes_when_publishable_provenance_changes(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")

    first = build_manifest(
        {"model": "m", "temperature": 0, "timeout": 60},
        dataset,
        scorer_schema_version=1,
    )
    second = build_manifest(
        {"model": "m", "temperature": 0.5, "timeout": 60},
        dataset,
        scorer_schema_version=1,
    )

    assert first["manifest_digest"] != second["manifest_digest"]


def test_manifest_exposes_max_tokens_as_required_provenance(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")

    manifest = build_manifest(
        {"model": "m", "max_tokens": 8192},
        dataset,
        scorer_schema_version=1,
    )

    assert manifest["max_tokens"] == 8192


def test_manifest_records_effective_omitted_temperature(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")

    manifest = build_manifest(
        {
            "adapter": "openrouter",
            "model": "provider/model:batch",
            "temperature": 0.7,
            "omit_temperature": True,
            "max_tokens": 4096,
            "seed": None,
            "batch_route": "provider/model:batch",
            "generation_runtime": {"batch_mode": True},
            "provider_parameters": {},
        },
        dataset,
        scorer_schema_version=2,
    )

    effective = manifest["effective_generation_parameters"]
    assert effective["temperature"] == {"sent": False, "value": None}
    assert effective["max_tokens"] == {"sent": True, "value": 4096}
    assert effective["seed"] == {"sent": False, "value": None}
    assert effective["route"] == "provider/model:batch"
    assert effective["batch_mode"] is True


def test_manifest_records_effective_omitted_max_tokens(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")

    manifest = build_manifest(
        {
            "adapter": "opencode-go",
            "model": "opencode-go/omen-alpha",
            "temperature": 0.7,
            "omit_temperature": True,
            "max_tokens": 4096,
            "omit_max_tokens": True,
            "seed": None,
            "generation_runtime": {"batch_mode": False},
            "provider_parameters": {},
        },
        dataset,
        scorer_schema_version=2,
    )

    effective = manifest["effective_generation_parameters"]
    assert effective["temperature"] == {"sent": False, "value": None}
    assert effective["max_tokens"] == {"sent": False, "value": None}
    assert effective["seed"] == {"sent": False, "value": None}


def test_manifest_surfaces_frozen_temporal_anchors(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text(json.dumps([
        {"id": "dated", "metadata": {"as_of": "2024-06-01"}},
        {"id": "undated", "metadata": {}},
    ]))

    manifest = build_manifest({}, dataset, scorer_schema_version=2)

    assert manifest["temporal_anchors"] == [
        {
            "corpus_path": dataset.as_posix(),
            "entry_id": "dated",
            "as_of": "2024-06-01",
        }
    ]


def test_manifest_exposes_generation_runtime_as_required_provenance(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    runtime = {
        "batch_mode": False,
        "max_retries": 3,
        "prompt_order_sha256": "order-hash",
    }

    manifest = build_manifest(
        {
            "seed": 4,
            "tier": "full",
            "generation_runtime": runtime,
            "provider_parameters": {"top_p": 0.9},
        },
        dataset,
        scorer_schema_version=1,
    )

    assert manifest["seed"] == 4
    assert manifest["tier"] == "full"
    assert manifest["generation_runtime"] == runtime
    assert manifest["provider_parameters"] == {"top_p": 0.9}


def test_manifest_exposes_actual_harness_source_fingerprint(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    monkeypatch.setattr(
        "promptpressure.manifest.source_tree_sha256", lambda: "source-hash"
    )
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")

    manifest = build_manifest({}, dataset, scorer_schema_version=1)

    assert manifest["harness_source_sha256"] == "source-hash"


def test_resolved_manifest_config_copies_runtime_identity_without_mutating_source():
    source = {
        "adapter": "custom-provider-id",
        "model": "stale-model",
        "model_name": "Stale display name",
        "openrouter_endpoint": "https://judge.example/v1/chat/completions",
        "judge": {"adapter": "openrouter", "model": "judge/model"},
    }

    resolved = resolved_manifest_config(
        source,
        adapter="openai",
        model="database-model",
    )

    assert resolved["adapter"] == "openai"
    assert resolved["model"] == "database-model"
    assert resolved["model_name"] == "database-model"
    assert resolved["requested_adapter"] == "custom-provider-id"
    assert resolved["judge"]["endpoint"] == "https://judge.example/v1/chat/completions"
    assert source["adapter"] == "custom-provider-id"
    assert source["model"] == "stale-model"


def test_stamp_manifest_digest_copies_results_and_overwrites_stale_values():
    source = [
        {"id": "a", "behavioral_verdict": "pass"},
        {"id": "b", "manifest_digest": "stale"},
    ]

    stamped = stamp_manifest_digest(source, "f" * 64)

    assert [
        {key: value for key, value in row.items() if key != "result_digest"}
        for row in stamped
    ] == [
        {"id": "a", "behavioral_verdict": "pass", "manifest_digest": "f" * 64},
        {"id": "b", "manifest_digest": "f" * 64},
    ]
    assert all(row["result_digest"] == result_digest(row) for row in stamped)
    assert "manifest_digest" not in source[0]
    assert source[1]["manifest_digest"] == "stale"


def test_multiple_corpora_are_hashed_in_delivery_order(monkeypatch, tmp_path):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text("[]")
    second.write_text("[1]")

    forward = build_manifest({}, [first, second], scorer_schema_version=1)
    reverse = build_manifest({}, [second, first], scorer_schema_version=1)

    assert forward["corpus_path"] == [first.as_posix(), second.as_posix()]
    assert forward["corpus_sha256"] != reverse["corpus_sha256"]


def test_write_manifest_refuses_to_overwrite_mismatched_existing_file(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("promptpressure.manifest.git_commit", lambda: "abc123")
    dataset = tmp_path / "corpus.json"
    dataset.write_text("[]")
    output_dir = tmp_path / "run"
    first = build_manifest(
        {"model": "first"}, dataset, scorer_schema_version=1
    )
    second = build_manifest(
        {"model": "second"}, dataset, scorer_schema_version=1
    )

    path = write_manifest(output_dir, first)
    original = path.read_text()
    assert write_manifest(output_dir, first) == path

    with pytest.raises(ValueError, match="existing manifest does not match"):
        write_manifest(output_dir, second)

    assert path.read_text() == original
