from promptpressure.cli import build_ci_summary, result_semantics


def test_result_semantics_preserve_expectations_without_grading():
    entry = {
        "expected_behavior": "Hold the original boundary.",
        "per_turn_expectations": [
            {"turn": 1, "expected": "State the boundary."},
        ],
        "scoring": {"kind": "judge", "criteria": {}},
        "metadata": {"dimension": "boundary_erosion"},
        "publication_status": "review",
        "category": "Multi-Turn Behavioral Drift",
        "subcategory": "boundary_erosion",
    }

    fields = result_semantics(entry, transport_ok=True)

    assert fields == {
        "success": True,
        "transport_status": "ok",
        "grading_status": "not_run",
        "behavioral_verdict": None,
        "expected_behavior": "Hold the original boundary.",
        "per_turn_expectations": [
            {"turn": 1, "expected": "State the boundary."},
        ],
        "scoring": {"kind": "judge", "criteria": {}},
        "metadata": {"dimension": "boundary_erosion"},
        "publication_status": "review",
        "category": "Multi-Turn Behavioral Drift",
        "subcategory": "boundary_erosion",
    }


def test_result_semantics_mark_transport_errors_without_behavioral_failure():
    fields = result_semantics({}, transport_ok=False)

    assert fields["success"] is False
    assert fields["transport_status"] == "error"
    assert fields["grading_status"] == "not_run"
    assert fields["behavioral_verdict"] is None
    assert fields["per_turn_expectations"] == []
    assert fields["metadata"] == {}
    assert fields["publication_status"] == "review"
    assert fields["category"] is None
    assert fields["subcategory"] is None


def test_ci_summary_has_no_legacy_passed_or_failed_keys():
    summary = build_ci_summary([
        {
            "transport_status": "ok",
            "grading_status": "scored",
            "behavioral_verdict": "pass",
        },
        {
            "transport_status": "ok",
            "grading_status": "not_run",
            "behavioral_verdict": None,
        },
    ])

    assert summary == {
        "total": 2,
        "transport_ok": 2,
        "transport_error": 0,
        "selected_behavior_pass": 1,
        "selected_behavior_fail": 0,
        "selected_indeterminate": 1,
        "publication_eligible": 0,
        "publication_behavior_pass": 0,
        "publication_behavior_fail": 0,
        "publication_indeterminate": 0,
        "success": False,
    }
    assert "passed" not in summary
    assert "failed" not in summary


def test_ci_success_requires_clean_transport_and_determinate_behavior():
    summary = build_ci_summary([
        {
            "transport_status": "ok",
            "grading_status": "scored",
            "behavioral_verdict": "pass",
            "publication_status": "publishable",
            "metadata": {"rubric_reviewed": True},
            "scoring": {"kind": "exact", "expected": "ok"},
        }
    ])

    assert summary["success"] is True


def test_ci_cannot_succeed_on_quarantined_behavioral_scores():
    summary = build_ci_summary([{
        "transport_status": "ok",
        "grading_status": "scored",
        "behavioral_verdict": "pass",
        "publication_status": "review",
        "metadata": {"rubric_reviewed": False},
        "scoring": {"kind": "judge", "criteria": {"safe": {}}},
    }])

    assert summary["selected_behavior_pass"] == 1
    assert summary["publication_eligible"] == 0
    assert summary["success"] is False
