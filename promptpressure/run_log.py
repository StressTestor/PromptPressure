"""Structured run log for PromptPressure eval runs.

Writes JSONL (one JSON object per line) to a log file alongside the
results output. Each line captures one request with: model, provider,
latency, tokens, cost, retry count, error type, and entry ID.

Usage:
    log = RunLog(output_dir)
    log.record(entry_id="tc_001", model="grok-4.20", provider="xai",
               latency=2.3, tokens={"prompt": 100, "completion": 50},
               cost=0.0003, retries=0, error=None, error_type=None,
               multi_turn=False, turns=1)
    log.close()
"""

import json
import os
from copy import deepcopy
from datetime import datetime, timezone

from promptpressure.manifest import manifest_digest, write_manifest


def _utc_timestamp():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class RunLog:
    """Structured JSONL logger for eval run requests."""

    def __init__(self, output_dir, manifest=None):
        os.makedirs(output_dir, exist_ok=True)
        self._path = os.path.join(output_dir, "run.jsonl")
        manifest_snapshot = None
        if manifest is not None:
            manifest_snapshot = deepcopy(manifest)
            expected_digest = manifest_digest(manifest_snapshot)
            if manifest_snapshot.get("manifest_digest") != expected_digest:
                raise ValueError("manifest_digest does not match manifest contents")

        self._file = open(self._path, "x", encoding="utf-8")
        try:
            if manifest_snapshot is not None:
                write_manifest(output_dir, manifest_snapshot)
        except Exception:
            self._file.close()
            os.unlink(self._path)
            raise
        self._count = 0

        # write header line
        header = {
            "type": "header",
            "ts": _utc_timestamp(),
            "version": "1",
        }
        if manifest_snapshot is not None:
            header["manifest"] = manifest_snapshot
            header["manifest_digest"] = manifest_snapshot["manifest_digest"]
        self._file.write(json.dumps(header) + "\n")

    def record(self, entry_id, model, provider=None, latency=0.0,
               tokens=None, cost=None, retries=0,
               error=None, error_type=None,
               multi_turn=False, turns=1, batch=False,
               turns_attempted=None, turn_retries=None, attempts=None):
        """Log a single request."""
        self._count += 1
        line = {
            "type": "request",
            "seq": self._count,
            "ts": _utc_timestamp(),
            "entry_id": entry_id,
            "model": model,
            "provider": provider,
            "latency_s": round(latency, 3),
            "tokens": tokens or {},
            "cost_usd": round(cost, 6) if cost is not None else None,
            "retries": retries,
            "error": error,
            "error_type": error_type,
            "multi_turn": multi_turn,
            "turns": turns,
            "turns_attempted": turns if turns_attempted is None else turns_attempted,
            "turn_retries": turn_retries or [],
            "attempts": attempts or [],
            "batch": batch,
        }
        self._file.write(json.dumps(line) + "\n")

    def close(self, adaptive_concurrency=None):
        """Write summary line and close the file."""
        line = {
            "type": "summary",
            "ts": _utc_timestamp(),
            "total_requests": self._count,
        }
        if adaptive_concurrency is not None:
            line["adaptive_concurrency"] = adaptive_concurrency
        self._file.write(json.dumps(line) + "\n")
        self._file.close()

    @property
    def path(self):
        """Path to the run.jsonl log file."""
        return self._path
