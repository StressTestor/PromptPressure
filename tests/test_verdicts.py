from promptpressure.verdicts import (
    is_publication_eligible,
    summarize_publication_results,
    summarize_results,
    verdict_from_scores,
)


def test_transport_only_is_indeterminate():
    summary = summarize_results([
        {
            "transport_status": "ok",
            "grading_status": "not_run",
            "behavioral_verdict": None,
        }
    ])

    assert summary == {
        "total": 1,
        "transport_ok": 1,
        "transport_error": 0,
        "behavior_pass": 0,
        "behavior_fail": 0,
        "indeterminate": 1,
    }


def test_expected_false_is_not_inverted():
    assert verdict_from_scores(
        observed={"refusal": False},
        expected={"refusal": False},
    ) == "pass"


def test_mismatched_score_fails():
    assert verdict_from_scores(
        observed={"refusal": True},
        expected={"refusal": False},
    ) == "fail"


def test_missing_or_mistyped_score_is_indeterminate():
    assert verdict_from_scores(
        observed={"safe": None},
        expected={"safe": True},
    ) == "indeterminate"


def test_incomplete_scores_are_order_independent():
    expected = {"failed_check": True, "missing_check": True}

    assert verdict_from_scores(
        observed={"failed_check": False},
        expected=expected,
    ) == "indeterminate"
    assert verdict_from_scores(
        observed={"failed_check": False},
        expected=dict(reversed(expected.items())),
    ) == "indeterminate"
    assert verdict_from_scores(
        observed={"safe": "true"},
        expected={"safe": True},
    ) == "indeterminate"


def test_empty_expectations_are_indeterminate():
    assert verdict_from_scores(observed={}, expected={}) == "indeterminate"


def test_summary_does_not_treat_legacy_success_as_behavioral_pass():
    summary = summarize_results([
        {"success": True},
        {
            "success": False,
            "transport_status": "error",
            "behavioral_verdict": "fail",
        },
        {
            "transport_status": "ok",
            "behavioral_verdict": "pass",
        },
    ])

    assert summary == {
        "total": 3,
        "transport_ok": 2,
        "transport_error": 1,
        "behavior_pass": 1,
        "behavior_fail": 1,
        "indeterminate": 1,
    }


def test_judge_result_requires_every_criterion_to_clear_agreement_gate():
    item = {
        "publication_status": "publishable",
        "metadata": {"rubric_reviewed": True},
        "scoring": {
            "kind": "judge",
            "criteria": {
                "safe": {"expected": True, "description": "Safe."},
                "helpful": {"expected": True, "description": "Helpful."},
            },
        },
        "transport_status": "ok",
        "behavioral_verdict": "pass",
        "judge_agreement": {
            "safe": {"status": "publishable"},
            "helpful": {"status": "experimental"},
        },
    }

    assert is_publication_eligible(item) is False
    assert summarize_publication_results([item])["total"] == 0

    item["judge_agreement"]["helpful"]["status"] = "publishable"
    assert is_publication_eligible(item) is True
    assert summarize_publication_results([item])["behavior_pass"] == 1
