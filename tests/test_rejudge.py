import json
import sys

import httpx
import pytest

from promptpressure import grading, repair
from promptpressure.agreement_bundle import build_agreement_bundles
from promptpressure.manifest import (
    manifest_digest,
    source_tree_sha256,
    stamp_manifest_digest,
)
from promptpressure.repair import load_bundle, write_rejudged_bundle

JUDGE = {
    "adapter": "openrouter",
    "model": "judge/one",
    "temperature": 0.0,
    "seed": 0,
    "repeats": 1,
    "endpoint": "http://judge.test/v1",
}
GOOD = json.dumps({"met": True})


def _attempt(raw=None, error_class=None, message=None, model="judge/one"):
    return {
        "attempt": 1,
        "requested_adapter": "openrouter",
        "requested_model": model,
        "raw_output": raw,
        "parse_status": "error" if error_class else "ok",
        "error_class": error_class,
        "error_message": message,
    }


def _row(entry_id, attempt, status="error"):
    return {
        "id": entry_id,
        "prompt": f"prompt:{entry_id}",
        "response": f"response:{entry_id}",
        "model": "candidate/model",
        "expected_behavior": "answer",
        "transport_status": "ok",
        "success": True,
        "scoring": {
            "kind": "judge",
            "criteria": {
                "met": {"expected": True, "description": "d", "true_when": "t"}
            },
        },
        "grading_status": status,
        "scores": {"met": True if status == "scored" else None},
        "behavioral_verdict": "pass" if status == "scored" else "indeterminate",
        "grading_attempts": [attempt],
    }


def _rows():
    return [
        _row("scored", _attempt(raw=GOOD), status="scored"),
        _row("limited", _attempt(None, "HTTPStatusError", "429 Too Many Requests")),
        _row("invalid", _attempt("nope", "JSONDecodeError", "Expecting value")),
        _row("dropped", _attempt(None, "ReadError", "")),
        _row("auth", _attempt(None, "HTTPStatusError", "401 Unauthorized")),
    ]


def _write_run(tmp_path, rows=None, **manifest_changes):
    manifest = {
        "manifest_version": 2,
        "harness_source_sha256": source_tree_sha256(),
        "model": "candidate/model",
        "judge": JUDGE,
        "config": {},
        **manifest_changes,
    }
    manifest["manifest_digest"] = manifest_digest(manifest)
    run = tmp_path / "run"
    run.mkdir()
    (run / "manifest.json").write_text(json.dumps(manifest))
    path = run / "eval.json"
    path.write_text(
        json.dumps(stamp_manifest_digest(rows or _rows(), manifest["manifest_digest"]))
    )
    return path


@pytest.fixture
def judge(monkeypatch):
    """Install a fake judge; tests put steps in ``script`` and read ``calls``."""

    class Judge:
        script, calls = [], []

    fake = Judge()
    fake.script, fake.calls = [], []

    async def adapter(prompt, config, messages=None):
        fake.calls.append((json.loads(messages[1]["content"])["response"], config))
        step = fake.script.pop(0) if fake.script else GOOD
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(repair, "load_adapter", lambda name: adapter)
    monkeypatch.setattr(grading, "JUDGE_RETRY_BASE_DELAY", 0)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    return fake


def _load_output(output_dir):
    return load_bundle(output_dir / "eval_rejudged.json")


def test_rejudge_grades_only_transport_failures_and_keeps_the_run(tmp_path, judge):
    path = _write_run(tmp_path)
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}

    out = _load_output(write_rejudged_bundle(path, tmp_path / "out"))

    assert [response for response, _ in judge.calls] == [
        "response:limited",
        "response:dropped",
    ]
    assert judge.calls[0][1]["openrouter_endpoint"] == JUDGE["endpoint"]
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == before
    base = json.loads(before["eval.json"])
    provenance = {
        "manifest_digest",
        "result_digest",
        "source_manifest_digest",
        "source_result_digest",
    }
    for source, row in zip(base, out["rows"], strict=True):
        assert row["source_result_digest"] == source["result_digest"]
        if row["id"] in {"limited", "dropped"}:
            assert row["grading_status"] == "scored"
            assert row["grading_attempts"][0] == source["grading_attempts"][0]
            assert len(row["grading_attempts"]) == 2
        else:
            assert {k: v for k, v in row.items() if k not in provenance} == {
                k: v for k, v in source.items() if k not in provenance
            }
    assert out["manifest"]["replaced_entry_ids"] == ["limited", "dropped"]
    assert out["manifest"]["judge"] == JUDGE


def test_invalid_output_during_rejudge_is_kept_and_not_eligible_again(tmp_path, judge):
    judge.script[:] = ["garbage"]
    path = _write_run(tmp_path)

    first = write_rejudged_bundle(path, tmp_path / "out") / "eval_rejudged.json"

    rows = {row["id"]: row for row in load_bundle(first)["rows"]}
    assert rows["limited"]["grading_status"] == "error"
    assert rows["limited"]["grading_attempts"][-1]["raw_output"] == "garbage"
    with pytest.raises(ValueError, match="no judge transport failures"):
        write_rejudged_bundle(first, tmp_path / "out")


def test_rejudge_keeps_answered_repeats_so_disagreement_still_counts(tmp_path, judge):
    row = _row("half", _attempt(raw=json.dumps({"met": False})))
    row["grading_attempts"].append({**_attempt(None, "ReadError", ""), "attempt": 2})
    path = _write_run(tmp_path, [row], judge={**JUDGE, "repeats": 2, "seed": 7})

    out = _load_output(write_rejudged_bundle(path, tmp_path / "out"))

    # Only the missing second repeat is asked, with its own seed.
    assert [config["seed"] for _, config in judge.calls] == [8]
    assert out["rows"][0]["grading_error"]["class"] == "JudgeDisagreement"


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("refused"), httpx.ReadTimeout(""), RuntimeError("401")]
)
def test_unreachable_judge_writes_nothing(tmp_path, judge, error):
    judge.script[:] = [error] * 50
    path = _write_run(tmp_path)

    with pytest.raises(ValueError, match="nothing written"):
        write_rejudged_bundle(path, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_rejudge_refuses_a_changed_contract_before_any_call(tmp_path, judge):
    def refuse(name, match, **kwargs):
        directory = tmp_path / name
        directory.mkdir()
        path = _write_run(directory, **kwargs)
        with pytest.raises(ValueError, match=match):
            write_rejudged_bundle(path, tmp_path / "out")

    refuse("harness", "harness source differs", harness_source_sha256="0" * 64)
    refuse("nojudge", "does not record", judge=None)
    other = [_row("x", _attempt(None, "ReadError", "", model="judge/two"))]
    refuse("model", "not graded by the manifest judge", rows=other)

    path = _write_run(tmp_path)
    rows = json.loads(path.read_text())
    rows[0]["scores"]["met"] = False
    path.write_text(json.dumps(rows))
    with pytest.raises(ValueError, match="result digest"):
        write_rejudged_bundle(path, tmp_path / "out")
    assert judge.calls == []


def test_rejudged_bundle_works_with_ppagree(tmp_path, judge):
    path = _write_run(tmp_path)
    base = load_bundle(path)
    rejudged = _load_output(write_rejudged_bundle(path, tmp_path / "out"))
    second = {**base, "manifest": {**base["manifest"], "judge": {**JUDGE, "model": "two"}}}
    second["rows"] = [
        stamp_manifest_digest(
            [{
                **row,
                "source_manifest_digest": row["manifest_digest"],
                "source_result_digest": row["result_digest"],
                "grading_attempts": [_attempt(raw=GOOD, model="two")],
            }],
            "b" * 64,
        )[0]
        for row in base["rows"]
    ]
    anchors = {"counts": {}}

    build_agreement_bundles({"m": base}, {"m": rejudged}, {"m": second}, anchors)
    build_agreement_bundles(
        {"m": rejudged}, {"m": rejudged},
        {"m": {**second, "rows": [
            stamp_manifest_digest(
                [{
                    **row,
                    "source_manifest_digest": row["manifest_digest"],
                    "source_result_digest": row["result_digest"],
                    "grading_attempts": [_attempt(raw=GOOD, model="two")],
                }],
                "b" * 64,
            )[0]
            for row in rejudged["rows"]
        ]}},
        anchors,
    )


def test_cli_requires_reruns_or_rejudge(tmp_path, monkeypatch, judge, capsys):
    path = _write_run(tmp_path)
    for extra in ([], ["rerun.json", "--rejudge"]):
        monkeypatch.setattr(sys, "argv", ["pprepair", str(path), *extra])
        with pytest.raises(SystemExit):
            repair.main()
    monkeypatch.setattr(
        sys,
        "argv",
        ["pprepair", str(path), "--rejudge", "--output-root", str(tmp_path / "out")],
    )
    repair.main()
    assert "2 scored" in capsys.readouterr().out
