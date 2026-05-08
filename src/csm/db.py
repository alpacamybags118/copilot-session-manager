"""SQLite-backed inbox for AI sessions discovered on the local machine."""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

log = logging.getLogger("csm.db")

DEFAULT_DB_PATH = Path(
    os.environ.get("CSM_DB", Path.home() / ".local/share/csm/inbox.db")
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id              TEXT PRIMARY KEY,
    source          TEXT NOT NULL,
    native_id       TEXT NOT NULL,
    workspace       TEXT,
    title           TEXT,
    status          TEXT,
    message_count   INTEGER DEFAULT 0,
    created_at      INTEGER,
    last_activity   INTEGER,
    source_path     TEXT,
    source_mtime    INTEGER,
    archived        INTEGER DEFAULT 0,
    extra_json      TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_last_activity ON sessions(last_activity DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_source        ON sessions(source);
CREATE INDEX IF NOT EXISTS idx_sessions_workspace     ON sessions(workspace);

CREATE TABLE IF NOT EXISTS messages (
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    role            TEXT NOT NULL,
    text            TEXT,
    timestamp       INTEGER,
    PRIMARY KEY (session_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp DESC);
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    session_id UNINDEXED,
    role UNINDEXED,
    content='messages',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text, session_id, role)
    SELECT new.rowid, new.text, new.session_id, new.role
    WHERE new.text IS NOT NULL;
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, session_id, role)
    SELECT 'delete', old.rowid, old.text, old.session_id, old.role
    WHERE old.text IS NOT NULL;
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, session_id, role)
    SELECT 'delete', old.rowid, old.text, old.session_id, old.role
    WHERE old.text IS NOT NULL;
    INSERT INTO messages_fts(rowid, text, session_id, role)
    SELECT new.rowid, new.text, new.session_id, new.role
    WHERE new.text IS NOT NULL;
END;
"""


def connect(db_path: Path | None = None, *, check_same_thread: bool = True) -> sqlite3.Connection:
    if db_path is None:
        db_path = Path(os.environ.get("CSM_DB", DEFAULT_DB_PATH))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    _ensure_messages_fts(conn)
    return conn


def _ensure_messages_fts(conn: sqlite3.Connection) -> None:
    try:
        conn.executescript(FTS_SCHEMA)
        if _needs_messages_fts_backfill(conn):
            # External-content FTS5: 'rebuild' reads from `messages` and
            # populates the index. Plain INSERTs leave the docsize table
            # populated but the term index empty, which breaks MATCH.
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
            conn.commit()
    except sqlite3.OperationalError as exc:
        if _fts5_missing(exc):
            log.warning("FTS5 unavailable; message search disabled: %s", exc)
            return
        raise


def _needs_messages_fts_backfill(conn: sqlite3.Connection) -> bool:
    message_count = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    if message_count == 0:
        return False
    # Probe the FTS index shadow table for any indexed terms. If it's empty
    # while `messages` has rows, the index needs (re)building. We can't rely
    # on `COUNT(*) FROM messages_fts` — that reads docsize, which an earlier
    # broken backfill populated even though the term index stayed empty.
    indexed = conn.execute(
        "SELECT 1 FROM messages_fts_idx LIMIT 1"
    ).fetchone()
    return indexed is None


def _fts5_missing(exc: sqlite3.OperationalError) -> bool:
    return "fts5" in str(exc).lower()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def upsert_session(conn: sqlite3.Connection, row: dict) -> None:
    cols = [
        "id", "source", "native_id", "workspace", "title", "status",
        "message_count", "created_at", "last_activity",
        "source_path", "source_mtime", "extra_json",
    ]
    values = [row.get(c) for c in cols]
    placeholders = ",".join(["?"] * len(cols))
    updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "id")
    conn.execute(
        f"INSERT INTO sessions ({','.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        values,
    )


def replace_messages(conn: sqlite3.Connection, session_id: str, messages: list[dict]) -> None:
    conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
    if not messages:
        return
    conn.executemany(
        "INSERT INTO messages (session_id, seq, role, text, timestamp) VALUES (?, ?, ?, ?, ?)",
        [
            (session_id, i, m.get("role", "unknown"), m.get("text"), m.get("timestamp"))
            for i, m in enumerate(messages)
        ],
    )


def get_known_mtime(conn: sqlite3.Connection, source_path: str) -> Optional[int]:
    cur = conn.execute("SELECT source_mtime FROM sessions WHERE source_path = ?", (source_path,))
    row = cur.fetchone()
    return row["source_mtime"] if row else None
