import logging
import sqlite3

import pytest
from sqlalchemy import select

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


async def test_existing_database_gains_results_index(db_path):
    await _make_old_db(db_path)
    await _init()
    await _init()
    plan = _query(db_path, "EXPLAIN QUERY PLAN SELECT * FROM results WHERE evaluation_id IN ('e1')")
    assert INDEX in plan[0][3]
    assert _query(db_path, "SELECT evaluation_id, prompt_text FROM results") == [("e1", "hi")]


async def test_locked_database_still_opens_and_index_is_retried_later(db_path, monkeypatch, caplog):
    await _make_old_db(db_path)
    monkeypatch.setattr(database, "DATABASE_URL", f"{database.DATABASE_URL}?timeout=0")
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
