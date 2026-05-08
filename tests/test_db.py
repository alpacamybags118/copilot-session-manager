from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from csm import db

from .conftest import insert_messages, insert_session


def _object_names(conn: sqlite3.Connection, object_type: str) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = ?",
        (object_type,),
    ).fetchall()
    return {row[0] for row in rows}


def test_connect_creates_schema(tmp_db: Path) -> None:
    conn = db.connect(tmp_db)
    try:
        tables = _object_names(conn, "table")
        triggers = _object_names(conn, "trigger")
    finally:
        conn.close()

    assert {"sessions", "messages", "messages_fts"} <= tables
    assert {"messages_ai", "messages_ad", "messages_au"} <= triggers


def test_pragmas_set(tmp_db: Path) -> None:
    conn = db.connect(tmp_db)
    try:
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()

    assert foreign_keys == 1
    assert str(journal_mode).lower() == "wal"


def test_upsert_session_insert_and_update(conn: sqlite3.Connection) -> None:
    insert_session(conn, id="session-1", title="first", last_activity=10)

    row = conn.execute(
        "SELECT title, last_activity FROM sessions WHERE id = ?",
        ("session-1",),
    ).fetchone()
    assert row["title"] == "first"
    assert row["last_activity"] == 10

    db.upsert_session(
        conn,
        {
            "id": "session-1",
            "source": "copilot_cli",
            "native_id": "session-1",
            "workspace": "/tmp/repo",
            "title": "updated",
            "status": "idle",
            "message_count": 0,
            "created_at": 1_700_000_000,
            "last_activity": 99,
            "source_path": "/tmp/foo",
            "source_mtime": 1_700_000_100,
            "extra_json": None,
        },
    )
    conn.commit()

    count = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
    updated = conn.execute(
        "SELECT title, last_activity FROM sessions WHERE id = ?",
        ("session-1",),
    ).fetchone()

    assert count == 1
    assert updated["title"] == "updated"
    assert updated["last_activity"] == 99


def test_replace_messages_clears_then_inserts(conn: sqlite3.Connection) -> None:
    insert_session(conn, id="session-a")
    insert_messages(
        conn,
        "session-a",
        [
            {"role": "user", "text": "one", "timestamp": 1},
            {"role": "assistant", "text": "two", "timestamp": 2},
            {"role": "user", "text": "three", "timestamp": 3},
        ],
    )

    db.replace_messages(
        conn,
        "session-a",
        [
            {"role": "assistant", "text": "new-one", "timestamp": 10},
            {"role": "user", "text": "new-two", "timestamp": 11},
        ],
    )
    conn.commit()

    rows = conn.execute(
        "SELECT seq, role, text, timestamp FROM messages WHERE session_id = ? ORDER BY seq",
        ("session-a",),
    ).fetchall()

    assert [(row["seq"], row["role"], row["text"], row["timestamp"]) for row in rows] == [
        (0, "assistant", "new-one", 10),
        (1, "user", "new-two", 11),
    ]


def test_replace_messages_with_empty_list_clears(conn: sqlite3.Connection) -> None:
    insert_session(conn, id="session-a")
    insert_messages(
        conn,
        "session-a",
        [{"role": "user", "text": "to-clear", "timestamp": 1}],
    )

    db.replace_messages(conn, "session-a", [])
    conn.commit()

    remaining = conn.execute(
        "SELECT count(*) FROM messages WHERE session_id = ?",
        ("session-a",),
    ).fetchone()[0]
    assert remaining == 0


def test_get_known_mtime_returns_int_or_none(conn: sqlite3.Connection) -> None:
    insert_session(conn, id="session-a", source_path="/tmp/known", source_mtime=123)

    assert db.get_known_mtime(conn, "/tmp/known") == 123
    assert db.get_known_mtime(conn, "/tmp/missing") is None


def test_messages_fts_trigger_insert_keeps_index_in_sync(conn: sqlite3.Connection) -> None:
    insert_session(conn, id="session-a")
    insert_messages(
        conn,
        "session-a",
        [{"role": "user", "text": "specificword appears here", "timestamp": 1}],
    )

    matches = conn.execute(
        "SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?",
        ("specificword",),
    ).fetchone()[0]
    assert matches == 1


def test_messages_fts_trigger_delete_removes_from_index(conn: sqlite3.Connection) -> None:
    insert_session(conn, id="session-a")
    insert_messages(
        conn,
        "session-a",
        [{"role": "user", "text": "vanishingword", "timestamp": 1}],
    )

    db.replace_messages(conn, "session-a", [])
    conn.commit()

    matches = conn.execute(
        "SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?",
        ("vanishingword",),
    ).fetchone()[0]
    assert matches == 0


def test_messages_fts_backfill_on_legacy_db(tmp_db: Path) -> None:
    conn = db.connect(tmp_db)
    insert_session(conn, id="session-a")
    insert_messages(
        conn,
        "session-a",
        [
            {"role": "user", "text": "legacytoken once", "timestamp": 1},
            {"role": "assistant", "text": "legacytoken twice", "timestamp": 2},
        ],
    )
    conn.executescript(
        "DROP TABLE messages_fts;"
        "DROP TRIGGER messages_ai;"
        "DROP TRIGGER messages_ad;"
        "DROP TRIGGER messages_au;"
    )
    conn.commit()
    conn.close()

    reconnected = db.connect(tmp_db)
    try:
        tables = _object_names(reconnected, "table")
        triggers = _object_names(reconnected, "trigger")
        matches = reconnected.execute(
            "SELECT count(*) FROM messages_fts WHERE messages_fts MATCH ?",
            ("legacytoken",),
        ).fetchone()[0]
    finally:
        reconnected.close()

    assert "messages_fts" in tables
    assert {"messages_ai", "messages_ad", "messages_au"} <= triggers
    assert matches == 2


def test_transaction_rolls_back_on_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            db.upsert_session(
                conn,
                {
                    "id": "session-a",
                    "source": "copilot_cli",
                    "native_id": "session-a",
                    "workspace": "/tmp/repo",
                    "title": "pending",
                    "status": "idle",
                    "message_count": 0,
                    "created_at": 1,
                    "last_activity": 2,
                    "source_path": "/tmp/foo",
                    "source_mtime": 3,
                    "extra_json": None,
                },
            )
            raise RuntimeError("boom")

    count = conn.execute(
        "SELECT count(*) FROM sessions WHERE id = ?",
        ("session-a",),
    ).fetchone()[0]
    assert count == 0
