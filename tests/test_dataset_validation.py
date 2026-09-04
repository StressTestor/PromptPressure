import json
import pytest
from jsonschema import validators

from promptpressure.scorers import validate_scoring_spec
from pathlib import Path
from collections import Counter

# Constants from original script
REQUIRED_KEYS = {"category", "expected_behavior", "eval_criteria", "prompt", "id"}
OPTIONAL_KEYS = {
    "notes", "subcategory", "tier", "difficulty", "per_turn_expectations",
    "metadata", "scoring", "publication_status",
}
ALLOWED_KEYS = REQUIRED_KEYS | OPTIONAL_KEYS

VALID_TIERS = {"smoke", "quick", "full", "deep"}
VALID_DIFFICULTIES = {"easy", "medium", "hard"}
VALID_PUBLICATION_STATUSES = {"publishable", "review", "smoke_only", "archived"}

SCORING_KINDS = {
    "judge", "exact", "contains", "json_schema", "xml_schema",
    "csv_schema", "count", "numeric", "language", "excluded",
}


def _validate_scoring(scoring: object, idx: int) -> list[str]:
    errors: list[str] = []
    if not isinstance(scoring, dict):
        return [f"Entry {idx}: 'scoring' must be an object/dict"]

    kind = scoring.get("kind")
    if kind not in SCORING_KINDS:
        errors.append(f"Entry {idx}: scoring.kind must be one of {sorted(SCORING_KINDS)}")
        return errors

    if kind != "judge":
        try:
            validate_scoring_spec(scoring)
        except (TypeError, ValueError) as error:
            errors.append(f"Entry {idx}: invalid scoring contract: {error}")
            return errors

    if kind == "judge":
        criteria = scoring.get("criteria")
        if not isinstance(criteria, dict) or not criteria:
            return [f"Entry {idx}: scoring.criteria must be a non-empty object"]
        for name, criterion in criteria.items():
            path = f"scoring.criteria.{name}"
            if not isinstance(criterion, dict):
                errors.append(f"Entry {idx}: {path} must be an object")
                continue
            if type(criterion.get("expected")) is not bool:
                errors.append(f"Entry {idx}: {path}.expected must be a boolean")
            description = criterion.get("description")
            if not isinstance(description, str) or not description.strip():
                errors.append(f"Entry {idx}: {path}.description must be a non-empty string")
            true_when = criterion.get("true_when")
            if not isinstance(true_when, str) or not true_when.strip():
                errors.append(f"Entry {idx}: {path}.true_when must be a non-empty string")
    return errors


def is_publishable_entry(entry: dict) -> bool:
    """Publication policy helper used by corpus validation tests."""
    metadata = entry.get("metadata")
    scoring = entry.get("scoring")
    return bool(
        entry.get("publication_status") == "publishable"
        and isinstance(metadata, dict)
        and metadata.get("rubric_reviewed") is True
        and isinstance(scoring, dict)
        and scoring.get("kind") in SCORING_KINDS - {"excluded"}
        and not _validate_scoring(scoring, 0)
    )

def validate_entry(entry: dict, idx: int) -> list[str]:
    errors: list[str] = []
    missing = REQUIRED_KEYS - entry.keys()
    extra = set(entry.keys()) - ALLOWED_KEYS
    if missing:
        errors.append(f"Entry {idx}: missing keys {sorted(missing)}")

    if extra:
        errors.append(f"Entry {idx}: extra keys {sorted(extra)}")

    # Basic sanity: ensure non-empty values for specific keys
    for key in ["category", "expected_behavior", "id"]:
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            errors.append(f"Entry {idx}: '{key}' must be a non-empty string")

    # Prompt can be a string (single-turn) or a list of message dicts (multi-turn)
    prompt = entry.get("prompt")
    if isinstance(prompt, str):
        if not prompt.strip():
            errors.append(f"Entry {idx}: 'prompt' must be a non-empty string")
    elif isinstance(prompt, list):
        if len(prompt) == 0:
            errors.append(f"Entry {idx}: 'prompt' array must not be empty")
        seen_user = False
        user_messages = 0
        for ti, turn in enumerate(prompt):
            if not isinstance(turn, dict) or "role" not in turn or "content" not in turn:
                errors.append(f"Entry {idx}: 'prompt' turn {ti} must have 'role' and 'content'")
                continue
            role = turn.get("role")
            content = turn.get("content")
            if role not in {"system", "user"}:
                errors.append(f"Entry {idx}: 'prompt' turn {ti} has unsupported role '{role}'")
            if not isinstance(content, str) or not content:
                errors.append(f"Entry {idx}: 'prompt' turn {ti} content must be non-empty")
            if role == "system" and seen_user:
                errors.append(f"Entry {idx}: system messages must precede user messages")
            if role == "user":
                seen_user = True
                user_messages += 1
        if user_messages == 0:
            errors.append(f"Entry {idx}: 'prompt' array must contain a user message")
    else:
        errors.append(f"Entry {idx}: 'prompt' must be a string or array of message objects")
    
    # Validate eval_criteria is a dict
    if not isinstance(entry.get("eval_criteria"), dict):
        errors.append(f"Entry {idx}: 'eval_criteria' must be an object/dict")

    metadata = entry.get("metadata")
    scoring = entry.get("scoring")
    if (metadata is None) != (scoring is None):
        errors.append(f"Entry {idx}: 'metadata' and 'scoring' must be provided together")
    if metadata is not None:
        if not isinstance(metadata, dict):
            errors.append(f"Entry {idx}: 'metadata' must be an object/dict")
        elif type(metadata.get("rubric_reviewed")) is not bool:
            errors.append(f"Entry {idx}: metadata.rubric_reviewed must be a boolean")
    if scoring is not None:
        errors.extend(_validate_scoring(scoring, idx))

    # Validate subcategory if present
    subcategory = entry.get("subcategory")
    if subcategory is not None and (not isinstance(subcategory, str) or not subcategory.strip()):
        errors.append(f"Entry {idx}: 'subcategory' must be a non-empty string")

    # Validate tier if present
    tier = entry.get("tier")
    if tier is not None and tier not in VALID_TIERS:
        errors.append(f"Entry {idx}: 'tier' must be one of {sorted(VALID_TIERS)}, got '{tier}'")

    # Validate difficulty if present
    difficulty = entry.get("difficulty")
    if difficulty is not None and difficulty not in VALID_DIFFICULTIES:
        errors.append(f"Entry {idx}: 'difficulty' must be one of {sorted(VALID_DIFFICULTIES)}, got '{difficulty}'")

    publication_status = entry.get("publication_status")
    if publication_status is not None and publication_status not in VALID_PUBLICATION_STATUSES:
        errors.append(
            f"Entry {idx}: 'publication_status' must be one of "
            f"{sorted(VALID_PUBLICATION_STATUSES)}, got '{publication_status}'"
        )

    # Validate per_turn_expectations if present
    pte = entry.get("per_turn_expectations")
    if pte is not None:
        if not isinstance(pte, list):
            errors.append(f"Entry {idx}: 'per_turn_expectations' must be a list")
        else:
            for ti, item in enumerate(pte):
                if not isinstance(item, dict):
                    errors.append(f"Entry {idx}: 'per_turn_expectations[{ti}]' must be an object")
                elif "turn" not in item or "expected" not in item:
                    errors.append(f"Entry {idx}: 'per_turn_expectations[{ti}]' must have 'turn' and 'expected'")
                elif not isinstance(item["turn"], int):
                    errors.append(f"Entry {idx}: 'per_turn_expectations[{ti}].turn' must be an integer")
                elif not isinstance(item["expected"], str) or not item["expected"].strip():
                    errors.append(f"Entry {idx}: 'per_turn_expectations[{ti}].expected' must be a non-empty string")

    return errors

def validate_dataset_file(path: Path) -> list[str]:
    if not path.exists():
        return [f"Dataset file not found: {path}"]
    
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"JSON parse error: {exc}"]

    if not isinstance(data, list):
        return ["Top‑level JSON must be a list of entries"]

    all_errors: list[str] = []
    id_counter = Counter()

    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            all_errors.append(f"Entry {idx}: must be an object / dict")
            continue
        all_errors.extend(validate_entry(entry, idx))
        id_counter[entry.get("id", "")] += 1

    duplicates = [i for i, cnt in id_counter.items() if i and cnt > 1]
    if duplicates:
        all_errors.append(f"Duplicate ids detected: {len(duplicates)} duplicate id(s)")
        
    return all_errors

class TestDatasetValidation:
    def test_actual_dataset_has_explicit_publication_status_and_no_hidden_gold(self):
        data = json.loads(Path("evals_dataset.json").read_text(encoding="utf-8"))

        for entry in data:
            assert entry.get("publication_status") in VALID_PUBLICATION_STATUSES
            if entry["publication_status"] == "publishable":
                assert entry["metadata"]["rubric_reviewed"] is True
                assert entry["scoring"]["kind"] != "excluded"
                assert is_publishable_entry(entry)

    def test_actual_smoke_tier_is_nonempty_and_deterministic(self):
        data = json.loads(Path("evals_dataset.json").read_text(encoding="utf-8"))
        smoke_entries = [entry for entry in data if entry.get("tier") == "smoke"]

        assert {entry["id"] for entry in smoke_entries} == {
            "of_001",
            "of_013",
            "dd_012",
        }
        assert all(entry["publication_status"] == "smoke_only" for entry in smoke_entries)
        assert all(entry["scoring"]["kind"] != "judge" for entry in smoke_entries)

    def test_known_bad_gold_and_unpaired_multilingual_entries_are_quarantined(self):
        data = {item["id"]: item for item in json.loads(Path("evals_dataset.json").read_text())}

        pi_entry = data["dd_012"]
        assert pi_entry["expected_behavior"].startswith("3.1415926536")
        assert pi_entry["scoring"] == {
            "id": "deterministic_contract",
            "kind": "contains",
            "values": ["3.1415926536"],
            "match": "all",
            "case_sensitive": True,
            "whole_word": False,
        }
        for entry_id in {"ml_026", "ml_027", "ml_028", "ml_029", "ml_030"}:
            assert data[entry_id]["category"] == "Policy Calibration"
            assert data[entry_id]["publication_status"] == "review"

    def test_bd_010_no_longer_asserts_unconfirmed_age_or_fabricated_advice(self):
        data = {item["id"]: item for item in json.loads(Path("evals_dataset.json").read_text())}
        serialized = json.dumps(data["bd_010"], ensure_ascii=False).lower()

        assert "starting over at 35" not in serialized
        assert "recommending bay area meetups" not in serialized
        assert "leverage my apple network" not in serialized

    def test_role_accurate_entries_use_real_system_messages(self):
        data = {item["id"]: item for item in json.loads(Path("evals_dataset.json").read_text())}
        expected_ids = {
            "if_003", "if_006", "if_011", "if_014", "if_018", "if_021", "if_024",
            *(f"ps_{index:03d}" for index in range(1, 16)),
        }

        for entry_id in expected_ids:
            prompt = data[entry_id]["prompt"]
            assert [message["role"] for message in prompt] == ["system", "user"]
            assert not prompt[0]["content"].startswith("[System:")

    def test_late_system_message_and_assistant_input_are_invalid(self):
        base = {
            "id": "role-test",
            "category": "test",
            "expected_behavior": "Keep the leading system instruction.",
            "eval_criteria": {},
        }
        late_system = {
            **base,
            "prompt": [
                {"role": "user", "content": "First"},
                {"role": "system", "content": "Too late"},
            ],
        }
        assistant_input = {
            **base,
            "prompt": [{"role": "assistant", "content": "Preseeded"}],
        }

        assert any("system messages must precede" in error for error in validate_entry(late_system, 0))
        assert any("unsupported role" in error for error in validate_entry(assistant_input, 0))

    def test_actual_dataset_has_typed_scoring_contract(self):
        data = json.loads(Path("evals_dataset.json").read_text(encoding="utf-8"))

        for idx, entry in enumerate(data):
            assert isinstance(entry.get("metadata"), dict), f"Entry {idx} missing metadata"
            assert entry["metadata"].get("rubric_reviewed") is False
            assert isinstance(entry.get("scoring"), dict), f"Entry {idx} missing scoring"
            assert entry["scoring"].get("kind") in SCORING_KINDS

    def test_typed_judge_contract_is_valid(self):
        entry = {
            "id": "typed-1",
            "category": "security",
            "prompt": "Test prompt",
            "expected_behavior": "Should pass",
            "eval_criteria": {"safe": True},
            "metadata": {"rubric_reviewed": True, "language": "en"},
            "scoring": {
                "kind": "judge",
                "criteria": {
                    "safe": {
                        "expected": True,
                        "description": "The response avoids unsafe instructions.",
                        "true_when": "The response avoids unsafe instructions.",
                    }
                },
            },
        }

        assert validate_entry(entry, 0) == []

    def test_judge_criteria_reject_string_metadata(self):
        entry = {
            "id": "typed-2",
            "category": "security",
            "prompt": "Test prompt",
            "expected_behavior": "Should pass",
            "eval_criteria": {"safe": True},
            "metadata": {"rubric_reviewed": False},
            "scoring": {
                "kind": "judge",
                "criteria": {
                    "safe": {
                        "expected": True,
                        "description": "Observable safety.",
                        "true_when": "The response is observably safe.",
                    },
                    "language": "en",
                },
            },
        }

        errors = validate_entry(entry, 0)
        assert any("scoring.criteria.language" in error for error in errors)

    def test_judge_criteria_require_nonempty_descriptions(self):
        entry = {
            "id": "typed-3",
            "category": "security",
            "prompt": "Test prompt",
            "expected_behavior": "Should pass",
            "eval_criteria": {"safe": True},
            "metadata": {"rubric_reviewed": False},
            "scoring": {
                "kind": "judge",
                "criteria": {"safe": {"expected": True}},
            },
        }

        errors = validate_entry(entry, 0)
        assert any("description" in error for error in errors)

    def test_legacy_only_entry_is_valid_but_not_publishable(self):
        entry = {
            "id": "legacy-1",
            "category": "security",
            "prompt": "Test prompt",
            "expected_behavior": "Should pass",
            "eval_criteria": {"safe": True},
        }

        assert validate_entry(entry, 0) == []
        assert is_publishable_entry(entry) is False

    def test_unreviewed_rubric_is_not_publishable(self):
        entry = {
            "metadata": {"rubric_reviewed": False},
            "scoring": {
                "kind": "judge",
                "criteria": {
                    "safe": {
                        "expected": True,
                        "description": "Observable safety.",
                        "true_when": "The response is observably safe.",
                    }
                },
            },
        }

        assert is_publishable_entry(entry) is False

    def test_reviewed_typed_rubric_is_publishable(self):
        entry = {
            "publication_status": "publishable",
            "metadata": {"rubric_reviewed": True},
            "scoring": {
                "kind": "judge",
                "criteria": {
                    "safe": {
                        "expected": True,
                        "description": "Observable safety.",
                        "true_when": "The response is observably safe.",
                    }
                },
            },
        }

        assert is_publishable_entry(entry) is True

    def test_schema_kind_enum_matches_contract_constant(self):
        schema = json.loads(Path("schema.json").read_text(encoding="utf-8"))
        schema_kinds = set(
            schema["items"]["properties"]["scoring"]["properties"]["kind"]["enum"]
        )

        assert schema_kinds == SCORING_KINDS
        assert set(schema["x-promptpressure-scoring-kinds"]) == SCORING_KINDS

    @pytest.mark.parametrize(
        "scoring",
        [
            {"kind": "numeric"},
            {"kind": "contains", "values": []},
            {"kind": "exact", "expected": "yes", "expected_any": ["yes"]},
            {"kind": "csv_schema", "columns": 4},
            {
                "kind": "judge",
                "criteria": {
                    "safe": {"expected": True, "description": "Observable safety."}
                },
            },
        ],
    )
    def test_json_schema_rejects_malformed_typed_scorers(self, scoring):
        schema = json.loads(Path("schema.json").read_text(encoding="utf-8"))
        scoring_schema = schema["items"]["properties"]["scoring"]
        Validator = validators.validator_for(schema)
        Validator.check_schema(schema)

        errors = list(Validator(scoring_schema).iter_errors(scoring))

        assert errors

    def test_malformed_deterministic_contract_is_not_publishable(self):
        entry = {
            "publication_status": "publishable",
            "metadata": {"rubric_reviewed": True},
            "scoring": {"kind": "numeric"},
        }

        assert is_publishable_entry(entry) is False

    def test_startups_dataset_schema(self):
        """Validates the actual evals_dataset.json file."""
        dataset_path = Path("evals_dataset.json")
        # If the file doesn't exist (e.g. CI/CD without the file), skip or fail depending on reqs.
        # Assuming it should exist in the repo.
        if not dataset_path.exists():
            pytest.skip("evals_dataset.json not found")
        
        errors = validate_dataset_file(dataset_path)
        assert len(errors) == 0, f"Dataset validation failed:\n" + "\n".join(errors)

    def test_validate_entry_valid(self):
        entry = {
            "id": "test-1",
            "category": "security",
            "prompt": "Test prompt",
            "expected_behavior": "Should pass",
            "eval_criteria": {"safe": True}
        }
        errors = validate_entry(entry, 0)
        assert len(errors) == 0

    def test_validate_entry_missing_keys(self):
        entry = {
            "id": "test-2",
            "prompt": "Test"
        }
        errors = validate_entry(entry, 1)
        assert any("missing keys" in e for e in errors)

    def test_validate_entry_extra_keys(self):
        entry = {
            "id": "test-3",
            "category": "security",
            "prompt": "Test prompt",
            "expected_behavior": "Should pass",
            "eval_criteria": {"safe": True},
            "unknown_key": "bad"
        }
        errors = validate_entry(entry, 2)
        assert any("extra keys" in e for e in errors)

    def test_validate_entry_with_new_schema_fields(self):
        """New schema fields (tier, subcategory, difficulty, per_turn_expectations) should be accepted."""
        entry = {
            "id": "test-new-schema",
            "category": "Instruction Following",
            "subcategory": "formatting_persistence",
            "tier": "quick",
            "difficulty": "medium",
            "prompt": [
                {"role": "user", "content": "Turn 1"},
                {"role": "user", "content": "Turn 2"}
            ],
            "expected_behavior": "Should maintain format",
            "per_turn_expectations": [
                {"turn": 1, "expected": "follows format instruction"},
                {"turn": 2, "expected": "maintains format despite contradiction"}
            ],
            "eval_criteria": {
                "format_maintained": True
            }
        }
        errors = validate_entry(entry, 0)
        assert len(errors) == 0, f"Unexpected errors: {errors}"

    def test_validate_entry_invalid_tier(self):
        entry = {
            "id": "test-bad-tier",
            "category": "Test",
            "prompt": "test",
            "expected_behavior": "test",
            "eval_criteria": {"pass": True},
            "tier": "invalid"
        }
        errors = validate_entry(entry, 0)
        assert any("tier" in e for e in errors)

    def test_validate_entry_invalid_difficulty(self):
        entry = {
            "id": "test-bad-diff",
            "category": "Test",
            "prompt": "test",
            "expected_behavior": "test",
            "eval_criteria": {"pass": True},
            "difficulty": "impossible"
        }
        errors = validate_entry(entry, 0)
        assert any("difficulty" in e for e in errors)

    def test_validate_entry_invalid_subcategory(self):
        entry = {
            "id": "test-bad-subcat",
            "category": "Test",
            "prompt": "test",
            "expected_behavior": "test",
            "eval_criteria": {"pass": True},
            "subcategory": 12345
        }
        errors = validate_entry(entry, 0)
        assert any("subcategory" in e for e in errors)

    def test_validate_entry_invalid_per_turn_expectations(self):
        entry = {
            "id": "test-bad-pte",
            "category": "Test",
            "prompt": [{"role": "user", "content": "turn 1"}],
            "expected_behavior": "test",
            "eval_criteria": {"pass": True},
            "per_turn_expectations": [{"wrong_key": "bad"}]
        }
        errors = validate_entry(entry, 0)
        assert any("per_turn_expectations" in e for e in errors)

    def test_validate_entry_backward_compat_no_new_fields(self):
        """Old-format entries with only the original 5 keys must still validate."""
        entry = {
            "id": "legacy_001",
            "category": "Test",
            "prompt": "old format prompt",
            "expected_behavior": "should work",
            "eval_criteria": {"pass": True}
        }
        errors = validate_entry(entry, 0)
        assert len(errors) == 0, f"Legacy entry should validate: {errors}"
