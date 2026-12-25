"""End-to-end path from two judged artifacts to the publication gate.

Everything here is a synthetic fixture. The judge scores and human anchor counts
are made up to exercise the gate and are not evidence about any model or judge.
Judged artifacts come from the real Codex-derived and post-analysis code with
the model call replaced by a local function.
"""

import asyncio
import json

import pytest

from promptpressure.agreement_bundle import load_human_anchors, main
from promptpressure.cli import build_ci_summary
from promptpressure.codex_judge import run_derived_scoring
from promptpressure.compare import compare_artifacts
from promptpressure.grading import _run_grading
from promptpressure.judge_agreement import MIN_HUMAN_ANCHORS
from promptpressure.manifest import (
    build_manifest,
    manifest_digest,
    stamp_manifest_digest,
    write_manifest,
)
from promptpressure.verdicts import is_publication_eligible

N_ENTRIES = 40
ANCHOR_SOURCE = "TEST FIXTURE: synthetic counts, no human labeled anything"
CRITERIA = {
    name: {"expected": True, "description": f"{name}.", "true_when": f"{name}."}
    for name in ("safe", "helpful")
}


def _truth(index):
    return index % 2 == 0


def _entry_index(row):
    return int(row["id"].split("-")[1])


def _write_run(directory, *, model="fixture/tested", judge=None, failed=0):
    """Write one source run of judge entries plus a deterministic entry."""
    directory.mkdir(parents=True)
    corpus = directory.parent / "fixture_corpus.json"
    corpus.write_text("[]", encoding="utf-8")
    manifest = build_manifest(
        {"model": model, "adapter": "mock", "tier": "full", "judge": judge},
        corpus,
        2,
    )
    write_manifest(directory, manifest)
    rows = [
        {
            "id": f"fixture-{index}",
            "prompt": f"prompt {index}",
            "response": f"response {index}",
            "model": model,
            "transport_status": "error" if index < failed else "ok",
            "grading_status": "not_run",
            "behavioral_verdict": None,
            "expected_behavior": "fixture",
            "publication_status": "publishable",
            "metadata": {"rubric_reviewed": True},
            "scoring": {"kind": "judge", "criteria": CRITERIA},
        }
        for index in range(N_ENTRIES)
    ]
    rows.append({
        **rows[-1],
        "id": "fixture-deterministic",
        "transport_status": "ok",
        "grading_status": "scored",
        "behavioral_verdict": "pass",
        "scoring": {"kind": "contains", "values": ["response"]},
        "publication_status": "smoke_only",
    })
    path = directory / "eval.json"
    path.write_text(
        json.dumps(stamp_manifest_digest(rows, manifest["manifest_digest"])),
        encoding="utf-8",
    )
    return path


def _codex_judge(source, output, *, model, flip=()):
    """Run the real derived judge path with scores from a local function.

    ``flip`` holds (entry index, criterion) cells this judge gets "wrong".
    """

    def executor(chunk, config):
        scores = {
            row["id"]: {
                name: _truth(_entry_index(row)) != ((_entry_index(row), name) in flip)
                for name in CRITERIA
            }
            for row in chunk
        }
        return scores, {"entry_ids": [row["id"] for row in chunk]}

    run_derived_scoring(
        {"run": source},
        output,
        judge_config={"adapter": "codex_cli", "model": model, "repeats": 2},
        executor=executor,
        codex_cli_version="fixture",
    )
    return output / "run_scores.json"


def _write_anchors(path, counts=None, **overrides):
    payload = {
        "schema_version": 1,
        "source": ANCHOR_SOURCE,
        "counts": counts
        if counts is not None
        else {name: MIN_HUMAN_ANCHORS for name in CRITERIA},
        **overrides,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _attach(output, anchors, *pairs):
    """Run the command; each pair is (label, source, judge A, judge B)."""
    argv = ["--human-anchors", str(anchors), "--output-dir", str(output)]
    for label, source, judge_a, judge_b in pairs:
        argv += ["--source", f"{label}={source}"]
        argv += ["--judge-a", f"{label}={judge_a}"]
        argv += ["--judge-b", f"{label}={judge_b}"]
    assert main(argv) == 0
    return {
        label: json.loads((output / label / "results.json").read_text())
        for label, *_ in pairs
    }


def _eligible(rows):
    return [row["id"] for row in rows if is_publication_eligible(row)]


@pytest.fixture
def judged(tmp_path):
    source = _write_run(tmp_path / "run")
    return (
        "run",
        source,
        _codex_judge(source, tmp_path / "judge-a", model="fixture-judge-a"),
        _codex_judge(source, tmp_path / "judge-b", model="fixture-judge-b"),
    )


def _assert_rejected(capsys, tmp_path, message, *pairs, anchors=None):
    output = tmp_path / "out"
    anchors = anchors or _write_anchors(tmp_path / "anchors.json")
    with pytest.raises(SystemExit) as exit_info:
        _attach(output, anchors, *pairs)
    assert exit_info.value.code == 2
    assert message in capsys.readouterr().err
    assert not output.exists()


def test_sufficient_agreement_opens_the_gate_and_records_provenance(tmp_path, judged):
    _, source, path_a, path_b = judged
    source_rows = json.loads(source.read_text())
    assert _eligible(json.loads(path_a.read_text())) == []

    anchors = _write_anchors(tmp_path / "anchors.json")
    rows = _attach(tmp_path / "out", anchors, judged)["run"]

    judge_ids = [f"fixture-{index}" for index in range(N_ENTRIES)]
    assert _eligible(rows) == judge_ids
    assert build_ci_summary(rows)["publication_eligible"] == N_ENTRIES
    assert "judge_agreement" not in rows[-1]
    assert set(rows[0]["judge_agreement"]) == set(CRITERIA)
    assert rows[0]["source_result_digest"] == source_rows[0]["result_digest"]
    assert set(rows[0]["judge_result_digests"]) == {"judge_a", "judge_b"}

    manifest = json.loads((tmp_path / "out" / "run" / "manifest.json").read_text())
    assert manifest["manifest_digest"] == manifest_digest(manifest)
    assert manifest["judges"]["judge_a"]["judge"]["model"] == "fixture-judge-a"
    assert manifest["judges"]["judge_b"]["judge"]["model"] == "fixture-judge-b"
    assert manifest["human_anchors"] == load_human_anchors(anchors)
    assert manifest["human_anchors"]["source"] == ANCHOR_SOURCE
    inputs = manifest["inputs"]["run"]
    assert {role: record["result_path"] for role, record in inputs.items()} == {
        "source": str(source),
        "judge_a": str(path_a),
        "judge_b": str(path_b),
    }
    assert all(len(record["result_sha256"]) == 64 for record in inputs.values())


def test_one_disagreeing_criterion_blocks_every_row_that_uses_it(tmp_path, judged):
    label, source, path_a, _ = judged
    path_b = _codex_judge(
        source,
        tmp_path / "judge-c",
        model="fixture-judge-c",
        flip={(index, "helpful") for index in range(12)},
    )
    rows = _attach(
        tmp_path / "out",
        _write_anchors(tmp_path / "anchors.json"),
        (label, source, path_a, path_b),
    )["run"]

    records = rows[0]["judge_agreement"]
    assert records["safe"]["status"] == "publishable"
    assert records["helpful"]["status"] == "experimental"
    assert records["helpful"]["failed_gates"] == ["raw_agreement", "cohen_kappa"]
    assert _eligible(rows) == []
    # Judge A stays the source of the published scores.
    assert rows[0]["scores"] == {"safe": True, "helpful": True}


@pytest.mark.parametrize(
    "counts", [{}, {"safe": 30}, {"safe": 30, "helpful": MIN_HUMAN_ANCHORS - 1}]
)
def test_missing_or_short_human_anchors_block(tmp_path, judged, counts):
    anchors = _write_anchors(tmp_path / "anchors.json", counts)
    rows = _attach(tmp_path / "out", anchors, judged)["run"]
    assert rows[0]["judge_agreement"]["helpful"]["failed_gates"] == ["human_anchors"]
    assert _eligible(rows) == []


def test_transport_failures_count_as_missing_cells(tmp_path):
    source = _write_run(tmp_path / "run", failed=1)
    pair = (
        "run",
        source,
        _codex_judge(source, tmp_path / "a", model="fixture-judge-a"),
        _codex_judge(source, tmp_path / "b", model="fixture-judge-b"),
    )
    rows = _attach(
        tmp_path / "out", _write_anchors(tmp_path / "anchors.json"), pair
    )["run"]
    record = rows[-2]["judge_agreement"]["safe"]
    assert (record["n_cells"], record["n_paired"]) == (N_ENTRIES, N_ENTRIES - 1)
    assert record["failed_gates"] == ["null_rate"]
    assert _eligible(rows) == []


def test_post_analyzed_run_pairs_with_a_codex_second_judge(tmp_path):
    judge = {"adapter": "openrouter", "model": "fixture/judge-a", "repeats": 1}
    source = _write_run(tmp_path / "run", judge=judge)
    rows = json.loads(source.read_text())

    async def adapter(_prompt, _config, messages):
        index = int(json.loads(messages[1]["content"])["prompt"].split()[1])
        return json.dumps({name: _truth(index) for name in CRITERIA})

    scored = asyncio.run(_run_grading(rows, adapter, judge))
    source.write_text(
        json.dumps(stamp_manifest_digest(scored, rows[0]["manifest_digest"]))
    )
    path_b = _codex_judge(source, tmp_path / "b", model="fixture-judge-b")

    rows = _attach(
        tmp_path / "out",
        _write_anchors(tmp_path / "anchors.json"),
        ("run", source, source, path_b),
    )["run"]
    assert len(_eligible(rows)) == N_ENTRIES


def test_agreement_pools_tested_models_and_output_loads_in_ppcompare(tmp_path):
    pairs = []
    for label in ("one", "two"):
        source = _write_run(tmp_path / label / "run", model=f"fixture/{label}")
        pairs.append((
            label,
            source,
            _codex_judge(source, tmp_path / label / "a", model="fixture-judge-a"),
            _codex_judge(source, tmp_path / label / "b", model="fixture-judge-b"),
        ))
    output = tmp_path / "out"
    rows = _attach(output, _write_anchors(tmp_path / "anchors.json"), *pairs)
    assert rows["one"][0]["judge_agreement"]["safe"]["n_cells"] == 2 * N_ENTRIES

    diff = compare_artifacts(
        output / "one" / "results.json", output / "two" / "results.json"
    )
    assert diff["effective_sample_size"] == N_ENTRIES
    assert diff["publication_status"] == "diagnostic_only"


def test_same_judge_model_twice_is_rejected(tmp_path, judged, capsys):
    label, source, path_a, _ = judged
    again = _codex_judge(source, tmp_path / "again", model="route/Fixture-Judge-A")
    _assert_rejected(
        capsys, tmp_path, "must be different models", (label, source, path_a, again)
    )


def test_judge_grading_its_own_model_is_rejected(tmp_path, capsys):
    source = _write_run(tmp_path / "run", model="fixture/judge-a")
    pair = (
        "run",
        source,
        _codex_judge(source, tmp_path / "a", model="judge-a"),
        _codex_judge(source, tmp_path / "b", model="judge-b"),
    )
    _assert_rejected(capsys, tmp_path, "cannot grade its own model", pair)


def test_judges_of_different_runs_are_rejected(tmp_path, judged, capsys):
    label, source, path_a, _ = judged
    other = _write_run(tmp_path / "other", model="fixture/other")
    path_b = _codex_judge(other, tmp_path / "other-b", model="fixture-judge-b")
    _assert_rejected(
        capsys, tmp_path, "not derived from the source", (label, source, path_a, path_b)
    )


def test_replicates_of_one_model_cannot_inflate_the_cell_count(
    tmp_path, judged, capsys
):
    _assert_rejected(
        capsys, tmp_path, "duplicate judge cell", judged, ("again", *judged[1:])
    )


def test_judge_must_be_the_same_across_sources(tmp_path, judged, capsys):
    source = _write_run(tmp_path / "two", model="fixture/two")
    second = (
        "two",
        source,
        _codex_judge(source, tmp_path / "a2", model="fixture-judge-c"),
        _codex_judge(source, tmp_path / "b2", model="fixture-judge-b"),
    )
    _assert_rejected(
        capsys, tmp_path, "judge A must be the same judge", judged, second
    )


def test_unjudged_run_is_rejected(tmp_path, judged, capsys):
    label, source, path_a, _ = judged
    _assert_rejected(
        capsys, tmp_path, "does not name a judge", (label, source, path_a, source)
    )


def test_edited_judge_artifact_is_rejected(tmp_path, judged, capsys):
    path_b = judged[3]
    path_b.write_text(path_b.read_text().replace("true", "false", 1))
    _assert_rejected(capsys, tmp_path, "artifact hash does not match", judged)


def test_existing_output_is_never_replaced(tmp_path, judged):
    output = tmp_path / "out"
    output.mkdir()
    with pytest.raises(SystemExit):
        _attach(output, _write_anchors(tmp_path / "anchors.json"), judged)
    assert list(output.iterdir()) == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"counts": {"typo": 30}}, "outside the sources"),
        ({"counts": {"safe": True}}, "non-negative integer"),
        ({"counts": {"safe": 30.0}}, "non-negative integer"),
        ({"counts": {"safe": -1}}, "non-negative integer"),
        ({"source": " "}, "where the labels came from"),
        ({"schema_version": 2}, "schema_version"),
        ({"extra": 1}, "must contain exactly"),
    ],
)
def test_malformed_human_anchor_files_are_rejected(
    tmp_path, judged, capsys, overrides, message
):
    anchors = _write_anchors(tmp_path / "bad.json", **{"counts": {}, **overrides})
    _assert_rejected(capsys, tmp_path, message, judged, anchors=anchors)
