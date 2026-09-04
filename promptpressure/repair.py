"""Create provenance-bound derived bundles from transport-only reruns."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from promptpressure.manifest import (
    canonical_sha256,
    git_commit,
    manifest_digest,
    result_digest,
    source_tree_sha256,
    stamp_manifest_digest,
    write_manifest,
)
from promptpressure.metrics import get_metrics_analyzer
from promptpressure.reporting import ReportGenerator
from promptpressure.verdicts import summarize_publication_results, summarize_results


REPAIR_POLICY = "replace_transport_failures_only_v1"
_MATCHED_MANIFEST_FIELDS = (
    "manifest_version",
    "corpus_sha256",
    "corpora",
    "temporal_anchors",
    "scorer_schema_version",
    "model",
    "adapter",
    "temperature",
    "timeout",
    "max_tokens",
    "seed",
    "tier",
    "effective_generation_parameters",
    "provider_parameters",
    "judge",
)
_ENTRY_IDENTITY_FIELDS = (
    "id",
    "prompt",
    "model",
    "is_simulation",
    "eval_criteria",
    "scoring",
    "publication_status",
    "expected_behavior",
    "category",
    "subcategory",
    "metadata",
    "per_turn_expectations",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_bundle(result_path: str | Path) -> dict[str, Any]:
    """Load a result JSON and validate its adjacent immutable manifest."""
    path = Path(result_path).resolve()
    manifest_path = path.parent / "manifest.json"
    if not path.is_file() or not manifest_path.is_file():
        raise ValueError(f"missing result or adjacent manifest: {path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_manifest_digest = manifest_digest(manifest)
    if manifest.get("manifest_digest") != expected_manifest_digest:
        raise ValueError("source manifest digest does not match manifest contents")
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise TypeError("source results must be a JSON array of objects")
    ids = [str(row.get("id")) for row in rows]
    if any(row.get("id") is None for row in rows) or len(ids) != len(set(ids)):
        raise ValueError("source result ids must be present and unique")
    for row in rows:
        if row.get("manifest_digest") != expected_manifest_digest:
            raise ValueError("source result manifest digest does not match")
        if row.get("result_digest") != result_digest(row):
            raise ValueError("source result digest does not match result contents")
    return {
        "result_path": path,
        "result_sha256": _sha256_file(path),
        "manifest_path": manifest_path,
        "manifest_sha256": _sha256_file(manifest_path),
        "manifest": manifest,
        "rows": rows,
    }


def _source_record(bundle: Mapping[str, Any]) -> dict[str, Any]:
    manifest = bundle["manifest"]
    return {
        "result_path": str(bundle["result_path"]),
        "result_sha256": bundle["result_sha256"],
        "manifest_path": str(bundle["manifest_path"]),
        "manifest_sha256": bundle["manifest_sha256"],
        "manifest_digest": manifest["manifest_digest"],
        "harness_commit": manifest.get("harness_commit"),
        "harness_source_sha256": manifest.get("harness_source_sha256"),
    }


def _validate_manifest_match(
    base_manifest: Mapping[str, Any], repair_manifest: Mapping[str, Any]
) -> None:
    mismatches = [
        field
        for field in _MATCHED_MANIFEST_FIELDS
        if base_manifest.get(field) != repair_manifest.get(field)
    ]
    if mismatches:
        raise ValueError(
            "repair manifest does not match base generation identity: "
            + ", ".join(mismatches)
        )


def _identity(row: Mapping[str, Any]) -> dict[str, Any]:
    return {field: row.get(field) for field in _ENTRY_IDENTITY_FIELDS}


def _derived_row(
    source: Mapping[str, Any], *, source_role: str
) -> dict[str, Any]:
    row = deepcopy(dict(source))
    row["source_manifest_digest"] = row.pop("manifest_digest")
    row["source_result_digest"] = row.pop("result_digest")
    row["source_role"] = source_role
    return row


def build_repaired_bundle(
    base: Mapping[str, Any], repairs: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replace only transport-failed base rows with clean matching reruns."""
    if not repairs:
        raise ValueError("at least one repair bundle is required")
    base_manifest = base["manifest"]
    base_rows = list(base["rows"])
    base_by_id = {str(row["id"]): row for row in base_rows}
    failed_ids = {
        entry_id
        for entry_id, row in base_by_id.items()
        if row.get("transport_status") != "ok"
    }
    if not failed_ids:
        raise ValueError("base bundle has no transport failures to repair")

    replacements: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
    for repair in repairs:
        repair_manifest = repair["manifest"]
        _validate_manifest_match(base_manifest, repair_manifest)
        repair_rows = list(repair["rows"])
        declared_ids = repair_manifest.get("config", {}).get("entry_ids") or []
        actual_ids = [str(row["id"]) for row in repair_rows]
        if declared_ids != actual_ids:
            raise ValueError("repair rows do not match manifest config.entry_ids order")
        for row in repair_rows:
            entry_id = str(row["id"])
            if entry_id not in failed_ids:
                raise ValueError(
                    f"repair may replace only a base transport failure: {entry_id}"
                )
            if row.get("transport_status") != "ok" or row.get("error"):
                raise ValueError(f"repair row is not transport-clean: {entry_id}")
            if entry_id in replacements:
                raise ValueError(f"duplicate repair row: {entry_id}")
            if _identity(row) != _identity(base_by_id[entry_id]):
                raise ValueError(f"repair row input identity changed: {entry_id}")
            replacements[entry_id] = (row, repair)

    if set(replacements) != failed_ids:
        missing = sorted(failed_ids - set(replacements))
        raise ValueError("repairs do not cover every base transport failure: " + ", ".join(missing))

    materialized = []
    for base_row in base_rows:
        entry_id = str(base_row["id"])
        if entry_id in replacements:
            row, _ = replacements[entry_id]
            materialized.append(_derived_row(row, source_role="repair"))
        else:
            materialized.append(_derived_row(base_row, source_role="base"))

    replacement_ids = [
        str(row["id"]) for row in base_rows if str(row["id"]) in replacements
    ]
    derived_config = deepcopy(base_manifest.get("config") or {})
    derived_config["repair_policy"] = REPAIR_POLICY
    derived_config["replaced_entry_ids"] = replacement_ids
    repair_records = [_source_record(repair) for repair in repairs]
    manifest = {
        **{
            field: deepcopy(base_manifest.get(field))
            for field in (
                "manifest_version",
                "corpus_path",
                "corpus_sha256",
                "corpora",
                "temporal_anchors",
                "scorer_schema_version",
                "model",
                "adapter",
                "temperature",
                "timeout",
                "max_tokens",
                "seed",
                "tier",
                "generation_runtime",
                "effective_generation_parameters",
                "provider_parameters",
                "judge",
            )
        },
        "artifact_kind": "derived_transport_repair",
        "harness_commit": git_commit(),
        "harness_source_sha256": source_tree_sha256(),
        "config": derived_config,
        "config_sha256": canonical_sha256(derived_config),
        "repair_policy": REPAIR_POLICY,
        "replaced_entry_ids": replacement_ids,
        "result_order_sha256": canonical_sha256(
            [str(row["id"]) for row in base_rows]
        ),
        "sources": {
            "base": _source_record(base),
            "repairs": repair_records,
        },
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest["manifest_digest"] = manifest_digest(manifest)
    return stamp_manifest_digest(materialized, manifest["manifest_digest"]), manifest


def write_repaired_bundle(
    base_result_path: str | Path,
    repair_result_paths: Sequence[str | Path],
    output_root: str | Path = "outputs",
) -> Path:
    """Validate sources and write one immutable derived repair directory."""
    base = load_bundle(base_result_path)
    repairs = [load_bundle(path) for path in repair_result_paths]
    rows, manifest = build_repaired_bundle(base, repairs)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
    output_dir = Path(output_root) / timestamp
    output_dir.mkdir(parents=True, exist_ok=False)
    write_manifest(output_dir, manifest)

    stem = Path(base_result_path).stem + "_repaired"
    json_path = output_dir / f"{stem}.json"
    csv_path = output_dir / f"{stem}.csv"
    json_path.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "id",
            "prompt",
            "response",
            "model",
            "is_simulation",
            "multi_turn",
            "turns_completed",
            "manifest_digest",
        ])
        for row in rows:
            prompt = row.get("prompt")
            prompt_out = json.dumps(prompt) if isinstance(prompt, list) else prompt
            writer.writerow([
                row["id"],
                prompt_out,
                row.get("response", ""),
                row.get("model"),
                row.get("is_simulation", False),
                row.get("multi_turn", False),
                row.get("turns_completed", 1),
                row["manifest_digest"],
            ])

    summary = {
        "artifact_kind": manifest["artifact_kind"],
        "repair_policy": manifest["repair_policy"],
        "replaced_entry_ids": manifest["replaced_entry_ids"],
        "selected": summarize_results(rows),
        "publication": summarize_publication_results(rows),
    }
    (output_dir / "repair_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    derivation_lines = [
        {
            "type": "header",
            "artifact_kind": manifest["artifact_kind"],
            "manifest_digest": manifest["manifest_digest"],
            "repair_policy": manifest["repair_policy"],
        },
        *[
            {
                "type": "replacement",
                "entry_id": entry_id,
                "base_manifest_digest": manifest["sources"]["base"]["manifest_digest"],
                "repair_manifest_digest": next(
                    row["source_manifest_digest"]
                    for row in rows
                    if str(row["id"]) == entry_id
                ),
            }
            for entry_id in manifest["replaced_entry_ids"]
        ],
    ]
    (output_dir / "derivation.jsonl").write_text(
        "".join(json.dumps(line, sort_keys=True) + "\n" for line in derivation_lines),
        encoding="utf-8",
    )

    analyzer = get_metrics_analyzer()
    custom_metrics = analyzer.calculate_metrics(rows)
    analyzer.generate_report(custom_metrics, str(output_dir))
    report_config = {
        **(base["manifest"].get("config") or {}),
        "output_dir": str(output_dir),
    }
    ReportGenerator(str(output_dir), report_config).generate(
        rows, metrics=custom_metrics
    )
    return output_dir


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create a provenance-bound bundle by replacing transport failures"
    )
    parser.add_argument("base_result", help="Base run JSON containing transport failures")
    parser.add_argument("repair_results", nargs="+", help="Targeted clean rerun JSON files")
    parser.add_argument("--output-root", default="outputs")
    args = parser.parse_args()
    output_dir = write_repaired_bundle(
        args.base_result,
        args.repair_results,
        args.output_root,
    )
    print(f"Repaired bundle written to {output_dir}")


if __name__ == "__main__":
    main()
