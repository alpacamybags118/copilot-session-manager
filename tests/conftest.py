"""Shared pytest fixtures."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from csm import db as db_module


@pytest.fixture
def tmp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Per-test isolated SQLite DB.

    Patches `db.DEFAULT_DB_PATH` and the `CSM_DB` env var so any code that
    calls `db.connect()` without args lands on a fresh database.
    """
    db_path = tmp_path / "inbox.db"
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setenv("CSM_DB", str(db_path))
    return db_path


@pytest.fixture
def conn(tmp_db: Path):
    """A connection to a freshly-initialized inbox DB."""
    c = db_module.connect(tmp_db)
    yield c
    c.close()


def insert_session(conn, *, id="s1", source="copilot_cli", native_id=None,
                   workspace="/tmp/repo", title="t", message_count=0,
                   created_at=1_700_000_000, last_activity=1_700_000_100,
                   source_path="/tmp/foo", source_mtime=1_700_000_100,
                   extra_json=None):
    """Helper for tests to upsert a session row with sensible defaults."""
    db_module.upsert_session(conn, {
        "id": id, "source": source, "native_id": native_id or id,
        "workspace": workspace, "title": title, "status": "idle",
        "message_count": message_count, "created_at": created_at,
        "last_activity": last_activity, "source_path": source_path,
        "source_mtime": source_mtime, "extra_json": extra_json,
    })
    conn.commit()


def insert_messages(conn, session_id: str, messages: list[dict]):
    db_module.replace_messages(conn, session_id, messages)
    conn.commit()
