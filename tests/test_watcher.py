from __future__ import annotations

from pathlib import Path

from csm.sources.base import DiscoveredSession, Source
from csm.watcher import scan_once


class FixedSource(Source):
    name = "fixed"

    def __init__(self, sessions: list[DiscoveredSession], *, available: bool = True):
        self._sessions = sessions
        self._available = available

    def is_available(self) -> bool:
        return self._available

    def discover(self):
        yield from self._sessions


class ErrorSource(Source):
    name = "error"

    def is_available(self) -> bool:
        return True

    def discover(self):
        raise RuntimeError("boom")


def _session(
    tmp_path: Path,
    native_id: str,
    *,
    source_mtime: int,
    title: str = "title",
    messages: list[dict] | None = None,
) -> DiscoveredSession:
    return DiscoveredSession(
        source="fake",
        native_id=native_id,
        source_path=tmp_path / f"{native_id}.json",
        source_mtime=source_mtime,
        workspace="/repo/workspace",
        title=title,
        status="idle",
        created_at=1_700_000_000,
        last_activity=1_700_000_100,
        message_count=len([m for m in (messages or []) if m.get("role") == "user"]),
        messages=messages or [],
    )


def test_scan_once_inserts_new_sessions(conn, tmp_path: Path) -> None:
    source = FixedSource([
        _session(tmp_path, "one", source_mtime=10),
        _session(tmp_path, "two", source_mtime=20),
    ])

    seen, updated = scan_once(conn, [source])

    assert (seen, updated) == (2, 2)
    assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 2


def test_scan_once_skips_unchanged_via_mtime(conn, tmp_path: Path) -> None:
    source = FixedSource([_session(tmp_path, "same", source_mtime=10)])

    assert scan_once(conn, [source]) == (1, 1)
    assert scan_once(conn, [source]) == (1, 0)


def test_scan_once_picks_up_changed_mtime(conn, tmp_path: Path) -> None:
    first = FixedSource([
        _session(
            tmp_path,
            "same",
            source_mtime=10,
            title="old title",
            messages=[
                {"role": "user", "text": "old question", "timestamp": 10},
                {"role": "assistant", "text": "old answer", "timestamp": 11},
            ],
        )
    ])
    second = FixedSource([
        _session(
            tmp_path,
            "same",
            source_mtime=20,
            title="new title",
            messages=[
                {"role": "user", "text": "new question", "timestamp": 20},
                {"role": "assistant", "text": "new answer", "timestamp": 21},
            ],
        )
    ])

    assert scan_once(conn, [first]) == (1, 1)
    assert scan_once(conn, [second]) == (1, 1)

    row = conn.execute("SELECT title, source_mtime FROM sessions WHERE id = ?", ("fake:same",)).fetchone()
    assert dict(row) == {"title": "new title", "source_mtime": 20}
    messages = conn.execute(
        "SELECT role, text, timestamp FROM messages WHERE session_id = ? ORDER BY seq",
        ("fake:same",),
    ).fetchall()
    assert [tuple(message) for message in messages] == [
        ("user", "new question", 20),
        ("assistant", "new answer", 21),
    ]


def test_scan_once_handles_source_error(conn, tmp_path: Path) -> None:
    good = FixedSource([_session(tmp_path, "ok", source_mtime=10)])

    seen, updated = scan_once(conn, [ErrorSource(), good])

    assert (seen, updated) == (1, 1)
    assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1


def test_scan_once_persists_messages(conn, tmp_path: Path) -> None:
    source = FixedSource([
        _session(
            tmp_path,
            "with-messages",
            source_mtime=10,
            messages=[
                {"role": "user", "text": "hello", "timestamp": 10},
                {"role": "assistant", "text": "world", "timestamp": 11},
            ],
        )
    ])

    scan_once(conn, [source])

    messages = conn.execute(
        "SELECT role, text, timestamp FROM messages WHERE session_id = ? ORDER BY seq",
        ("fake:with-messages",),
    ).fetchall()
    assert [tuple(message) for message in messages] == [
        ("user", "hello", 10),
        ("assistant", "world", 11),
    ]
