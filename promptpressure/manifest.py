from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping, Sequence


MANIFEST_VERSION = 2
SCORER_SCHEMA_VERSION = 2
REDACTED = "[REDACTED]"

_SENSITIVE_KEYS = {
    "apikey",
    "api_key",
    "authorization",
    "auth_token",
    "access_token",
    "refresh_token",
    "bearer_token",
    "client_secret",
    "cookie",
    "credentials",
    "password",
    "secret",
    "set_cookie",
    "token",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_sha256(value: Any) -> str:
    payload = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return sha256_bytes(payload)


def git_commit() -> str:
    package_root = Path(__file__).resolve().parent.parent
    try:
        return subprocess.check_output(
            ["git", "-C", str(package_root), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        try:
            version = importlib.metadata.version("promptpressure-evals")
        except importlib.metadata.PackageNotFoundError:
            version = "unknown"
        return f"package:{version}"


def source_tree_sha256(root: str | Path | None = None) -> str:
    """Fingerprint executable package sources, including uncommitted files."""
    source_root = Path(root) if root is not None else Path(__file__).resolve().parent
    records = []
    for path in sorted(source_root.rglob("*")):
        relative = path.relative_to(source_root)
        if (
            not path.is_file()
            or "__pycache__" in relative.parts
            or path.suffix in {".pyc", ".pyo"}
            or any(part.startswith(".") for part in relative.parts)
        ):
            continue
        records.append(
            {
                "path": relative.as_posix(),
                "sha256": sha256_bytes(path.read_bytes()),
            }
        )
    if not records:
        raise ValueError(f"no harness source files found under {source_root}")
    return canonical_sha256(records)


def _normalized_key(key: Any) -> str:
    text = re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _is_sensitive_key(key: Any) -> bool:
    normalized = _normalized_key(key)
    compact = normalized.replace("_", "")
    return (
        normalized in _SENSITIVE_KEYS
        or compact in _SENSITIVE_KEYS
        or normalized.endswith(("_api_key", "_password", "_secret", "_token"))
    )


def _redact_header_values(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): REDACTED for key in value}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [REDACTED for _ in value]
    return REDACTED


def redact_secrets(value: Any) -> Any:
    """Return a JSON-safe copy with secret-bearing fields removed or redacted."""
    if isinstance(value, Mapping):
        redacted = {}
        for key, child in value.items():
            key_text = str(key)
            if key_text.startswith("_"):
                continue
            normalized = _normalized_key(key_text)
            if normalized == "headers" or normalized.endswith("_headers"):
                redacted[key_text] = _redact_header_values(child)
            elif _is_sensitive_key(key_text):
                redacted[key_text] = REDACTED
            else:
                redacted[key_text] = redact_secrets(child)
        return redacted
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_secrets(item) for item in value]
    if isinstance(value, Path):
        return value.as_posix()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    body = {key: value for key, value in manifest.items() if key != "manifest_digest"}
    return canonical_sha256(body)


def result_digest(result: Mapping[str, Any]) -> str:
    body = {key: value for key, value in result.items() if key != "result_digest"}
    return canonical_sha256(body)


def resolved_manifest_config(
    config: Mapping[str, Any], *, adapter: str, model: str
) -> dict[str, Any]:
    """Copy runtime config and stamp the adapter/model actually used."""
    resolved = deepcopy(dict(config))
    requested_adapter = resolved.get("adapter")
    resolved["adapter"] = adapter
    resolved["model"] = model
    resolved["model_name"] = model
    if requested_adapter and requested_adapter != adapter:
        resolved["requested_adapter"] = requested_adapter
    judge = resolved.get("judge")
    if isinstance(judge, Mapping) and judge.get("adapter"):
        resolved_judge = dict(judge)
        endpoint_field = f"{judge['adapter']}_endpoint"
        if resolved.get(endpoint_field) is not None:
            resolved_judge["endpoint"] = resolved[endpoint_field]
        resolved["judge"] = resolved_judge
    return resolved


def effective_generation_parameters(config: Mapping[str, Any]) -> dict[str, Any]:
    """Describe the request parameters and provider route actually used.

    The configured defaults remain in ``config`` for auditability. This projection
    records whether optional parameters were transmitted so an omitted provider
    default cannot be mistaken for an explicit value.
    """
    runtime = config.get("generation_runtime")
    batch_mode = bool(
        isinstance(runtime, Mapping) and runtime.get("batch_mode") is True
    )
    omit_temperature = bool(config.get("omit_temperature", False))
    omit_max_tokens = bool(config.get("omit_max_tokens", False))
    temperature = config.get("temperature")
    max_tokens = config.get("max_tokens")
    seed = config.get("seed")
    route = config.get("batch_route") if batch_mode else config.get("model")
    return {
        "temperature": {
            "sent": not omit_temperature and temperature is not None,
            "value": None if omit_temperature else temperature,
        },
        "max_tokens": {
            "sent": not omit_max_tokens and max_tokens is not None,
            "value": None if omit_max_tokens else max_tokens,
        },
        "seed": {"sent": seed is not None, "value": seed},
        "route": route,
        "batch_mode": batch_mode,
    }


def corpus_temporal_anchors(datasets: Sequence[Path]) -> list[dict[str, str]]:
    """Expose corpus-level as-of dates without weakening byte-level hashing."""
    anchors: list[dict[str, str]] = []
    for dataset in datasets:
        try:
            entries = json.loads(dataset.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            metadata = entry.get("metadata")
            as_of = metadata.get("as_of") if isinstance(metadata, Mapping) else None
            entry_id = entry.get("id")
            if isinstance(as_of, str) and as_of.strip() and entry_id is not None:
                anchors.append({
                    "corpus_path": dataset.as_posix(),
                    "entry_id": str(entry_id),
                    "as_of": as_of,
                })
    return anchors


def build_manifest(
    config: Mapping[str, Any],
    dataset_path: str | Path | Sequence[str | Path],
    scorer_schema_version: int,
) -> dict[str, Any]:
    if isinstance(dataset_path, (str, Path)):
        datasets = [Path(dataset_path)]
    else:
        datasets = [Path(path) for path in dataset_path]
    if not datasets:
        raise ValueError("at least one corpus path is required")

    corpora = [
        {"path": dataset.as_posix(), "sha256": sha256_bytes(dataset.read_bytes())}
        for dataset in datasets
    ]
    corpus_path: str | list[str]
    corpus_sha256: str
    if len(corpora) == 1:
        corpus_path = corpora[0]["path"]
        corpus_sha256 = corpora[0]["sha256"]
    else:
        corpus_path = [item["path"] for item in corpora]
        corpus_sha256 = canonical_sha256(corpora)

    safe_config = redact_secrets(config)
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "harness_commit": git_commit(),
        "harness_source_sha256": source_tree_sha256(),
        "corpus_path": corpus_path,
        "corpus_sha256": corpus_sha256,
        "corpora": corpora,
        "temporal_anchors": corpus_temporal_anchors(datasets),
        "config_sha256": canonical_sha256(safe_config),
        "scorer_schema_version": scorer_schema_version,
        "model": safe_config.get("model"),
        "adapter": safe_config.get("adapter"),
        "temperature": safe_config.get("temperature"),
        "timeout": safe_config.get("timeout"),
        "max_tokens": safe_config.get("max_tokens"),
        "seed": safe_config.get("seed"),
        "tier": safe_config.get("tier"),
        "generation_runtime": safe_config.get("generation_runtime"),
        "effective_generation_parameters": effective_generation_parameters(safe_config),
        "provider_parameters": safe_config.get("provider_parameters"),
        "judge": safe_config.get("judge"),
        "config": safe_config,
    }
    manifest["manifest_digest"] = manifest_digest(manifest)
    return manifest


def write_manifest(output_dir: str | Path, manifest: Mapping[str, Any]) -> Path:
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    path = output_path / "manifest.json"
    serialized = json.dumps(
        manifest, sort_keys=True, indent=2, ensure_ascii=False
    ) + "\n"
    try:
        with path.open("x", encoding="utf-8") as manifest_file:
            manifest_file.write(serialized)
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("existing manifest is unreadable") from exc
        if existing != dict(manifest):
            raise ValueError("existing manifest does not match requested run")
    return path


def stamp_manifest_digest(
    results: Sequence[Mapping[str, Any]], digest: str
) -> list[dict[str, Any]]:
    stamped = []
    for result in results:
        row = {
            **{key: value for key, value in result.items() if key != "result_digest"},
            "manifest_digest": digest,
        }
        row["result_digest"] = result_digest(row)
        stamped.append(row)
    return stamped
