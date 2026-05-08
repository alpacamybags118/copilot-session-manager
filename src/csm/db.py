"""SQLite-backed inbox for AI sessions discovered on the local machine."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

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


def connect(db_path: Path = DEFAULT_DB_PATH, *, check_same_thread: bool = True) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    return conn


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
