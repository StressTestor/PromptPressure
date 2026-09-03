"""Regression tests for public claim boundaries in project documentation."""

from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_results_readme_retracts_historical_behavioral_claims():
    text = (ROOT / "results" / "README.md").read_text().lower()

    assert "retract" in text
    assert "historical" in text
    assert "transport" in text or "request completion" in text
    assert "not behavioral" in text
    assert "numbers" in text and ("unchanged" in text or "preserved" in text)


def test_historical_comparison_keeps_numbers_but_disclaims_rankings():
    text = (ROOT / "results" / "cross-model-comparison-2026-04-01.md").read_text()
    opening = "\n".join(text.splitlines()[:18]).lower()

    assert "retract" in opening
    assert "not behavioral" in opening
    assert "do not use" in opening
    assert "**196/200 (98%)**" in text
    assert "**199/200 (100%)**" in text


def test_readme_describes_ci_as_execution_status_not_behavioral_grading():
    text = (ROOT / "README.md").read_text()
    ci_section = text.split("## CI mode", 1)[1].split("\n## ", 1)[0].lower()

    assert "exits 0 if all prompts pass" not in ci_section
    assert "transport" in ci_section or "request" in ci_section
    assert "not a behavioral" in ci_section


def test_readme_does_not_advertise_untyped_scoring_model_config():
    text = (ROOT / "README.md").read_text()

    assert "scoring_model_name:" not in text
    assert "typed judge config" in text.lower()
