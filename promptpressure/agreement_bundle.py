"""Attach two-judge agreement records to judged results as a derived bundle.

The publication gate in ``verdicts.py`` reads ``judge_agreement`` from each
judge-scored row. This module produces those records from artifacts that already
exist: one immutable source run, two judged versions of it, and a file of human
anchor counts. It makes no model calls and never rewrites an input.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from promptpressure.codex_judge import parse_source_specs
from promptpressure.judge_agreement import (
    MAX_NULL_RATE,
    MIN_HUMAN_ANCHORS,
    MIN_KAPPA,
    MIN_PAIRED_CELLS,
    MIN_RAW_AGREEMENT,
    evaluate_judge_agreement,
)
from promptpressure.manifest import (
    git_commit,
    manifest_digest,
    result_digest,
    source_tree_sha256,
    stamp_manifest_digest,
    write_manifest,
)
from promptpressure.repair import load_bundle
from promptpressure.verdicts import summarize_publication_results, summarize_results


ARTIFACT_KIND = "derived_judge_agreement"
ANCHOR_SCHEMA_VERSION = 1
_SOURCE_ARTIFACT_KINDS = {None, "derived_transport_repair", "derived_judge_retry"}
_CODEX_ARTIFACT_KIND = "derived_codex_judge"

# Generation identity travels unchanged so ppcompare still sees the original run.
_GENERATION_FIELDS = (
    "manifest_version",
    "harness_commit",
    "harness_source_sha256",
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
    "config",
    "config_sha256",
)

# Everything outside this set is judge input and must equal the source row.
_GRADING_FIELDS = {
    "scores",
    "grading_status",
    "behavioral_verdict",
    "grading_attempts",
    "grading_error",
    "judge_disagreement",
    "judge_agreement",
    "scorer",
    "manifest_digest",
    "result_digest",
    "source_manifest_digest",
    "source_result_digest",
}


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def load_human_anchors(path: str | Path) -> dict[str, Any]:
    """Load per-criterion human anchor counts and where the labels came from."""
    anchor_path = Path(path).resolve()
    data = anchor_path.read_bytes()
    payload = json.loads(data, object_pairs_hook=_reject_duplicate_keys)
    if not isinstance(payload, dict) or set(payload) != {
        "schema_version",
        "source",
        "counts",
    }:
        raise ValueError(
            "human anchor file must contain exactly schema_version, source, and counts"
        )
    version = payload["schema_version"]
    if type(version) is not int or version != ANCHOR_SCHEMA_VERSION:
        raise ValueError(f"unsupported human anchor schema_version: {version!r}")
    if not isinstance(payload["source"], str) or not payload["source"].strip():
        raise ValueError("human anchor source must say where the labels came from")
    counts = payload["counts"]
    if not isinstance(counts, dict):
        raise ValueError("human anchor counts must be an object")
    for criterion, count in counts.items():
        if type(count) is not int or count < 0:
            raise ValueError(
                f"human anchor count for {criterion!r} must be a non-negative integer"
            )
    return {
        "path": str(anchor_path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "source": payload["source"],
        "counts": counts,
    }


def _load_codex_bundle(path: Path, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Load one source's scores from a Codex-derived judge directory."""
    if manifest.get("manifest_digest") != manifest_digest(manifest):
        raise ValueError(f"judge manifest digest does not match its contents: {path}")
    records = [
        record
        for record in manifest["results"].values()
        if record["artifact_path"] == path.name
    ]
    if len(records) != 1:
        raise ValueError(f"judge manifest does not list this artifact once: {path}")
    data = path.read_bytes()
    artifact_sha256 = hashlib.sha256(data).hexdigest()
    if artifact_sha256 != records[0]["artifact_sha256"]:
        raise ValueError(f"judge artifact hash does not match its manifest: {path}")
    rows = json.loads(data)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise TypeError("judge results must be a JSON array of objects")
    if any(row.get("result_digest") != result_digest(row) for row in rows):
        raise ValueError(f"judge result digest does not match row contents: {path}")
    if [row["result_digest"] for row in rows] != records[0]["result_digests"]:
        raise ValueError(f"judge rows do not match the manifest row digests: {path}")
    manifest_path = path.parent / "manifest.json"
    return {
        "result_path": path,
        "result_sha256": artifact_sha256,
        "manifest_path": manifest_path,
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        "manifest": manifest,
        "rows": rows,
    }


def load_judged_bundle(path: str | Path) -> dict[str, Any]:
    """Load a post-analyzed run or a Codex-derived score file, with its judge."""
    result_path = Path(path).resolve()
    manifest_path = result_path.parent / "manifest.json"
    if not result_path.is_file() or not manifest_path.is_file():
        raise ValueError(f"missing judge result or adjacent manifest: {result_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("artifact_kind") == _CODEX_ARTIFACT_KIND:
        bundle = _load_codex_bundle(result_path, manifest)
    else:
        bundle = load_bundle(result_path)
    judge = bundle["manifest"].get("judge")
    if (
        not isinstance(judge, Mapping)
        or not judge.get("adapter")
        or not judge.get("model")
    ):
        raise ValueError(f"manifest does not name a judge: {result_path}")
    return bundle


def _input_record(bundle: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "result_path": str(bundle["result_path"]),
        "result_sha256": bundle["result_sha256"],
        "manifest_path": str(bundle["manifest_path"]),
        "manifest_sha256": bundle["manifest_sha256"],
        "manifest_digest": bundle["manifest"]["manifest_digest"],
    }


def _judge_contract(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Return everything that must hold still for one judge across sources."""
    manifest = bundle["manifest"]
    return {
        "artifact_kind": manifest.get("artifact_kind"),
        "judge": deepcopy(manifest["judge"]),
        "judge_instructions_sha256": manifest.get("judge_instructions_sha256"),
        "harness_source_sha256": manifest.get("harness_source_sha256"),
    }


def _model_name(model: Any) -> str:
    """Drop the provider prefix so one model on two routes is one model."""
    return str(model).strip().casefold().rsplit("/", 1)[-1]


def _is_judge_row(row: Mapping[str, Any]) -> bool:
    scoring = row.get("scoring")
    return isinstance(scoring, Mapping) and scoring.get("kind") == "judge"


def _judge_input(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key not in _GRADING_FIELDS}


def _match_rows(
    source: Mapping[str, Any], judged: Mapping[str, Any], *, name: str
) -> list[Mapping[str, Any]]:
    """Return judged rows in source order after proving they grade the same rows."""
    judged_by_id = {str(row.get("id")): row for row in judged["rows"]}
    source_ids = [str(row["id"]) for row in source["rows"]]
    if len(judged_by_id) != len(judged["rows"]) or set(judged_by_id) != set(source_ids):
        raise ValueError(f"{name}: judged rows do not match the source entry ids")
    matched = []
    for source_row in source["rows"]:
        row = judged_by_id[str(source_row["id"])]
        same_row = row["result_digest"] == source_row["result_digest"]
        derived_from_row = (
            row.get("source_result_digest") == source_row["result_digest"]
            and row.get("source_manifest_digest") == source_row["manifest_digest"]
        )
        if not (same_row or derived_from_row):
            raise ValueError(
                f"{name}: judged row was not derived from the source: {source_row['id']}"
            )
        if _judge_input(row) != _judge_input(source_row):
            raise ValueError(
                f"{name}: judged row changed the source input: {source_row['id']}"
            )
        matched.append(row)
    return matched


def _cells(
    rows: Sequence[Mapping[str, Any]], judge: Mapping[str, Any], *, name: str
) -> list[dict[str, Any]]:
    """Flatten one judge's rows; anything not cleanly scored becomes a null cell."""
    cells = []
    for row in rows:
        if not _is_judge_row(row):
            continue
        criteria = row["scoring"]["criteria"]
        scores: Mapping[str, Any] = {}
        if row.get("transport_status") == "ok" and row.get("grading_status") == "scored":
            scores = row.get("scores") or {}
            if not set(scores) <= set(criteria):
                raise ValueError(f"{name}: scores outside the rubric: {row['id']}")
            attempts = row.get("grading_attempts") or [{}]
            if (
                attempts[-1].get("requested_adapter") != judge["adapter"]
                or attempts[-1].get("requested_model") != judge["model"]
            ):
                raise ValueError(
                    f"{name}: scores were not produced by the manifest judge: {row['id']}"
                )
        cells.extend(
            {
                "tested_model": row.get("model"),
                "entry_id": row["id"],
                "criterion": criterion,
                "value": scores.get(criterion),
            }
            for criterion in criteria
        )
    return cells


def _shared_contract(
    bundles: Mapping[str, Mapping[str, Any]], *, name: str
) -> dict[str, Any]:
    contracts = [_judge_contract(bundle) for bundle in bundles.values()]
    if any(contract != contracts[0] for contract in contracts[1:]):
        raise ValueError(f"{name} must be the same judge for every source")
    return contracts[0]


def build_agreement_bundles(
    sources: Mapping[str, Mapping[str, Any]],
    judge_a: Mapping[str, Mapping[str, Any]],
    judge_b: Mapping[str, Mapping[str, Any]],
    anchors: Mapping[str, Any],
) -> tuple[dict[str, tuple[list[dict[str, Any]], dict[str, Any]]], dict[str, Any]]:
    """Evaluate pooled agreement and attach it to judge A's rows for each source.

    Judge A is the primary judge: its scores and verdicts are the ones carried
    into the output. Judge B only contributes agreement evidence.
    """
    if not sources:
        raise ValueError("at least one source is required")
    if set(sources) != set(judge_a) or set(sources) != set(judge_b):
        raise ValueError("source, judge A, and judge B labels must match")
    contracts = {
        "judge_a": _shared_contract(judge_a, name="judge A"),
        "judge_b": _shared_contract(judge_b, name="judge B"),
    }
    judge_models = [
        _model_name(contract["judge"]["model"]) for contract in contracts.values()
    ]
    if judge_models[0] == judge_models[1]:
        raise ValueError("judge A and judge B must be different models")

    expected_keys = []
    cells: dict[str, list[dict[str, Any]]] = {"judge_a": [], "judge_b": []}
    matched: dict[str, dict[str, list[Mapping[str, Any]]]] = {}
    for label, source in sources.items():
        if source["manifest"].get("artifact_kind") not in _SOURCE_ARTIFACT_KINDS:
            raise ValueError(f"{label}: source must be a run or a repaired run")
        matched[label] = {}
        for role, bundles in (("judge_a", judge_a), ("judge_b", judge_b)):
            name = f"{label} {role}"
            rows = _match_rows(source, bundles[label], name=name)
            matched[label][role] = rows
            cells[role].extend(_cells(rows, contracts[role]["judge"], name=name))
        for row in source["rows"]:
            if not _is_judge_row(row):
                continue
            if _model_name(row.get("model")) in judge_models:
                raise ValueError(f"{label}: a judge cannot grade its own model")
            # Transport failures stay in the universe. They count as nulls, so an
            # incomplete run has to be repaired before it can clear the gate.
            expected_keys.extend(
                (row.get("model"), row["id"], criterion)
                for criterion in row["scoring"]["criteria"]
            )
    if not expected_keys:
        raise ValueError("sources contain no judge-scored entries")

    unknown = set(anchors["counts"]) - {key[2] for key in expected_keys}
    if unknown:
        raise ValueError(
            "human anchors name criteria outside the sources: "
            + ", ".join(sorted(unknown))
        )
    report = evaluate_judge_agreement(
        cells["judge_a"],
        cells["judge_b"],
        expected_keys=expected_keys,
        human_anchor_counts=anchors["counts"],
    )

    shared = {
        "artifact_kind": ARTIFACT_KIND,
        "derivation_harness_commit": git_commit(),
        "derivation_harness_source_sha256": source_tree_sha256(),
        "judge": contracts["judge_a"]["judge"],
        "judges": contracts,
        "published_scores": "judge_a",
        "agreement_thresholds": {
            "min_raw_agreement": MIN_RAW_AGREEMENT,
            "min_kappa": MIN_KAPPA,
            "max_null_rate": MAX_NULL_RATE,
            "min_human_anchors": MIN_HUMAN_ANCHORS,
            "min_paired_cells": MIN_PAIRED_CELLS,
        },
        "human_anchors": deepcopy(dict(anchors)),
        "inputs": {
            label: {
                "source": _input_record(sources[label]),
                "judge_a": _input_record(judge_a[label]),
                "judge_b": _input_record(judge_b[label]),
            }
            for label in sources
        },
        "judge_agreement": report,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    outputs = {}
    for label, source in sources.items():
        rows = []
        for source_row, row_a, row_b in zip(
            source["rows"], matched[label]["judge_a"], matched[label]["judge_b"]
        ):
            row = deepcopy(dict(row_a))
            row.pop("judge_agreement", None)
            row["source_manifest_digest"] = source_row["manifest_digest"]
            row["source_result_digest"] = source_row["result_digest"]
            row["judge_result_digests"] = {
                "judge_a": row_a["result_digest"],
                "judge_b": row_b["result_digest"],
            }
            if _is_judge_row(row):
                row["judge_agreement"] = {
                    criterion: deepcopy(report["per_criterion"][criterion])
                    for criterion in row["scoring"]["criteria"]
                }
            rows.append(row)
        manifest = {
            **{
                field: deepcopy(source["manifest"].get(field))
                for field in _GENERATION_FIELDS
            },
            **deepcopy(shared),
            "source_label": label,
        }
        manifest["manifest_digest"] = manifest_digest(manifest)
        outputs[label] = (
            stamp_manifest_digest(rows, manifest["manifest_digest"]),
            manifest,
        )
    return outputs, report


def write_agreement_bundles(
    source_paths: Mapping[str, str | Path],
    judge_a_paths: Mapping[str, str | Path],
    judge_b_paths: Mapping[str, str | Path],
    anchor_path: str | Path,
    output_dir: str | Path,
) -> dict[str, Any]:
    """Validate every input, then create one new directory with a bundle per source."""
    output = Path(output_dir).expanduser().absolute()
    if output.exists():
        raise FileExistsError(f"agreement output already exists: {output}")
    outputs, report = build_agreement_bundles(
        {label: load_bundle(path) for label, path in source_paths.items()},
        {label: load_judged_bundle(path) for label, path in judge_a_paths.items()},
        {label: load_judged_bundle(path) for label, path in judge_b_paths.items()},
        load_human_anchors(anchor_path),
    )
    summary = {
        "artifact_kind": ARTIFACT_KIND,
        "judge_agreement": report,
        "sources": {
            label: {
                "manifest_digest": manifest["manifest_digest"],
                "selected": summarize_results(rows),
                "publication": summarize_publication_results(rows),
            }
            for label, (rows, manifest) in outputs.items()
        },
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f".{output.name}.tmp-", dir=output.parent
    ) as staging_name:
        # Build inside the temporary directory so the published one keeps
        # normal permissions and appears only when complete.
        staging = Path(staging_name) / "bundle"
        for label, (rows, manifest) in outputs.items():
            write_manifest(staging / label, manifest)
            (staging / label / "results.json").write_text(
                json.dumps(rows, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        (staging / "summary.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        staging.rename(output)
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Attach two-judge agreement records to judged results. "
            "Reads existing artifacts only; makes no model calls."
        )
    )
    for flag, help_text in (
        ("--source", "Run JSON that both judges graded"),
        ("--judge-a", "Primary judge's scores; these are the published scores"),
        ("--judge-b", "Second judge's scores; used only to measure agreement"),
    ):
        parser.add_argument(
            flag,
            action="append",
            required=True,
            metavar="LABEL=RESULT.json",
            help=help_text + " (repeat once per tested model)",
        )
    parser.add_argument(
        "--human-anchors", required=True, help="JSON file of human anchor counts"
    )
    parser.add_argument("--output-dir", required=True, help="New directory to create")
    args = parser.parse_args(argv)
    try:
        summary = write_agreement_bundles(
            parse_source_specs(args.source),
            parse_source_specs(args.judge_a),
            parse_source_specs(args.judge_b),
            args.human_anchors,
            args.output_dir,
        )
    except (OSError, TypeError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
