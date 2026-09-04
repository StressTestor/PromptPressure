import json

import pytest

from promptpressure.manifest import manifest_digest, stamp_manifest_digest
from promptpressure.repair import build_repaired_bundle, load_bundle


def _manifest(*, model="candidate/model", entry_ids=None):
    manifest = {
        "manifest_version": 2,
        "harness_commit": "a" * 40,
        "harness_source_sha256": "b" * 64,
        "corpus_path": "evals.json",
        "corpus_sha256": "c" * 64,
        "corpora": [{"path": "evals.json", "sha256": "c" * 64}],
        "temporal_anchors": [],
        "config_sha256": "d" * 64,
        "scorer_schema_version": 2,
        "model": model,
        "adapter": "mock",
        "temperature": 0.7,
        "timeout": 60,
        "max_tokens": 100,
        "seed": None,
        "tier": "full",
        "generation_runtime": {"selected_entry_count": 2},
        "effective_generation_parameters": {
            "temperature": {"sent": True, "value": 0.7},
            "max_tokens": {"sent": True, "value": 100},
            "seed": {"sent": False, "value": None},
            "route": model,
            "batch_mode": False,
        },
        "provider_parameters": {},
        "judge": None,
        "config": {"entry_ids": entry_ids or []},
    }
    manifest["manifest_digest"] = manifest_digest(manifest)
    return manifest


def _row(entry_id, *, status, response=""):
    return {
        "id": entry_id,
        "prompt": f"prompt:{entry_id}",
        "response": response,
        "model": "candidate/model",
        "is_simulation": False,
        "transport_status": status,
        "success": status == "ok",
        "error": None if status == "ok" else "timeout",
        "error_type": None if status == "ok" else "infra",
        "behavioral_verdict": "indeterminate",
        "grading_status": "not_applicable",
        "publication_status": "review",
    }


def _bundle(tmp_path, name, manifest, rows):
    directory = tmp_path / name
    directory.mkdir()
    stamped = stamp_manifest_digest(rows, manifest["manifest_digest"])
    result_path = directory / "results.json"
    result_path.write_text(json.dumps(stamped), encoding="utf-8")
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return load_bundle(result_path)


def test_build_repaired_bundle_replaces_only_failed_row_and_tracks_sources(tmp_path):
    base_manifest = _manifest()
    repair_manifest = _manifest(entry_ids=["failed"])
    base = _bundle(
        tmp_path,
        "base",
        base_manifest,
        [
            _row("kept", status="ok", response="original"),
            _row("failed", status="error"),
        ],
    )
    repair = _bundle(
        tmp_path,
        "repair",
        repair_manifest,
        [_row("failed", status="ok", response="recovered")],
    )

    rows, manifest = build_repaired_bundle(base, [repair])

    assert [row["id"] for row in rows] == ["kept", "failed"]
    assert rows[0]["response"] == "original"
    assert rows[0]["source_role"] == "base"
    assert rows[1]["response"] == "recovered"
    assert rows[1]["source_role"] == "repair"
    assert all(row["transport_status"] == "ok" for row in rows)
    assert all(row["manifest_digest"] == manifest["manifest_digest"] for row in rows)
    assert manifest["artifact_kind"] == "derived_transport_repair"
    assert manifest["replaced_entry_ids"] == ["failed"]


def test_build_repaired_bundle_rejects_replacing_successful_base_row(tmp_path):
    base = _bundle(
        tmp_path,
        "base",
        _manifest(),
        [_row("kept", status="ok", response="original")],
    )
    repair = _bundle(
        tmp_path,
        "repair",
        _manifest(entry_ids=["kept"]),
        [_row("kept", status="ok", response="replacement")],
    )

    with pytest.raises(ValueError, match="no transport failures"):
        build_repaired_bundle(base, [repair])


def test_build_repaired_bundle_rejects_generation_identity_mismatch(tmp_path):
    base = _bundle(
        tmp_path,
        "base",
        _manifest(),
        [_row("failed", status="error")],
    )
    repair_manifest = _manifest(model="other/model", entry_ids=["failed"])
    repair_row = _row("failed", status="ok", response="replacement")
    repair_row["model"] = "other/model"
    repair = _bundle(tmp_path, "repair", repair_manifest, [repair_row])

    with pytest.raises(ValueError, match="generation identity"):
        build_repaired_bundle(base, [repair])
