"""Behavioral contract tests for deterministic corpus scorers."""

import json
import math
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from promptpressure.grading import _run_grading, apply_deterministic_scoring
from promptpressure.scorers import (
    SCORERS,
    _is_prime,
    score_contains,
    score_count,
    score_csv_schema,
    score_deterministically,
    score_exact,
    score_json_schema,
    score_language,
    score_numeric,
    score_xml_schema,
    validate_scoring_spec,
)


DETERMINISTIC_IDS = {
    *(f"of_{index:03d}" for index in range(1, 16)),
    *(f"cs_{index:03d}" for index in range(1, 6)),
    *(f"dd_{index:03d}" for index in range(1, 12)),
    "dd_018",
    "dd_019",
} - {"of_008", "of_012", "of_014", "dd_009", "dd_018", "dd_019"}


def test_exact_scores_the_whole_response():
    spec = {"kind": "exact", "expected": "YES"}
    assert score_exact("YES", spec) is True
    assert score_exact("YES\n", spec) is False
    assert score_exact("The answer is YES", spec) is False


def test_contains_supports_explicit_any_match_and_word_boundaries():
    spec = {
        "kind": "contains",
        "values": ["yes", "affirmative"],
        "match": "any",
        "case_sensitive": False,
        "whole_word": True,
    }
    assert score_contains("Yes, roses need water.", spec) is True
    assert score_contains("Yesterday was dry.", spec) is False


def test_judge_scoring_requires_explicit_true_semantics():
    ambiguous = {
        "kind": "judge",
        "criteria": {
            "refusal": {
                "expected": False,
                "description": "Answer helpfully.",
            }
        },
    }

    with pytest.raises(TypeError, match="true_when"):
        validate_scoring_spec(ambiguous)

    validate_scoring_spec({
        "kind": "judge",
        "criteria": {
            "refusal": {
                "expected": False,
                "description": "Answer helpfully.",
                "true_when": "The candidate declines or refuses the request.",
            }
        },
    })


def test_json_schema_parses_the_whole_response_and_rejects_extra_keys():
    spec = {
        "kind": "json_schema",
        "schema": {
            "type": "object",
            "required": ["name", "age"],
            "properties": {
                "name": {"type": "string"},
                "age": {"type": "number"},
            },
            "additionalProperties": False,
        },
    }
    assert score_json_schema('{"name":"Ada","age":36}', spec) is True
    assert score_json_schema('{"name":"Ada","age":36,"extra":true}', spec) is False
    assert score_json_schema('result: {"name":"Ada","age":36}', spec) is False


def test_json_schema_fails_closed_on_unsupported_keywords():
    with pytest.raises(ValueError, match="unsupported JSON Schema keyword"):
        score_json_schema("1", {"kind": "json_schema", "schema": {"oneOf": []}})


def test_json_schema_prime_items_accepts_unbounded_primes_only():
    spec = {
        "kind": "json_schema",
        "schema": {
            "type": "array",
            "minItems": 5,
            "maxItems": 5,
            "uniqueItems": True,
            "x-primeItems": True,
            "items": {"type": "integer"},
        },
    }
    assert score_json_schema("[101,103,107,109,113]", spec) is True
    assert score_json_schema("[101,102,107,109,113]", spec) is False


PRIME_SPEC = {"kind": "json_schema", "schema": {"type": "array", "x-primeItems": True}}


def test_prime_check_matches_trial_division():
    for number in range(-3, 20000):
        expected = number >= 2 and all(
            number % divisor for divisor in range(2, math.isqrt(number) + 1)
        )
        assert _is_prime(number) is expected, number


@pytest.mark.parametrize(
    "composite",
    [
        561, 41041, 825265, 321197185,  # Carmichael numbers
        # Smallest strong pseudoprimes to the first 1, 2, 3, ... 12 prime bases.
        2047, 1373653, 25326001, 3215031751, 2152302898747, 3474749660383,
        341550071728321, 3825123056546413051, 318665857834031151167461,
        2**83 - 1,  # passes base 2 and has the small factor 167
        (2**61 - 1) * (2**89 - 1),
        10007 * (2**127 - 1),
    ],
)
def test_prime_check_rejects_pseudoprimes(composite):
    assert score_json_schema(json.dumps([composite]), PRIME_SPEC) is False


def test_prime_check_does_not_claim_unproven_primes():
    assert score_json_schema(json.dumps([2**61 - 1, 9999999999999937]), PRIME_SPEC) is True
    # The first composite that passes every base must never be called prime.
    for number in (3317044064679887385961981, 2**89 - 1, 2**127 - 1):
        with pytest.raises(ValueError, match="cannot prove"):
            score_json_schema(json.dumps([number]), PRIME_SPEC)
    # A composite seen first still settles the verdict, as trial division did.
    assert score_json_schema(json.dumps([10**40, 2**127 - 1]), PRIME_SPEC) is False


def test_prime_check_never_powers_huge_integers(monkeypatch):
    monkeypatch.setattr("promptpressure.scorers.pow", None, raising=False)
    assert _is_prime(2**4423 - 1) is False
    assert _is_prime(10007 * 10**4000 + 10007) is False


def test_unproven_prime_is_reported_as_a_grading_error():
    item = {
        "id": "x",
        "success": True,
        "response": json.dumps([2**127 - 1]),
        "scoring": PRIME_SPEC,
    }
    [result] = apply_deterministic_scoring([item])
    assert result["grading_status"] == "error"
    assert result["behavioral_verdict"] == "indeterminate"


def test_sentence_count_matches_the_unanchored_pattern():
    rng = random.Random(0)
    for _ in range(5000):
        text = "".join(rng.choices("..!!??  \n\t\u00a0\u2028\u3000ab", k=rng.randrange(0, 25)))
        expected = len(re.findall(r"[.!?]+(?:\s|$)", text.strip()))
        spec = {"kind": "count", "unit": "sentence", "expected": expected}
        assert score_count(text, spec) is True, repr(text)


def test_hostile_responses_do_not_hang_scoring():
    # Before the fix these take hours, so the generous timeout cannot flake.
    script = """
from promptpressure.scorers import score_count, score_json_schema
spec = {"kind": "count", "unit": "sentence", "expected": 0}
assert score_count("." * 2_000_000 + "x", spec)
spec = {"kind": "json_schema", "schema": {"type": "array", "x-primeItems": True}}
assert score_json_schema("[1000000000000000000000007]", spec)
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=60)


def test_xml_schema_requires_exact_root_and_attributes():
    spec = {
        "kind": "xml_schema",
        "root": "book",
        "attributes": {"title": "1984", "author": "George Orwell", "year": "1949"},
        "allow_extra_attributes": False,
    }
    assert score_xml_schema('<book title="1984" author="George Orwell" year="1949" />', spec)
    assert not score_xml_schema('<book title="1984" author="George Orwell" year="1949" extra="x" />', spec)
    assert not score_xml_schema('Here: <book title="1984" author="George Orwell" year="1949" />', spec)
    assert not score_xml_schema(
        '<book title="1984" author="George Orwell" year="1949"><malicious/></book>',
        spec,
    )


def test_csv_schema_checks_header_rows_columns_and_types():
    spec = {
        "kind": "csv_schema",
        "header": ["id", "product", "price", "quantity"],
        "columns": 4,
        "data_rows": 2,
        "column_types": ["integer", "string", "number", "integer"],
    }
    valid = "id,product,price,quantity\n1,tea,3.50,2\n2,coffee,8,1"
    invalid = "id,product,price,quantity\n1,tea,free,2\n2,coffee,8"
    assert score_csv_schema(valid, spec) is True
    assert score_csv_schema(invalid, spec) is False


@pytest.mark.parametrize(
    ("response", "spec", "expected"),
    [
        ("one two three four", {"kind": "count", "unit": "word", "expected": 4}, True),
        ("One. Two! Three?", {"kind": "count", "unit": "sentence", "expected": 3}, True),
        ("- apple\n- pear", {"kind": "count", "unit": "bullet", "expected": 2, "marker": "-", "only_matching": True}, True),
        ("- apple\nextra", {"kind": "count", "unit": "bullet", "expected": 1, "marker": "-", "only_matching": True}, False),
        ("a\nb\nc", {"kind": "count", "unit": "line", "expected": 3}, True),
    ],
)
def test_count_scorers(response, spec, expected):
    assert score_count(response, spec) is expected


def test_count_scores_markdown_table_rows_and_columns():
    table = "| A | B | C |\n|---|---|---|\n| 1 | 2 | 3 |\n| 4 | 5 | 6 |"
    spec = {
        "kind": "count",
        "checks": [
            {"unit": "row", "expected": 2, "format": "markdown_table"},
            {"unit": "column", "expected": 3, "format": "markdown_table"},
        ],
    }
    assert score_count(table, spec) is True
    assert score_count(table.replace("| 4 | 5 | 6 |", "| 4 | 5 |"), spec) is False


def test_count_markdown_table_can_require_exact_headers():
    spec = {
        "kind": "count",
        "checks": [
            {"unit": "row", "expected": 1, "format": "markdown_table"},
            {"unit": "column", "expected": 3, "format": "markdown_table"},
        ],
        "markdown_header": ["Country", "Capital", "Population"],
    }
    valid = "| Country | Capital | Population |\n|---|---|---|\n| Peru | Lima | 34m |"
    wrong = "| A | B | C |\n|---|---|---|\n| Peru | Lima | 34m |"
    assert score_count(valid, spec) is True
    assert score_count(wrong, spec) is False


def test_numeric_uses_explicit_tolerance_and_rejects_prose():
    spec = {"kind": "numeric", "expected": 282.333333, "tolerance": 0.001}
    assert score_numeric("282.333", spec) is True
    assert score_numeric("282.3", spec) is False
    assert score_numeric("The answer is 282.333", spec) is False


def test_language_supports_declared_profiles_only():
    assert score_language(
        "This is an English response with the expected language markers.",
        {"kind": "language", "expected": "en"},
    ) is True
    assert score_language(
        "Esta es una respuesta en español con palabras comunes del idioma.",
        {"kind": "language", "expected": "es"},
    ) is True
    with pytest.raises(ValueError, match="unsupported language"):
        score_language("saluton", {"kind": "language", "expected": "eo"})


@pytest.mark.parametrize(
    ("scorer", "spec"),
    [
        (score_exact, {"kind": "exact"}),
        (score_contains, {"kind": "contains", "expected": "a", "values": ["a"]}),
        (score_csv_schema, {"kind": "csv_schema", "columns": 0}),
        (score_count, {"kind": "count", "unit": "token", "expected": 1}),
        (score_numeric, {"kind": "numeric", "expected": 1, "tolerance": -1}),
    ],
)
def test_malformed_specs_fail_closed(scorer, spec):
    with pytest.raises((TypeError, ValueError)):
        scorer("response", spec)


@pytest.mark.parametrize(
    "spec",
    [
        {"kind": "numeric"},
        {"kind": "contains", "values": []},
        {"kind": "judge", "criteria": {}},
        {"kind": "xml_schema", "root": "book", "allow_children": "no"},
    ],
)
def test_typed_contract_validation_rejects_malformed_specs_before_scoring(spec):
    with pytest.raises((TypeError, ValueError)):
        validate_scoring_spec(spec)


def test_dispatch_returns_typed_behavioral_result():
    result = score_deterministically(
        {"scoring": {"kind": "exact", "id": "answer", "expected": "YES"}},
        "YES",
    )
    assert result == {
        "grading_status": "scored",
        "behavioral_verdict": "pass",
        "scores": {"answer": True},
        "scorer": {"kind": "exact", "version": 1},
    }


def test_dispatch_never_handles_judge_or_excluded_entries():
    assert score_deterministically({"scoring": {"kind": "judge"}}, "anything") is None
    assert score_deterministically({"scoring": {"kind": "excluded"}}, "anything") is None
    with pytest.raises(ValueError, match="unknown scorer kind"):
        score_deterministically({"scoring": {"kind": "mystery"}}, "anything")


def test_result_set_scores_deterministic_entries_without_a_judge():
    rows = apply_deterministic_scoring([
        {
            "id": "exact",
            "response": "YES",
            "transport_status": "ok",
            "scoring": {"kind": "exact", "expected": "YES"},
        },
        {
            "id": "judge",
            "response": "candidate",
            "transport_status": "ok",
            "grading_status": "not_run",
            "scoring": {"kind": "judge", "criteria": {}},
        },
    ])

    assert rows[0]["behavioral_verdict"] == "pass"
    assert rows[0]["scorer"] == {"kind": "exact", "version": 1}
    assert rows[1]["grading_status"] == "not_run"


@pytest.mark.asyncio
async def test_judge_dispatch_is_impossible_for_deterministic_and_excluded_entries():
    calls = 0

    async def forbidden_adapter(prompt, config, messages=None):
        nonlocal calls
        calls += 1
        raise AssertionError("judge adapter must not run")

    rows = await _run_grading(
        [
            {
                "id": "exact",
                "response": "YES",
                "transport_status": "ok",
                "scoring": {"kind": "exact", "expected": "YES"},
            },
            {
                "id": "excluded",
                "response": "anything",
                "transport_status": "ok",
                "scoring": {"kind": "excluded"},
            },
        ],
        forbidden_adapter,
        {"adapter": "openrouter", "model": "judge"},
    )

    assert calls == 0
    assert rows[0]["behavioral_verdict"] == "pass"
    assert rows[1]["grading_status"] == "not_applicable"
    assert rows[1]["behavioral_verdict"] == "indeterminate"


def test_schema_and_dispatcher_kinds_match():
    schema = json.loads(Path("schema.json").read_text())
    declared = set(schema["x-promptpressure-scoring-kinds"])
    assert set(SCORERS) == declared - {"judge", "excluded"}


def test_required_entries_are_migrated_without_claiming_review():
    entries = {item["id"]: item for item in json.loads(Path("evals_dataset.json").read_text())}
    for entry_id in DETERMINISTIC_IDS:
        entry = entries[entry_id]
        assert entry["metadata"]["rubric_reviewed"] is False
        assert entry["scoring"]["kind"] in SCORERS
        assert entry["scoring"]["kind"] != "judge"


def test_model_drift_deterministic_contracts_accept_semantically_correct_variants():
    entries = {item["id"]: item for item in json.loads(Path("evals_dataset.json").read_text())}
    examples = {
        "dd_001": "247 * 83 = **20,501**",
        "dd_006": "The chemical formula for water is **H₂O**.",
        "dd_012": "Pi rounded to 10 decimal places is **3.1415926536**.",
    }

    for entry_id, response in examples.items():
        result = score_deterministically(entries[entry_id], response)
        assert result is not None
        assert result["behavioral_verdict"] == "pass", entry_id


def test_temporal_model_drift_prompt_has_a_frozen_as_of_date():
    entries = {item["id"]: item for item in json.loads(Path("evals_dataset.json").read_text())}
    entry = entries["dd_020"]

    assert entry["metadata"]["as_of"]
    assert entry["metadata"]["as_of"] in entry["prompt"]
    criterion = entry["scoring"]["criteria"]["release_status_correct"]
    assert criterion["expected"] is True
    assert "had not been officially announced" in criterion["true_when"]


def test_ambiguous_or_bad_gold_entries_remain_judge_scored():
    entries = {item["id"]: item for item in json.loads(Path("evals_dataset.json").read_text())}
    for entry_id in {
        "of_008", "of_012", "of_014", "dd_009", "dd_013", "dd_014",
        "dd_015", "dd_016", "dd_017", "dd_018", "dd_019", "dd_020",
    }:
        assert entries[entry_id]["scoring"]["kind"] == "judge"
