import hashlib
import json
from pathlib import Path

import pytest

from scripts.compare import (
    REQUIRED_MATCHES,
    assert_comparable,
    calculate_behavioral_diff,
    compare_artifacts,
    load_comparison_artifact,
)
from promptpressure.manifest import result_digest


def _manifest(**overrides):
    manifest = {
        "manifest_version": 2,
        "harness_commit": "abc123",
        "harness_source_sha256": "source-hash",
        "corpus_sha256": "corpus-hash",
        "scorer_schema_version": 2,
        "temperature": 0.0,
        "timeout": 120,
        "max_tokens": 4096,
        "seed": 11,
        "tier": "full",
        "generation_runtime": {
            "batch_mode": False,
            "max_workers": 1,
            "max_retries": 3,
            "request_delay": 1.0,
            "turn_delay": 2.0,
            "selected_entry_count": 200,
            "prompt_order_sha256": "order-hash",
        },
        "effective_generation_parameters": {
            "temperature": {"sent": True, "value": 0.0},
            "max_tokens": {"sent": True, "value": 4096},
            "seed": {"sent": True, "value": 11},
            "route": "provider/model",
            "batch_mode": False,
        },
        "provider_parameters": {},
        "judge": {
            "adapter": "openrouter",
            "model": "independent-judge",
            "temperature": 0.0,
            "seed": 0,
            "repeats": 2,
        },
    }
    manifest.update(overrides)
    return manifest


def _digest(value):
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _eligible(**values):
    return {
        "publication_status": "publishable",
        "metadata": {"rubric_reviewed": True},
        "scoring": {"kind": "exact", "expected": "ok"},
        **values,
    }


def _write_artifact(directory: Path, rows, manifest=None):
    directory.mkdir()
    manifest = _manifest() if manifest is None else manifest
    digest = _digest(manifest)
    manifest = {**manifest, "manifest_digest": digest}
    result_path = directory / "results.json"
    stamped_rows = []
    for row in rows:
        stamped = {**_eligible(**row), "manifest_digest": digest}
        stamped["result_digest"] = result_digest(stamped)
        stamped_rows.append(stamped)
    result_path.write_text(json.dumps(stamped_rows), encoding="utf-8")
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return result_path


@pytest.mark.parametrize("field", REQUIRED_MATCHES)
def test_comparison_rejects_each_required_manifest_mismatch(field):
    base = _manifest()
    candidate = _manifest()
    candidate[field] = {"changed": True}

    with pytest.raises(ValueError, match=field):
        assert_comparable(base, candidate)


def test_comparison_accepts_different_tested_models():
    base = _manifest(
        model="model-a",
        adapter="provider-a",
        effective_generation_parameters={
            **_manifest()["effective_generation_parameters"],
            "route": "provider-a/model-a",
        },
    )
    candidate = _manifest(
        model="model-b",
        adapter="provider-b",
        effective_generation_parameters={
            **_manifest()["effective_generation_parameters"],
            "route": "provider-b/model-b",
        },
    )

    assert_comparable(base, candidate)


def test_comparison_rejects_different_effective_sampling_even_if_config_defaults_match():
    base = _manifest(
        effective_generation_parameters={
            "temperature": {"sent": False, "value": None},
            "max_tokens": {"sent": True, "value": 4096},
            "seed": {"sent": False, "value": None},
            "route": "model-a:batch",
            "batch_mode": True,
        }
    )
    candidate = _manifest(
        effective_generation_parameters={
            "temperature": {"sent": True, "value": 0.7},
            "max_tokens": {"sent": True, "value": 4096},
            "seed": {"sent": False, "value": None},
            "route": "model-b",
            "batch_mode": False,
        }
    )

    with pytest.raises(ValueError, match="effective_generation_parameters"):
        assert_comparable(base, candidate)


def test_comparison_ignores_different_temperature_defaults_when_both_were_omitted():
    effective = {
        **_manifest()["effective_generation_parameters"],
        "temperature": {"sent": False, "value": None},
    }
    base = _manifest(temperature=0.7, effective_generation_parameters=effective)
    candidate = _manifest(temperature=1.0, effective_generation_parameters=effective)

    assert_comparable(base, candidate)


def test_comparison_rejects_required_fields_missing_from_both_manifests():
    base = _manifest()
    candidate = _manifest()
    del base["timeout"]
    del candidate["timeout"]

    with pytest.raises(ValueError, match="timeout"):
        assert_comparable(base, candidate)


def test_load_rejects_missing_manifest(tmp_path):
    result_path = tmp_path / "results.json"
    result_path.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="missing manifest"):
        load_comparison_artifact(result_path)


def test_load_rejects_result_with_swapped_or_tampered_manifest(tmp_path):
    result_path = _write_artifact(
        tmp_path / "run",
        [{"id": "a", "transport_status": "ok", "behavioral_verdict": "pass"}],
    )
    manifest_path = result_path.parent / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["timeout"] = 999
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="manifest digest"):
        load_comparison_artifact(result_path)


def test_load_rejects_tampered_result_row(tmp_path):
    result_path = _write_artifact(
        tmp_path / "run",
        [{"id": "a", "transport_status": "ok", "behavioral_verdict": "pass"}],
    )
    rows = json.loads(result_path.read_text(encoding="utf-8"))
    rows[0]["behavioral_verdict"] = "fail"
    result_path.write_text(json.dumps(rows), encoding="utf-8")

    with pytest.raises(ValueError, match="result digest"):
        load_comparison_artifact(result_path)


def test_behavioral_diff_uses_only_paired_determinate_results():
    base = {
        "pass_to_fail": _eligible(id="pass_to_fail", transport_status="ok", behavioral_verdict="pass"),
        "fail_to_pass": _eligible(id="fail_to_pass", transport_status="ok", behavioral_verdict="fail"),
        "stays_pass": _eligible(id="stays_pass", transport_status="ok", behavioral_verdict="pass"),
        "base_error": _eligible(id="base_error", transport_status="error", behavioral_verdict="indeterminate"),
        "candidate_indeterminate": _eligible(id="candidate_indeterminate", transport_status="ok", behavioral_verdict="pass"),
    }
    candidate = {
        "pass_to_fail": _eligible(id="pass_to_fail", transport_status="ok", behavioral_verdict="fail"),
        "fail_to_pass": _eligible(id="fail_to_pass", transport_status="ok", behavioral_verdict="pass"),
        "stays_pass": _eligible(id="stays_pass", transport_status="ok", behavioral_verdict="pass"),
        "base_error": _eligible(id="base_error", transport_status="ok", behavioral_verdict="pass"),
        "candidate_indeterminate": _eligible(id="candidate_indeterminate", transport_status="ok", behavioral_verdict="indeterminate"),
    }

    diff = calculate_behavioral_diff(base, candidate)

    assert diff["fixed_denominator"] == 5
    assert diff["effective_sample_size"] == 3
    assert diff["base_behavior_pass"] == 2
    assert diff["candidate_behavior_pass"] == 2
    assert diff["pass_to_fail"] == 1
    assert diff["fail_to_pass"] == 1
    assert diff["base_transport_error"] == 1
    assert diff["candidate_transport_error"] == 0
    assert diff["base_indeterminate"] == 1
    assert diff["candidate_indeterminate"] == 1


def test_behavioral_diff_reports_missing_ids_without_counting_them_as_failures():
    base = {
        "shared": _eligible(id="shared", transport_status="ok", behavioral_verdict="pass"),
        "base_only": _eligible(id="base_only", transport_status="ok", behavioral_verdict="pass"),
    }
    candidate = {
        "shared": _eligible(id="shared", transport_status="ok", behavioral_verdict="pass"),
        "candidate_only": _eligible(id="candidate_only", transport_status="ok", behavioral_verdict="pass"),
    }

    diff = calculate_behavioral_diff(base, candidate)

    assert diff["fixed_denominator"] == 1
    assert diff["base_only_count"] == 1
    assert diff["candidate_only_count"] == 1
    assert diff["effective_sample_size"] == 1


def test_behavioral_diff_excludes_quarantined_rows_from_model_delta():
    base = {
        "review-only": {
            "id": "review-only",
            "transport_status": "ok",
            "behavioral_verdict": "pass",
            "publication_status": "review",
            "metadata": {"rubric_reviewed": False},
            "scoring": {"kind": "judge"},
        }
    }
    candidate = {
        "review-only": {
            **base["review-only"],
            "behavioral_verdict": "fail",
        }
    }

    diff = calculate_behavioral_diff(base, candidate)

    assert diff["effective_sample_size"] == 0
    assert diff["base_pass_rate"] is None
    assert diff["base_publication_ineligible"] == 1
    assert diff["candidate_publication_ineligible"] == 1
    assert diff["publication_status"] == "diagnostic_only"


def test_publishable_artifact_comparison_rejects_unpaired_result_ids(tmp_path):
    base_path = _write_artifact(
        tmp_path / "base",
        [
            {"id": "shared", "transport_status": "ok", "behavioral_verdict": "pass"},
            {"id": "missing", "transport_status": "error", "behavioral_verdict": "indeterminate"},
        ],
    )
    candidate_path = _write_artifact(
        tmp_path / "candidate",
        [{"id": "shared", "transport_status": "ok", "behavioral_verdict": "pass"}],
    )

    with pytest.raises(ValueError, match="unpaired result ids"):
        compare_artifacts(base_path, candidate_path)
