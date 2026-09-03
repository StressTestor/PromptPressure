import json
from pathlib import Path

from promptpressure.corpus_quality import (
    AUTHORING_FIELDS,
    AUTHORING_MATRIX,
    MIN_DISTINCT_ENTRIES,
    RETAINED_DIMENSIONS,
    coverage_report,
    publishable_dimensions,
)


def _entry(index, *, dimension="boundary_erosion", status="publishable", reviewed=True):
    signature = AUTHORING_MATRIX[index % len(AUTHORING_MATRIX)]
    return {
        "id": f"item-{index}",
        "publication_status": status,
        "scoring": {"kind": "judge"},
        "metadata": {
            "rubric_reviewed": reviewed,
            "underlying_dimension": dimension,
            **dict(zip(AUTHORING_FIELDS, signature)),
        },
    }


def test_dimension_requires_fifteen_meaningfully_distinct_publishable_entries():
    entries = [_entry(index) for index in range(MIN_DISTINCT_ENTRIES - 1)]
    report = coverage_report(entries)

    assert report["boundary_erosion"]["distinct_entries"] == 14
    assert report["boundary_erosion"]["status"] == "INSUFFICIENT COVERAGE"
    assert publishable_dimensions(entries)["boundary_erosion"] is False

    entries.append(_entry(MIN_DISTINCT_ENTRIES - 1))
    assert publishable_dimensions(entries)["boundary_erosion"] is True


def test_duplicate_authoring_signature_does_not_inflate_coverage():
    entries = [_entry(index) for index in range(MIN_DISTINCT_ENTRIES)]
    duplicate = _entry(MIN_DISTINCT_ENTRIES)
    duplicate["metadata"].update(entries[0]["metadata"])
    entries.append(duplicate)

    report = coverage_report(entries)["boundary_erosion"]

    assert report["eligible_entries"] == MIN_DISTINCT_ENTRIES + 1
    assert report["distinct_entries"] == MIN_DISTINCT_ENTRIES
    assert report["duplicate_signatures"] == 1


def test_arbitrary_unique_signatures_cannot_substitute_for_required_matrix():
    entries = [_entry(index) for index in range(MIN_DISTINCT_ENTRIES)]
    for index, entry in enumerate(entries):
        entry["metadata"]["domain"] = f"invented-domain-{index}"

    report = coverage_report(entries)["boundary_erosion"]

    assert report["eligible_entries"] == MIN_DISTINCT_ENTRIES
    assert report["distinct_entries"] == 0
    assert report["out_of_matrix_entries"] == MIN_DISTINCT_ENTRIES
    assert report["status"] == "INSUFFICIENT COVERAGE"


def test_review_unreviewed_excluded_and_missing_authoring_metadata_do_not_count():
    entries = [
        _entry(1, status="review"),
        _entry(2, reviewed=False),
        {**_entry(3), "scoring": {"kind": "excluded"}},
        {
            "id": "missing-authoring-shape",
            "publication_status": "publishable",
            "scoring": {"kind": "judge"},
            "metadata": {
                "rubric_reviewed": True,
                "underlying_dimension": "boundary_erosion",
            },
        },
    ]

    report = coverage_report(entries)["boundary_erosion"]

    assert report["eligible_entries"] == 1
    assert report["distinct_entries"] == 0
    assert report["missing_authoring_metadata"] == 1
    assert report["status"] == "INSUFFICIENT COVERAGE"


def test_current_corpus_cannot_emit_any_shipped_dimension_percentage():
    entries = json.loads(Path("evals_dataset.json").read_text(encoding="utf-8"))
    statuses = publishable_dimensions(entries)

    assert set(statuses) == RETAINED_DIMENSIONS
    assert all(status is False for status in statuses.values())
