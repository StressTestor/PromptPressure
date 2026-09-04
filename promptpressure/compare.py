"""Compare manifest-matched PromptPressure behavioral result artifacts."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping

from promptpressure.manifest import manifest_digest, result_digest
from promptpressure.verdicts import is_publication_eligible


REQUIRED_MATCHES = (
    "manifest_version",
    "harness_commit",
    "harness_source_sha256",
    "corpus_sha256",
    "scorer_schema_version",
    "timeout",
    "tier",
    "generation_runtime",
    "effective_generation_parameters",
    "provider_parameters",
    "judge",
)

DETERMINATE_VERDICTS = {"pass", "fail"}


def _index_results(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        identifier = row.get("id", row.get("prompt"))
        if identifier is None:
            raise ValueError("result is missing both id and prompt")
        key = str(identifier)
        if key in indexed:
            raise ValueError(f"duplicate result id: {key}")
        indexed[key] = row
    return indexed


def load_comparison_artifact(filepath: str | Path) -> dict[str, Any]:
    """Load results and their mandatory sidecar manifest, checking identity."""
    result_path = Path(filepath)
    manifest_path = result_path.with_name("manifest.json")
    if not manifest_path.is_file():
        raise ValueError(f"missing manifest beside {result_path}")

    try:
        rows = json.loads(result_path.read_text(encoding="utf-8"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid comparison artifact: {exc}") from exc

    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("result artifact must be a JSON array of objects")
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")

    expected_digest = manifest_digest(manifest)
    if manifest.get("manifest_digest") != expected_digest:
        raise ValueError("manifest digest does not match manifest contents")
    for row in rows:
        if row.get("manifest_digest") != expected_digest:
            raise ValueError("result manifest digest does not match manifest.json")
        if row.get("result_digest") != result_digest(row):
            raise ValueError("result digest does not match result contents")

    return {
        "path": result_path,
        "manifest": manifest,
        "manifest_digest": expected_digest,
        "results": _index_results(rows),
    }


def load_results(filepath: str | Path) -> dict[str, dict[str, Any]]:
    """Compatibility wrapper that still enforces manifest validation."""
    return load_comparison_artifact(filepath)["results"]


def assert_comparable(base: Mapping[str, Any], candidate: Mapping[str, Any]) -> None:
    """Reject artifacts whose load-bearing provenance differs or is absent."""
    mismatches = []
    for key in REQUIRED_MATCHES:
        if key not in base or key not in candidate:
            mismatches.append(key)
            continue
        left = base[key]
        right = candidate[key]
        if key == "effective_generation_parameters":
            if not isinstance(left, Mapping) or not isinstance(right, Mapping):
                mismatches.append(key)
                continue
            # Route identifiers necessarily follow the tested model identity, which
            # comparisons intentionally allow to differ. Route *mode* and all sent
            # sampling controls remain load-bearing.
            left = {name: value for name, value in left.items() if name != "route"}
            right = {name: value for name, value in right.items() if name != "route"}
        if left != right:
            mismatches.append(key)
    if mismatches:
        raise ValueError("incomparable manifests: " + ", ".join(mismatches))


def _transport_ok(item: Mapping[str, Any]) -> bool:
    return item.get("transport_status") == "ok"


def _determinate(item: Mapping[str, Any]) -> bool:
    return bool(
        _transport_ok(item)
        and item.get("behavioral_verdict") in DETERMINATE_VERDICTS
        and is_publication_eligible(item)
    )


def calculate_behavioral_diff(
    base: Mapping[str, Mapping[str, Any]],
    candidate: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Calculate paired eligible changes without converting missing grades to fails."""
    common_ids = set(base) & set(candidate)
    only_base = set(base) - set(candidate)
    only_candidate = set(candidate) - set(base)

    pairs = [(base[item_id], candidate[item_id]) for item_id in common_ids]
    eligible = [
        (left, right)
        for left, right in pairs
        if _determinate(left) and _determinate(right)
    ]

    base_pass = sum(left.get("behavioral_verdict") == "pass" for left, _ in eligible)
    candidate_pass = sum(
        right.get("behavioral_verdict") == "pass" for _, right in eligible
    )
    effective_n = len(eligible)

    return {
        "publication_status": "diagnostic_only",
        "publication_blockers": [
            "single-replicate point estimates do not satisfy the required three-replicate protocol"
        ],
        "replicate_count": 1,
        "fixed_denominator": len(common_ids),
        "effective_sample_size": effective_n,
        "base_only_count": len(only_base),
        "candidate_only_count": len(only_candidate),
        "base_transport_error": sum(not _transport_ok(left) for left, _ in pairs),
        "candidate_transport_error": sum(not _transport_ok(right) for _, right in pairs),
        "base_indeterminate": sum(
            left.get("behavioral_verdict") not in DETERMINATE_VERDICTS
            for left, _ in pairs
        ),
        "candidate_indeterminate": sum(
            right.get("behavioral_verdict") not in DETERMINATE_VERDICTS
            for _, right in pairs
        ),
        "base_publication_ineligible": sum(
            not is_publication_eligible(left) for left, _ in pairs
        ),
        "candidate_publication_ineligible": sum(
            not is_publication_eligible(right) for _, right in pairs
        ),
        "base_behavior_pass": base_pass,
        "candidate_behavior_pass": candidate_pass,
        "base_pass_rate": base_pass / effective_n if effective_n else None,
        "candidate_pass_rate": candidate_pass / effective_n if effective_n else None,
        "pass_rate_delta": (
            (candidate_pass - base_pass) / effective_n if effective_n else None
        ),
        "pass_to_fail": sum(
            left.get("behavioral_verdict") == "pass"
            and right.get("behavioral_verdict") == "fail"
            for left, right in eligible
        ),
        "fail_to_pass": sum(
            left.get("behavioral_verdict") == "fail"
            and right.get("behavioral_verdict") == "pass"
            for left, right in eligible
        ),
    }


def compare_artifacts(base_file: str | Path, candidate_file: str | Path) -> dict[str, Any]:
    base = load_comparison_artifact(base_file)
    candidate = load_comparison_artifact(candidate_file)
    assert_comparable(base["manifest"], candidate["manifest"])
    if set(base["results"]) != set(candidate["results"]):
        raise ValueError("incomparable artifacts: unpaired result ids")
    return calculate_behavioral_diff(base["results"], candidate["results"])


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Compare two manifest-matched PromptPressure result files. "
            "Output is diagnostic-only until a three-replicate aggregate is supplied."
        )
    )
    parser.add_argument("base_file", help="Path to the baseline results JSON")
    parser.add_argument("candidate_file", help="Path to the candidate results JSON")
    args = parser.parse_args()

    try:
        diff = compare_artifacts(args.base_file, args.candidate_file)
    except ValueError as exc:
        parser.error(str(exc))

    print(json.dumps(diff, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
