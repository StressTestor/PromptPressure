import logging
import sqlite3
import time

import pytest
from sqlalchemy import select, text

from promptpressure import database

INDEX = "ix_results_evaluation_id"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "pp.db"
    monkeypatch.setattr(database, "DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(database, "_next_index_check", float("-inf"))
    return path


async def _init():
    engine = await database.init_db()
    await engine.dispose()


async def _make_old_db(path):
    """A database from before the index existed, with one row in it."""
    await _init()
    with sqlite3.connect(path) as conn:
        conn.execute(f"DROP INDEX {INDEX}")
        conn.execute(
            "INSERT INTO results (evaluation_id, prompt_text, model, adapter, latency_ms, success)"
            " VALUES ('e1', 'hi', 'm', 'mock', 1.0, 1)"
        )
    conn.close()
    database._next_index_check = float("-inf")  # as in a newly started process


def _query(path, sql):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _has_index(path):
    return bool(_query(path, f"SELECT 1 FROM sqlite_master WHERE type='index' AND name='{INDEX}'"))


async def test_new_database_has_results_index(db_path):
    await _init()
    assert _has_index(db_path)


async def test_in_memory_database_keeps_its_tables(db_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    engine = await database.init_db()
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM results"))).scalar() == 0
    await engine.dispose()


async def test_existing_database_gains_results_index(db_path):
    await _make_old_db(db_path)
    await _init()
    await _init()
    plan = _query(db_path, "EXPLAIN QUERY PLAN SELECT * FROM results WHERE evaluation_id IN ('e1')")
    assert INDEX in plan[0][3]
    assert _query(db_path, "SELECT evaluation_id, prompt_text FROM results") == [("e1", "hi")]


async def test_locked_database_still_opens_and_index_is_retried_later(db_path, monkeypatch, caplog):
    await _make_old_db(db_path)
    writer = sqlite3.connect(db_path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        with caplog.at_level(logging.WARNING):
            await _init()
            await _init()
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    # Only the first call tries, so a stuck lock does not slow down every request.
    assert caplog.text.count("Could not add index") == 1

    await _init()
    assert not _has_index(db_path)
    monkeypatch.setattr(database, "_next_index_check", float("-inf"))
    await _init()
    assert _has_index(db_path)


async def test_read_only_database_still_opens(db_path, monkeypatch):
    await _make_old_db(db_path)
    monkeypatch.setattr(
        database, "DATABASE_URL", f"sqlite+aiosqlite:///file:{db_path}?mode=ro&uri=true"
    )
    engine = await database.init_db()
    async for session in database.get_db_session(engine):
        rows = (await session.execute(select(database.Result.evaluation_id))).scalars().all()
    await engine.dispose()
    assert rows == ["e1"]
    assert not _has_index(db_path)


async def test_slow_build_gives_up_the_write_lock_and_leaves_the_connection_usable(db_path, monkeypatch, caplog):
    await _make_old_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 20000)"
            " INSERT INTO results (evaluation_id, prompt_text, model, adapter, latency_ms, success)"
            " SELECT 'e2', 'hi', 'm', 'mock', 1.0, 1 FROM n"
        )
    conn.close()
    monkeypatch.setattr(database, "_SQLITE_BUILD_SECONDS", -1)
    engine = await database.init_db()
    assert "interrupted" in caplog.text
    assert not _has_index(db_path)

    # Another process can write at once, and this engine is not held to the build limits.
    writer = sqlite3.connect(db_path, timeout=0)
    writer.execute("UPDATE results SET model = 'x' WHERE evaluation_id = 'e1'")
    writer.commit()
    writer.close()
    async with engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() == 5000
        assert (await conn.execute(text("SELECT count(*) FROM results WHERE model <> 'y'"))).scalar() == 20001
    await engine.dispose()


async def test_locked_database_does_not_make_init_db_wait(db_path, monkeypatch):
    await _make_old_db(db_path)
    writer = sqlite3.connect(db_path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        start = time.monotonic()
        await _init()
        # The default busy timeout would make this 5 s.
        assert time.monotonic() - start < 4
    finally:
        writer.close()
    assert not _has_index(db_path)
