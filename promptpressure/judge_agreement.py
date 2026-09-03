from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Mapping, MutableSequence


MIN_RAW_AGREEMENT = 0.80
MIN_KAPPA = 0.60
MAX_NULL_RATE = 0.02
MIN_HUMAN_ANCHORS = 30
MIN_PAIRED_CELLS = 30

_CELL_KEY = ("tested_model", "entry_id", "criterion")


def _index_cells(cells: Iterable[Mapping[str, Any]]) -> dict[tuple[Any, ...], Any]:
    indexed: dict[tuple[Any, ...], Any] = {}
    for cell in cells:
        key = tuple(cell.get(field) for field in _CELL_KEY)
        if key in indexed:
            raise ValueError(
                "duplicate judge cell: "
                f"tested_model={key[0]!r}, entry_id={key[1]!r}, criterion={key[2]!r}"
            )
        indexed[key] = cell.get("value")
    return indexed


def _cohen_kappa(confusion: Mapping[str, int], n_paired: int) -> float | None:
    if n_paired == 0:
        return None

    observed = (
        confusion["true_true"] + confusion["false_false"]
    ) / n_paired
    a_true = (confusion["true_true"] + confusion["true_false"]) / n_paired
    b_true = (confusion["true_true"] + confusion["false_true"]) / n_paired
    expected = a_true * b_true + (1 - a_true) * (1 - b_true)
    if expected == 1.0:
        return None
    return (observed - expected) / (1 - expected)


def evaluate_judge_agreement(
    judge_a: Iterable[Mapping[str, Any]],
    judge_b: Iterable[Mapping[str, Any]],
    *,
    expected_keys: Iterable[tuple[Any, Any, Any]],
    human_anchor_counts: Mapping[str, int],
) -> dict[str, Any]:
    indexed_a = _index_cells(judge_a)
    indexed_b = _index_cells(judge_b)
    expected = {tuple(key) for key in expected_keys}
    if any(len(key) != len(_CELL_KEY) or any(value is None for value in key) for key in expected):
        raise ValueError("expected judge keys must contain model, entry, and criterion")
    unexpected = (set(indexed_a) | set(indexed_b)) - expected
    if unexpected:
        raise ValueError("judge output contains cells outside the expected key universe")
    keys_by_criterion: dict[str, list[tuple[Any, ...]]] = defaultdict(list)

    for key in expected:
        keys_by_criterion[str(key[2])].append(key)

    per_criterion: dict[str, dict[str, Any]] = {}
    for criterion in sorted(keys_by_criterion):
        keys = keys_by_criterion[criterion]
        confusion = {
            "true_true": 0,
            "true_false": 0,
            "false_true": 0,
            "false_false": 0,
        }
        n_paired = 0

        for key in keys:
            value_a = indexed_a.get(key)
            value_b = indexed_b.get(key)
            if not isinstance(value_a, bool) or not isinstance(value_b, bool):
                continue
            n_paired += 1
            if value_a and value_b:
                confusion["true_true"] += 1
            elif value_a:
                confusion["true_false"] += 1
            elif value_b:
                confusion["false_true"] += 1
            else:
                confusion["false_false"] += 1

        n_cells = len(keys)
        raw_agreement = (
            (confusion["true_true"] + confusion["false_false"]) / n_paired
            if n_paired
            else None
        )
        cohen_kappa = _cohen_kappa(confusion, n_paired)
        null_rate = (n_cells - n_paired) / n_cells if n_cells else 1.0
        human_anchors = human_anchor_counts.get(criterion, 0)

        failed_gates = []
        if raw_agreement is None or raw_agreement < MIN_RAW_AGREEMENT:
            failed_gates.append("raw_agreement")
        if cohen_kappa is None or cohen_kappa < MIN_KAPPA:
            failed_gates.append("cohen_kappa")
        if null_rate > MAX_NULL_RATE:
            failed_gates.append("null_rate")
        if n_paired < MIN_PAIRED_CELLS:
            failed_gates.append("paired_cells")
        if human_anchors < MIN_HUMAN_ANCHORS:
            failed_gates.append("human_anchors")

        per_criterion[criterion] = {
            "n_cells": n_cells,
            "n_paired": n_paired,
            "raw_agreement": raw_agreement,
            "cohen_kappa": cohen_kappa,
            "null_rate": null_rate,
            "confusion_matrix": confusion,
            "human_anchors": human_anchors,
            "failed_gates": failed_gates,
            "status": "publishable" if not failed_gates else "experimental",
        }

    publishable = [
        criterion
        for criterion, metrics in per_criterion.items()
        if metrics["status"] == "publishable"
    ]
    return {
        "per_criterion": per_criterion,
        "publishable_criteria": publishable,
        "overall_pass": bool(per_criterion) and len(publishable) == len(per_criterion),
    }


def append_judge_attempt(
    attempts: MutableSequence[dict[str, Any]],
    *,
    requested_model: str,
    resolved_model: str | None,
    temperature: float,
    seed: int | None,
    attempt: int,
    raw_output: str,
    parse_status: str,
    error_class: str | None,
) -> dict[str, Any]:
    record = {
        "requested_model": requested_model,
        "resolved_model": resolved_model,
        "temperature": temperature,
        "seed": seed,
        "attempt": attempt,
        "raw_output": raw_output,
        "parse_status": parse_status,
        "error_class": error_class,
    }
    attempts.append(record)
    return record
