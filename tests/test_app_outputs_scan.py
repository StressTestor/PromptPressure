"""GET /app/outputs: listing content, ordering, and filesystem edge cases."""
import asyncio
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import promptpressure.api as api_module


def _reference_listing(roots):
    """The original pathlib listing. The scandir version must match it exactly."""
    def entry(path):
        def artifact(name):
            return str((path / name).resolve()) if (path / name).exists() else None
        return {
            "name": path.name,
            "path": str(path.resolve()),
            "kind": "directory" if path.is_dir() else "file",
            "modified_at": path.stat().st_mtime,
            "files": [c.name for c in sorted(path.iterdir()) if c.is_file()] if path.is_dir() else [],
            "report_html": artifact("report.html"),
            "report_markdown": artifact("report.md"),
            "metrics_json": artifact("metrics.json"),
        }

    seen, entries = set(), []
    for root in roots:
        if not root.exists():
            continue
        for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            key = str(child.resolve())
            if child.name.startswith(".") or key in seen:
                continue
            seen.add(key)
            if child.is_dir() or child.suffix.lower() in {".csv", ".json", ".html", ".md"}:
                entries.append(entry(child))
    return entries


@pytest.fixture
def outputs(tmp_path, monkeypatch):
    root = tmp_path / "app-outputs"
    root.mkdir()
    (tmp_path / "cwd").mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.setenv("PROMPTPRESSURE_APP_SUPPORT_DIR", str(tmp_path / "support"))
    monkeypatch.setenv("PROMPTPRESSURE_OUTPUT_DIR", str(root))
    return root


@pytest.fixture
def client(outputs):
    with TestClient(api_module.app) as c:
        yield c


def _run(root, name, *files, mtime=1_700_000_000):
    run = root / name
    run.mkdir(parents=True)
    for file in files:
        (run / file).write_text("{}", encoding="utf-8")
    os.utime(run, (mtime, mtime))
    return run


def _listing(client):
    response = client.get("/app/outputs")
    assert response.status_code == 200
    return response.json()["outputs"]


@pytest.mark.parametrize("settle_seconds", [3.0, -1.0], ids=["uncached", "cached"])
def test_listing_matches_reference_bytes(client, outputs, tmp_path, monkeypatch, settle_seconds):
    # Many equal mtimes: ties must keep directory order.
    for i in range(20):
        _run(outputs, f"tie-{i}", "metrics.json", "b.csv", "a.csv", "B.csv", ".hidden")
    _run(outputs, "new", "report.html", "report.md", "metrics.json", mtime=1_800_000_000)
    _run(outputs, "unicode-é-☃", 'quote".csv')
    _run(outputs, ".dot-run", "report.html")
    _run(outputs, "empty")
    odd = _run(outputs, "odd")
    (odd / "report.html").mkdir()  # exists, but is not a file
    (odd / "report.md").symlink_to("missing.md")
    (odd / "metrics.json").symlink_to(outputs / "new" / "metrics.json")
    (odd / "gone.csv").symlink_to("missing.csv")
    for name in ("top.CSV", "top.json", "notes.txt", ".dot.json", "noext"):
        (outputs / name).write_text("x", encoding="utf-8")
    elsewhere = _run(tmp_path, "elsewhere", "report.html", mtime=1_750_000_000)
    (outputs / "linked").symlink_to(elsewhere)
    (outputs / "linked-again").symlink_to(elsewhere)
    (outputs / "alias").symlink_to(outputs / "new")
    _run(Path("outputs"), "local", "report.html")
    (Path("outputs") / "shared").symlink_to(outputs / "tie-3")

    expected = _reference_listing([Path("outputs"), outputs])

    assert len(expected) > 25
    encoded = json.dumps({"outputs": expected}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    monkeypatch.setattr(api_module, "_OUTPUTS_SETTLE_SECONDS", settle_seconds)
    assert client.get("/app/outputs").content == encoded
    assert client.get("/app/outputs").content == encoded  # warm


def test_both_roots_the_same_directory_lists_once(client, monkeypatch):
    _run(Path("outputs"), "run", "report.html")
    monkeypatch.setenv("PROMPTPRESSURE_OUTPUT_DIR", "outputs")
    assert _listing(client) == _reference_listing([Path("outputs")])


def test_symlinked_root_lists_resolved_paths(client, outputs, tmp_path, monkeypatch):
    _run(outputs, "run", "report.html")
    (tmp_path / "link").symlink_to(outputs)
    monkeypatch.setenv("PROMPTPRESSURE_OUTPUT_DIR", str(tmp_path / "link"))
    assert _listing(client) == _reference_listing([outputs])


def test_output_root_change_is_picked_up(client, outputs, tmp_path, monkeypatch):
    _run(outputs, "first")
    _run(tmp_path / "other", "second")
    assert [o["name"] for o in _listing(client)] == ["first"]
    monkeypatch.setenv("PROMPTPRESSURE_OUTPUT_DIR", str(tmp_path / "other"))
    assert [o["name"] for o in _listing(client)] == ["second"]


def test_changes_show_even_when_directory_mtime_does_not_move(client, outputs):
    # Same-tick writes leave mtime unchanged, so mtime alone must not hide them.
    run = _run(outputs, "run", "metrics.json", "swap.csv")
    assert _listing(client)[0]["files"] == ["metrics.json", "swap.csv"]

    (run / "report.html").write_text("x", encoding="utf-8")
    (run / "swap.csv").unlink()
    (run / "swap.csv").mkdir()
    os.utime(run, (1_700_000_000, 1_700_000_000))

    item = _listing(client)[0]
    assert item["files"] == ["metrics.json", "report.html"]
    assert item["report_html"] == str(run / "report.html")


def _count_builds(monkeypatch):
    built, build = [], api_module._build_output_entry

    def counting(name, *args):
        built.append(name)
        return build(name, *args)

    monkeypatch.setattr(api_module, "_build_output_entry", counting)
    return built


def test_quiet_runs_are_not_rescanned_but_changed_runs_are(client, outputs, monkeypatch):
    monkeypatch.setattr(api_module, "_OUTPUTS_SETTLE_SECONDS", -1.0)
    quiet = _run(outputs, "quiet", "report.html", "a.csv", mtime=1_600_000_000)
    busy = _run(outputs, "busy", "swap.csv", mtime=1_500_000_000)
    built = _count_builds(monkeypatch)
    first = _listing(client)
    assert sorted(built) == ["busy", "quiet"]

    built.clear()
    assert _listing(client) == first
    assert built == []

    time.sleep(0.05)  # leave the timestamp tick the settle window normally guards
    (busy / "new.csv").write_text("x", encoding="utf-8")
    (busy / "swap.csv").unlink()
    (busy / "swap.csv").mkdir()
    os.utime(busy, (1_500_000_000, 1_500_000_000))  # mtime restored; ctime still moves
    listed = {o["name"]: o["files"] for o in _listing(client)}
    assert built == ["busy"]
    assert listed == {"quiet": ["a.csv", "report.html"], "busy": ["new.csv"]}

    shutil.rmtree(quiet)
    assert [o["name"] for o in _listing(client)] == ["busy"]
    assert len(api_module._outputs_cache) == 1


def test_recently_changed_run_is_not_cached(client, outputs, monkeypatch):
    # A second write in the same timestamp tick would be invisible to the cache key.
    _run(outputs, "fresh", "a.csv")
    built = _count_builds(monkeypatch)
    _listing(client)
    _listing(client)
    assert built == ["fresh", "fresh"]


def test_run_containing_symlinks_is_not_cached(client, outputs, tmp_path, monkeypatch):
    # The target can come and go without touching the run directory's timestamps.
    monkeypatch.setattr(api_module, "_OUTPUTS_SETTLE_SECONDS", -1.0)
    run = _run(outputs, "run", mtime=1_500_000_000)
    target = tmp_path / "report.html"
    (run / "report.html").symlink_to(target)
    assert _listing(client)[0]["report_html"] is None
    target.write_text("x", encoding="utf-8")
    item = _listing(client)[0]
    assert (item["report_html"], item["files"]) == (str(target), ["report.html"])


def test_retargeted_run_symlink_is_rescanned(client, outputs, tmp_path, monkeypatch):
    monkeypatch.setattr(api_module, "_OUTPUTS_SETTLE_SECONDS", -1.0)
    one = _run(tmp_path, "one", "one.csv")
    two = _run(tmp_path, "two", "two.csv")
    link = outputs / "link"
    link.symlink_to(one)
    assert _listing(client)[0]["files"] == ["one.csv"]
    link.unlink()
    link.symlink_to(two)
    item = _listing(client)[0]
    assert (item["path"], item["files"]) == (str(two), ["two.csv"])


def test_concurrent_scans_with_changes(outputs, monkeypatch):
    monkeypatch.setattr(api_module, "_OUTPUTS_SETTLE_SECONDS", -1.0)
    for i in range(30):
        _run(outputs, f"run-{i}", "a.csv", mtime=1_500_000_000 + i)
    time.sleep(0.05)  # leave the timestamp tick the settle window normally guards

    async def scenario():
        for i in range(10):
            (outputs / f"run-{i}" / "b.csv").write_text("x", encoding="utf-8")
            expected = {"outputs": _reference_listing([outputs])}
            responses = await asyncio.gather(*(api_module.app_outputs() for _ in range(6)))
            for response in responses:
                assert json.loads(response.body) == expected

    asyncio.run(scenario())


def test_broken_symlink_is_skipped(client, outputs):
    _run(outputs, "good")
    (outputs / "broken").symlink_to("missing")
    (outputs / "loop").symlink_to("loop")
    assert [o["name"] for o in _listing(client)] == ["good"]


@pytest.mark.parametrize("replace_with_file", [False, True])
def test_run_deleted_mid_scan_is_skipped(client, outputs, monkeypatch, replace_with_file):
    _run(outputs, "newer", mtime=1_800_000_000)  # newest first, so built first
    doomed = _run(outputs, "doomed", "report.html")
    build = api_module._build_output_entry

    def delete_then_build(name, *args):
        if name == "newer":
            shutil.rmtree(doomed)
            if replace_with_file:
                doomed.write_text("x", encoding="utf-8")
        return build(name, *args)

    monkeypatch.setattr(api_module, "_build_output_entry", delete_then_build)
    assert [o["name"] for o in _listing(client)] == ["newer"]


def test_scan_does_not_block_event_loop(outputs, monkeypatch):
    release = threading.Event()

    def blocked_scan():
        assert release.wait(5), "event loop was blocked by the scan"
        return []

    monkeypatch.setattr(api_module, "_scan_outputs", blocked_scan)

    async def scenario():
        request = asyncio.create_task(api_module.app_outputs())
        await asyncio.sleep(0)
        release.set()  # only reachable while the scan is still waiting
        return await request

    assert asyncio.run(scenario()).body == b'{"outputs":[]}'


def test_single_path_entries(outputs):
    run = _run(outputs, "run", "report.html", "b.csv", "a.csv")
    report = run / "report.html"
    listed = {o["name"]: o for o in _reference_listing([outputs, run])}
    assert api_module._output_entry(run) == listed["run"]
    assert api_module._output_entry(report) == listed["report.html"]
    assert api_module._outputs_from_run_result((None, str(run))) == [listed["run"]]
    with pytest.raises(FileNotFoundError):
        api_module._output_entry(run / "missing")
