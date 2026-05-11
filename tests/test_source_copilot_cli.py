from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from csm.sources.copilot_cli import CopilotCliSource, _parse_iso


def _write_jsonl(path: Path, events: list[dict] | None = None, *, raw_lines: list[str] | None = None) -> None:
    lines: list[str] = []
    if events:
        lines.extend(json.dumps(event) for event in events)
    if raw_lines:
        lines.extend(raw_lines)
    text = "\n".join(lines)
    if lines:
        text += "\n"
    path.write_text(text, encoding="utf-8")


def _create_store_db(path: Path, *, sessions: list[tuple], turns: list[tuple]) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE sessions ("
            "id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, branch TEXT, "
            "summary TEXT, created_at TEXT, updated_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE turns ("
            "session_id TEXT, turn_index INTEGER, user_message TEXT, "
            "assistant_response TEXT, timestamp TEXT)"
        )
        conn.executemany(
            "INSERT INTO sessions (id, cwd, repository, branch, summary, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            sessions,
        )
        conn.executemany(
            "INSERT INTO turns (session_id, turn_index, user_message, assistant_response, timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            turns,
        )
        conn.commit()
    finally:
        conn.close()


def test_parse_iso_returns_int() -> None:
    expected = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())

    assert _parse_iso("2024-01-01T00:00:00Z") == expected
    assert _parse_iso(None) is None
    assert _parse_iso("not-a-timestamp") is None


def test_parse_iso_handles_nanosecond_precision() -> None:
    result = _parse_iso("2026-01-01T12:00:00.123456789Z")

    assert isinstance(result, int)


def test_is_available_false_when_neither_exists(tmp_path: Path) -> None:
    source = CopilotCliSource(root=tmp_path / "nope")

    assert source.is_available() is False


def test_is_available_true_when_dir_exists(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    root.mkdir()

    source = CopilotCliSource(root=root)

    assert source.is_available() is True


def test_discover_legacy_jsonl_basic(tmp_path: Path) -> None:
    session_file = tmp_path / "abc.jsonl"
    _write_jsonl(
        session_file,
        [
            {
                "type": "session.start",
                "timestamp": "2024-01-01T00:00:00Z",
                "data": {"cwd": "/repo/project"},
            },
            {
                "type": "user.message",
                "timestamp": "2024-01-01T00:00:10Z",
                "data": {"content": "How do I test this?"},
            },
            {
                "type": "assistant.message",
                "timestamp": "2024-01-01T00:00:11Z",
                "data": {"content": "Use pytest."},
            },
        ],
    )

    sessions = list(CopilotCliSource(root=tmp_path).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.native_id == "abc"
    assert session.workspace == "/repo/project"
    assert session.title == "How do I test this?"
    assert session.message_count == 1
    assert session.messages == [
        {"role": "user", "text": "How do I test this?", "timestamp": 1704067210},
        {"role": "assistant", "text": "Use pytest.", "timestamp": 1704067211},
    ]


def test_discover_legacy_handles_malformed_lines(tmp_path: Path) -> None:
    session_file = tmp_path / "broken.jsonl"
    _write_jsonl(
        session_file,
        [
            {
                "type": "session.start",
                "timestamp": "2024-01-01T00:00:00Z",
                "data": {"cwd": "/repo/project"},
            }
        ],
        raw_lines=["this is not json"],
    )

    sessions = list(CopilotCliSource(root=tmp_path).discover())

    assert len(sessions) == 1
    assert sessions[0].native_id == "broken"
    assert sessions[0].workspace == "/repo/project"
    assert sessions[0].messages == []


def test_discover_legacy_handles_empty_file(tmp_path: Path) -> None:
    session_file = tmp_path / "empty.jsonl"
    session_file.write_text("", encoding="utf-8")

    sessions = list(CopilotCliSource(root=tmp_path).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.native_id == "empty"
    assert session.message_count == 0
    assert session.messages == []
    assert session.title is None


def test_discover_db_format(tmp_path: Path) -> None:
    store_db = tmp_path / "session-store.db"
    _create_store_db(
        store_db,
        sessions=[
            (
                "db-1",
                "/repo/db",
                "owner/repo",
                "main",
                "Database summary",
                "2024-01-01T00:00:00Z",
                "2024-01-01T00:00:30Z",
            )
        ],
        turns=[
            ("db-1", 0, "Question one", "Answer one", "2024-01-01T00:00:10Z"),
            ("db-1", 1, "Question two", "Answer two", "2024-01-01T00:00:20Z"),
        ],
    )

    sessions = list(CopilotCliSource(root=tmp_path / "session-state").discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.native_id == "db-1"
    assert session.workspace == "/repo/db"
    assert session.title == "Database summary"
    assert session.message_count == 2
    assert session.messages == [
        {"role": "user", "text": "Question one", "timestamp": 1704067210},
        {"role": "assistant", "text": "Answer one", "timestamp": 1704067210},
        {"role": "user", "text": "Question two", "timestamp": 1704067220},
        {"role": "assistant", "text": "Answer two", "timestamp": 1704067220},
    ]


def test_discover_db_uses_session_dir_mtime_when_available(tmp_path: Path) -> None:
    root = tmp_path / "session-state"
    root.mkdir()
    store_db = tmp_path / "session-store.db"
    _create_store_db(
        store_db,
        sessions=[
            (
                "db-2",
                "/repo/db",
                "owner/repo",
                "main",
                None,
                "2024-01-01T00:00:00Z",
                "2024-01-01T00:00:30Z",
            )
        ],
        turns=[("db-2", 0, "Fallback title", "Answer", "2024-01-01T00:00:10Z")],
    )
    session_dir = root / "db-2"
    session_dir.mkdir()
    child = session_dir / "events.jsonl"
    child.write_text("{}\n", encoding="utf-8")
    os.utime(session_dir, (1_700_000_100, 1_700_000_100))
    os.utime(child, (1_700_000_500, 1_700_000_500))

    sessions = list(CopilotCliSource(root=root).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.source_path == session_dir
    assert session.source_mtime == 1_700_000_500
    assert session.title == "Fallback title"


def test_discover_legacy_skipped_if_id_already_seen_from_db(tmp_path: Path) -> None:
    root = tmp_path / "session-state"
    root.mkdir()
    store_db = tmp_path / "session-store.db"
    _create_store_db(
        store_db,
        sessions=[
            (
                "shared",
                "/repo/db",
                "owner/repo",
                "main",
                "DB wins",
                "2024-01-01T00:00:00Z",
                "2024-01-01T00:00:30Z",
            )
        ],
        turns=[("shared", 0, "DB question", "DB answer", "2024-01-01T00:00:10Z")],
    )
    _write_jsonl(
        root / "shared.jsonl",
        [
            {
                "type": "user.message",
                "timestamp": "2024-01-01T00:00:10Z",
                "data": {"content": "Legacy title"},
            }
        ],
    )

    sessions = list(CopilotCliSource(root=root).discover())

    assert len(sessions) == 1
    assert sessions[0].title == "DB wins"
    assert sessions[0].messages[0]["text"] == "DB question"


def test_discover_db_corrupted_does_not_crash(tmp_path: Path) -> None:
    store_db = tmp_path / "session-store.db"
    store_db.write_bytes(b"not-a-sqlite-database")

    sessions = list(CopilotCliSource(root=tmp_path / "session-state").discover())

    assert sessions == []


def test_discover_db_session_with_no_turns_falls_back_to_events_jsonl(tmp_path: Path) -> None:
    """/research and other slash-command sessions never populate the
    `turns` table. They must still surface with messages parsed from the
    per-session events.jsonl."""
    root = tmp_path / "session-state"
    root.mkdir()
    sess_dir = root / "research-sid"
    sess_dir.mkdir()
    _write_jsonl(
        sess_dir / "events.jsonl",
        [
            {
                "type": "session.start",
                "timestamp": "2024-02-02T00:00:00Z",
                "data": {"context": {"cwd": "/tmp/repo"}},
            },
            {
                "type": "user.message",
                "timestamp": "2024-02-02T00:00:05Z",
                "data": {"content": "Researching: deep dive on X"},
            },
            {
                "type": "assistant.message",
                "timestamp": "2024-02-02T00:00:10Z",
                "data": {"content": "Investigating now."},
            },
        ],
    )
    store_db = tmp_path / "session-store.db"
    _create_store_db(
        store_db,
        sessions=[(
            "research-sid", "/tmp/repo", None, None,
            "Researching: deep dive on X",
            "2024-02-02T00:00:00Z", "2024-02-02T00:00:10Z",
        )],
        turns=[],  # the key bit: no turns
    )

    sessions = list(CopilotCliSource(root=root).discover())

    assert len(sessions) == 1
    s = sessions[0]
    assert s.message_count == 1  # one user message from events.jsonl
    assert len(s.messages) == 2
    assert s.messages[0]["role"] == "user"
    assert s.messages[0]["text"] == "Researching: deep dive on X"
    assert s.messages[1]["role"] == "assistant"


def test_discover_db_session_with_turns_does_not_fall_back(tmp_path: Path) -> None:
    """If the turns table has data we should use it (don't double-count from events.jsonl)."""
    root = tmp_path / "session-state"
    root.mkdir()
    sess_dir = root / "normal-sid"
    sess_dir.mkdir()
    _write_jsonl(
        sess_dir / "events.jsonl",
        [
            {"type": "user.message", "timestamp": "2024-02-02T00:00:05Z",
             "data": {"content": "from events"}},
        ],
    )
    store_db = tmp_path / "session-store.db"
    _create_store_db(
        store_db,
        sessions=[(
            "normal-sid", "/tmp/repo", None, None,
            "Title", "2024-02-02T00:00:00Z", "2024-02-02T00:00:10Z",
        )],
        turns=[("normal-sid", 0, "from turns", "answer", "2024-02-02T00:00:10Z")],
    )

    sessions = list(CopilotCliSource(root=root).discover())

    assert len(sessions) == 1
    texts = [m["text"] for m in sessions[0].messages]
    assert "from turns" in texts
    assert "from events" not in texts
