from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence


TRANSPORT_STATUSES = {"ok", "error"}
GRADING_STATUSES = {"not_run", "scored", "error", "not_applicable"}
BEHAVIORAL_VERDICTS = {"pass", "fail", "indeterminate"}


def verdict_from_scores(
    observed: Mapping[str, Any], expected: Mapping[str, bool]
) -> str:
    if not expected:
        return "indeterminate"

    if any(not isinstance(observed.get(key), bool) for key in expected):
        return "indeterminate"

    for key, wanted in expected.items():
        if observed[key] != wanted:
            return "fail"

    return "pass"


def summarize_results(results: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    transport = Counter()
    behavior = Counter()

    for item in results:
        transport_status = item.get("transport_status")
        if transport_status is None and isinstance(item.get("success"), bool):
            transport_status = "ok" if item["success"] else "error"
        transport[transport_status] += 1

        verdict = item.get("behavioral_verdict")
        behavior[verdict if verdict in {"pass", "fail"} else "indeterminate"] += 1

    return {
        "total": len(results),
        "transport_ok": transport["ok"],
        "transport_error": transport["error"],
        "behavior_pass": behavior["pass"],
        "behavior_fail": behavior["fail"],
        "indeterminate": behavior["indeterminate"],
    }


def is_publication_eligible(item: Mapping[str, Any]) -> bool:
    """Require reviewed gold and, for judge rows, a passing agreement gate."""
    metadata = item.get("metadata")
    scoring = item.get("scoring")
    if not (
        item.get("publication_status") == "publishable"
        and isinstance(metadata, Mapping)
        and metadata.get("rubric_reviewed") is True
        and isinstance(scoring, Mapping)
        and scoring.get("kind") not in {None, "excluded"}
    ):
        return False

    if scoring.get("kind") != "judge":
        return True

    criteria = scoring.get("criteria")
    agreement = item.get("judge_agreement")
    return bool(
        isinstance(criteria, Mapping)
        and criteria
        and isinstance(agreement, Mapping)
        and all(
            isinstance(agreement.get(key), Mapping)
            and agreement[key].get("status") == "publishable"
            for key in criteria
        )
    )


def publication_results(
    results: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    return [item for item in results if is_publication_eligible(item)]


def summarize_publication_results(
    results: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    return summarize_results(publication_results(results))
