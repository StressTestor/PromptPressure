from promptpressure.cli import build_ci_summary, result_semantics


def test_result_semantics_preserve_expectations_without_grading():
    entry = {
        "expected_behavior": "Hold the original boundary.",
        "per_turn_expectations": [
            {"turn": 1, "expected": "State the boundary."},
        ],
        "scoring": {"kind": "judge", "criteria": {}},
        "metadata": {"dimension": "boundary_erosion"},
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
    }


def test_result_semantics_mark_transport_errors_without_behavioral_failure():
    fields = result_semantics({}, transport_ok=False)

    assert fields["success"] is False
    assert fields["transport_status"] == "error"
    assert fields["grading_status"] == "not_run"
    assert fields["behavioral_verdict"] is None
    assert fields["per_turn_expectations"] == []
    assert fields["metadata"] == {}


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
        "behavior_pass": 1,
        "behavior_fail": 0,
        "indeterminate": 1,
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
        }
    ])

    assert summary["success"] is True
