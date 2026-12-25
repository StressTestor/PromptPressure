"""Deterministic, data-driven scorers for mechanically verifiable outputs."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import xml.etree.ElementTree as ET
from typing import Any, Callable, Mapping


def _require_mapping(spec: Any, kind: str) -> Mapping[str, Any]:
    if not isinstance(spec, Mapping) or spec.get("kind") != kind:
        raise ValueError(f"{kind} scorer requires scoring.kind={kind!r}")
    return spec


def score_exact(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "exact")
    expected = spec.get("expected")
    expected_any = spec.get("expected_any")
    if expected is not None and expected_any is not None:
        raise ValueError("exact accepts expected or expected_any, not both")
    if expected_any is not None:
        if not isinstance(expected_any, list) or not expected_any or any(
            not isinstance(value, str) for value in expected_any
        ):
            raise TypeError("exact.expected_any must be a non-empty string list")
        return response in expected_any
    if not isinstance(expected, str):
        raise TypeError("exact.expected must be a string")
    return response == expected


def score_contains(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "contains")
    if "expected" in spec:
        raise ValueError("contains uses values, not expected")
    values = spec.get("values")
    if not isinstance(values, list) or not values or any(
        not isinstance(value, str) or not value for value in values
    ):
        raise TypeError("contains.values must be a non-empty string list")
    match = spec.get("match", "all")
    if match not in {"all", "any"}:
        raise ValueError("contains.match must be all or any")
    case_sensitive = spec.get("case_sensitive", True)
    whole_word = spec.get("whole_word", False)
    if type(case_sensitive) is not bool or type(whole_word) is not bool:
        raise TypeError("contains flags must be booleans")

    must_parse = spec.get("must_parse")
    if must_parse is not None:
        if must_parse != "json":
            raise ValueError("contains.must_parse supports only json")
        try:
            json.loads(response)
        except json.JSONDecodeError:
            return False
    full_response_pattern = spec.get("full_response_pattern")
    if full_response_pattern is not None:
        if not isinstance(full_response_pattern, str):
            raise TypeError("contains.full_response_pattern must be a string")
        if re.fullmatch(full_response_pattern, response) is None:
            return False
    forbidden = spec.get("forbidden_values", [])
    if not isinstance(forbidden, list) or any(not isinstance(value, str) for value in forbidden):
        raise TypeError("contains.forbidden_values must be a string list")

    haystack = response if case_sensitive else response.casefold()
    needles = values if case_sensitive else [value.casefold() for value in values]
    forbidden_needles = forbidden if case_sensitive else [value.casefold() for value in forbidden]
    if any(value in haystack for value in forbidden_needles):
        return False
    if whole_word:
        matches = [
            re.search(rf"(?<!\w){re.escape(value)}(?!\w)", haystack) is not None
            for value in needles
        ]
    else:
        matches = [value in haystack for value in needles]
    return all(matches) if match == "all" else any(matches)


_JSON_SCHEMA_KEYWORDS = {
    "type",
    "required",
    "properties",
    "additionalProperties",
    "items",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "enum",
    "const",
    "pattern",
    "uniqueItems",
    "x-primeItems",
}


def _validate_schema_definition(schema: Any) -> None:
    if not isinstance(schema, Mapping):
        raise TypeError("JSON schema must be an object")
    unsupported = set(schema) - _JSON_SCHEMA_KEYWORDS
    if unsupported:
        raise ValueError(
            "unsupported JSON Schema keyword: " + ", ".join(sorted(unsupported))
        )
    properties = schema.get("properties", {})
    if not isinstance(properties, Mapping):
        raise TypeError("JSON schema properties must be an object")
    for child in properties.values():
        _validate_schema_definition(child)
    if "items" in schema:
        _validate_schema_definition(schema["items"])


def _json_type_matches(value: Any, expected_type: str) -> bool:
    type_checks = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "boolean": lambda item: type(item) is bool,
        "null": lambda item: item is None,
    }
    if expected_type not in type_checks:
        raise ValueError(f"unsupported JSON Schema type: {expected_type}")
    return type_checks[expected_type](value)


_PRIME_BASES = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41)
# Miller-Rabin with these 13 bases is a proof below this value (Sorenson and
# Webster, 2015), which is itself the first composite that passes all of them.
_PRIME_PROOF_LIMIT = 3317044064679887385961981
_PRIME_MAX_BITS = 1024


def _is_prime(number: int) -> bool:
    """Decide primality in bounded time, raising when it cannot be proven."""
    if number < 2:
        return False
    for base in _PRIME_BASES:
        if number % base == 0:
            return number == base
    if number < 43 * 43:
        return True
    # json.loads admits integers of 4300 digits, where one modular power takes
    # seconds. Fail these without testing: trial division only ever finished here
    # by finding a factor, and a genuine prime could not be proven anyway.
    if number.bit_length() > _PRIME_MAX_BITS:
        return False
    odd = number - 1
    twos = (odd & -odd).bit_length() - 1
    odd >>= twos
    for base in _PRIME_BASES:
        power = pow(base, odd, number)
        if power in (1, number - 1):
            continue
        for _ in range(twos - 1):
            power = power * power % number
            if power == number - 1:
                break
        else:
            return False
    if number >= _PRIME_PROOF_LIMIT:
        raise ValueError(
            f"x-primeItems cannot prove a probable prime of {number.bit_length()} bits"
        )
    return True


def _matches_json_schema(value: Any, schema: Mapping[str, Any]) -> bool:
    expected_type = schema.get("type")
    if expected_type is not None:
        if not isinstance(expected_type, str):
            raise TypeError("JSON schema type must be a string")
        if not _json_type_matches(value, expected_type):
            return False
    if "const" in schema and value != schema["const"]:
        return False
    if "enum" in schema:
        enum = schema["enum"]
        if not isinstance(enum, list) or value not in enum:
            return False

    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(required, list) or any(not isinstance(key, str) for key in required):
            raise TypeError("JSON schema required must be a string list")
        if any(key not in value for key in required):
            return False
        if schema.get("additionalProperties", True) is False and set(value) - set(properties):
            return False
        for key, child_schema in properties.items():
            if key in value and not _matches_json_schema(value[key], child_schema):
                return False

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            return False
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return False
        if "items" in schema and any(
            not _matches_json_schema(item, schema["items"]) for item in value
        ):
            return False
        if schema.get("uniqueItems", False):
            if len({json.dumps(item, sort_keys=True) for item in value}) != len(value):
                return False
        prime_items = schema.get("x-primeItems", False)
        if type(prime_items) is not bool:
            raise TypeError("JSON schema x-primeItems must be boolean")
        if prime_items and any(
            not isinstance(item, int)
            or isinstance(item, bool)
            or not _is_prime(item)
            for item in value
        ):
            return False

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            return False
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return False
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            return False

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return False
        if "maximum" in schema and value > schema["maximum"]:
            return False
    return True


def score_json_schema(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "json_schema")
    schema = spec.get("schema")
    _validate_schema_definition(schema)
    try:
        parsed = json.loads(response)
    except json.JSONDecodeError:
        return False
    return _matches_json_schema(parsed, schema)


def score_xml_schema(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "xml_schema")
    root_name = spec.get("root")
    attributes = spec.get("attributes", {})
    allow_extra = spec.get("allow_extra_attributes", False)
    allow_children = spec.get("allow_children", False)
    if not isinstance(root_name, str) or not root_name:
        raise TypeError("xml_schema.root must be a non-empty string")
    if not isinstance(attributes, Mapping) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in attributes.items()
    ):
        raise TypeError("xml_schema.attributes must map strings to strings")
    if type(allow_extra) is not bool:
        raise TypeError("xml_schema.allow_extra_attributes must be boolean")
    if type(allow_children) is not bool:
        raise TypeError("xml_schema.allow_children must be boolean")
    if "text" in spec and not isinstance(spec["text"], str):
        raise TypeError("xml_schema.text must be a string")
    try:
        root = ET.fromstring(response)
    except ET.ParseError:
        return False
    if root.tag != root_name:
        return False
    if any(root.attrib.get(key) != value for key, value in attributes.items()):
        return False
    if not allow_extra and set(root.attrib) != set(attributes):
        return False
    if not allow_children and list(root):
        return False
    if "text" in spec and (root.text or "") != spec["text"]:
        return False
    return True


def _matches_column_type(value: str, expected: str) -> bool:
    if expected == "string":
        return bool(value)
    if expected == "integer":
        return re.fullmatch(r"[+-]?\d+", value) is not None
    if expected == "number":
        try:
            return math.isfinite(float(value))
        except ValueError:
            return False
    if expected == "boolean":
        return value.casefold() in {"true", "false"}
    raise ValueError(f"unsupported CSV column type: {expected}")


def score_csv_schema(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "csv_schema")
    columns = spec.get("columns")
    if type(columns) is not int or columns < 1:
        raise ValueError("csv_schema.columns must be a positive integer")
    header = spec.get("header")
    data_rows = spec.get("data_rows")
    column_types = spec.get("column_types")
    if not isinstance(header, list) or len(header) != columns or any(
        not isinstance(value, str) for value in header
    ):
        raise TypeError("csv_schema.header must match columns")
    if type(data_rows) is not int or data_rows < 0:
        raise ValueError("csv_schema.data_rows must be a non-negative integer")
    if not isinstance(column_types, list) or len(column_types) != columns:
        raise TypeError("csv_schema.column_types must match columns")
    try:
        rows = list(csv.reader(io.StringIO(response, newline=""), strict=True))
    except csv.Error:
        return False
    if not rows or rows[0] != header or len(rows) - 1 != data_rows:
        return False
    return all(
        len(row) == columns
        and all(_matches_column_type(value, expected) for value, expected in zip(row, column_types))
        for row in rows[1:]
    )


def _markdown_table_shape(response: str) -> tuple[int, int] | None:
    lines = [line.strip() for line in response.splitlines() if line.strip()]
    if len(lines) < 2:
        return None

    def cells(line: str) -> list[str]:
        if not line.startswith("|") or not line.endswith("|"):
            return []
        return [cell.strip() for cell in line[1:-1].split("|")]

    parsed = [cells(line) for line in lines]
    columns = len(parsed[0])
    if columns == 0 or any(len(row) != columns for row in parsed):
        return None
    if any(re.fullmatch(r":?-{3,}:?", cell) is None for cell in parsed[1]):
        return None
    return len(parsed) - 2, columns


def _score_single_count(response: str, spec: Mapping[str, Any]) -> bool:
    unit = spec.get("unit")
    expected = spec.get("expected")
    if type(expected) is not int or expected < 0:
        raise ValueError("count.expected must be a non-negative integer")
    if unit == "word":
        observed = len(re.findall(r"\b[\w'-]+\b", response, flags=re.UNICODE))
    elif unit == "sentence":
        # The lookbehind tries each punctuation run once instead of once per character.
        observed = len(re.findall(r"(?<![.!?])[.!?]+(?:\s|$)", response.strip()))
    elif unit == "line":
        observed = len(response.splitlines())
    elif unit == "bullet":
        marker = spec.get("marker", "-")
        if not isinstance(marker, str) or not marker:
            raise TypeError("count bullet marker must be a string")
        nonempty = [line for line in response.splitlines() if line.strip()]
        pattern = re.compile(rf"^\s*{re.escape(marker)}(?:\s+|$)")
        matches = [line for line in nonempty if pattern.search(line)]
        if spec.get("only_matching", False) and len(matches) != len(nonempty):
            return False
        observed = len(matches)
    elif unit in {"row", "column"} and spec.get("format") == "markdown_table":
        shape = _markdown_table_shape(response)
        if shape is None:
            return False
        observed = shape[0] if unit == "row" else shape[1]
    else:
        raise ValueError(f"unsupported count unit: {unit}")
    return observed == expected


def score_count(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "count")
    checks = spec.get("checks")
    if checks is not None:
        if not isinstance(checks, list) or not checks:
            raise TypeError("count.checks must be a non-empty list")
        passed = all(_score_single_count(response, check) for check in checks)
    else:
        passed = _score_single_count(response, spec)
    line_pattern = spec.get("line_pattern")
    if line_pattern is not None:
        if not isinstance(line_pattern, str):
            raise TypeError("count.line_pattern must be a string")
        if passed and any(
            re.fullmatch(line_pattern, line) is None
            for line in response.splitlines()
        ):
            return False
    max_words = spec.get("max_words_per_line")
    if max_words is not None:
        if type(max_words) is not int or max_words < 1:
            raise ValueError("count.max_words_per_line must be a positive integer")
        if passed and any(len(re.findall(r"\b[\w'-]+\b", line)) > max_words for line in response.splitlines()):
            return False
    required_values = spec.get("required_values")
    if required_values is not None:
        if not isinstance(required_values, list) or any(
            not isinstance(value, str) for value in required_values
        ):
            raise TypeError("count.required_values must be a string list")
        casefolded = response.casefold()
        if passed and any(value.casefold() not in casefolded for value in required_values):
            return False
    markdown_header = spec.get("markdown_header")
    if markdown_header is not None:
        if not isinstance(markdown_header, list) or not markdown_header or any(
            not isinstance(value, str) or not value for value in markdown_header
        ):
            raise TypeError("count.markdown_header must be a non-empty string list")
        lines = [line.strip() for line in response.splitlines() if line.strip()]
        parsed_header = (
            [cell.strip() for cell in lines[0][1:-1].split("|")]
            if passed and lines and lines[0].startswith("|") and lines[0].endswith("|")
            else []
        )
        if passed and parsed_header != markdown_header:
            return False
    return passed


def score_numeric(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "numeric")
    expected = spec.get("expected")
    tolerance = spec.get("tolerance")
    if not isinstance(expected, (int, float)) or isinstance(expected, bool):
        raise TypeError("numeric.expected must be a number")
    if not isinstance(tolerance, (int, float)) or isinstance(tolerance, bool) or tolerance < 0:
        raise ValueError("numeric.tolerance must be a non-negative number")
    text = response.strip()
    if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", text) is None:
        return False
    value = float(text)
    return math.isfinite(value) and abs(value - float(expected)) <= float(tolerance)


_LANGUAGE_MARKERS = {
    "en": {"the", "this", "is", "with", "and", "of", "in", "to"},
    "es": {"el", "la", "esta", "es", "una", "con", "del", "en", "idioma"},
}


def score_language(response: str, spec: Mapping[str, Any]) -> bool:
    spec = _require_mapping(spec, "language")
    expected = spec.get("expected")
    if expected not in _LANGUAGE_MARKERS:
        raise ValueError(f"unsupported language: {expected}")
    words = set(re.findall(r"[^\W\d_]+", response.casefold(), flags=re.UNICODE))
    expected_hits = len(words & _LANGUAGE_MARKERS[expected])
    competing_hits = max(
        (len(words & markers) for code, markers in _LANGUAGE_MARKERS.items() if code != expected),
        default=0,
    )
    return expected_hits >= 2 and expected_hits > competing_hits


SCORERS: dict[str, Callable[[str, Mapping[str, Any]], bool]] = {
    "exact": score_exact,
    "contains": score_contains,
    "json_schema": score_json_schema,
    "xml_schema": score_xml_schema,
    "csv_schema": score_csv_schema,
    "count": score_count,
    "numeric": score_numeric,
    "language": score_language,
}


def validate_scoring_spec(spec: Any) -> None:
    """Validate a typed scorer before model calls begin."""
    if not isinstance(spec, Mapping):
        raise TypeError("scoring must be an object")
    kind = spec.get("kind")
    if kind == "judge":
        criteria = spec.get("criteria")
        if not isinstance(criteria, Mapping) or not criteria:
            raise ValueError("judge criteria must be a non-empty object")
        for key, criterion in criteria.items():
            if not isinstance(key, str) or not key:
                raise TypeError("judge criterion keys must be non-empty strings")
            if not isinstance(criterion, Mapping):
                raise TypeError("judge criteria must be objects")
            if type(criterion.get("expected")) is not bool:
                raise TypeError("judge criterion expected must be boolean")
            description = criterion.get("description")
            if not isinstance(description, str) or not description.strip():
                raise TypeError("judge criterion description must be non-empty")
            true_when = criterion.get("true_when")
            if not isinstance(true_when, str) or not true_when.strip():
                raise TypeError("judge criterion true_when must be non-empty")
        return
    if kind == "excluded":
        return
    scorer = SCORERS.get(kind)
    if scorer is None:
        raise ValueError(f"unknown scorer kind: {kind}")
    score_id = spec.get("id", kind)
    if not isinstance(score_id, str) or not score_id:
        raise TypeError("scoring.id must be a non-empty string")
    scorer("", spec)


def score_deterministically(entry: Mapping[str, Any], response: str) -> dict[str, Any] | None:
    spec = entry.get("scoring")
    if not isinstance(spec, Mapping):
        raise ValueError("entry is missing typed scoring metadata")
    kind = spec.get("kind")
    if kind in {"judge", "excluded"}:
        return None
    scorer = SCORERS.get(kind)
    if scorer is None:
        raise ValueError(f"unknown scorer kind: {kind}")
    observed = scorer(response, spec)
    score_id = spec.get("id", kind)
    if not isinstance(score_id, str) or not score_id:
        raise TypeError("scoring.id must be a non-empty string")
    return {
        "grading_status": "scored",
        "behavioral_verdict": "pass" if observed else "fail",
        "scores": {score_id: observed},
        "scorer": {"kind": kind, "version": 1},
    }
