from __future__ import annotations

import sqlite3

from csm import search

from .conftest import insert_messages, insert_session


def _insert_search_messages(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    source: str = "copilot_cli",
    workspace: str = "/tmp/repo",
    title: str = "t",
    texts: list[str],
) -> None:
    insert_session(
        conn,
        id=session_id,
        source=source,
        workspace=workspace,
        title=title,
        message_count=len(texts),
        last_activity=1_700_000_100 + len(texts),
        source_path=f"/tmp/{session_id}",
    )
    insert_messages(
        conn,
        session_id,
        [
            {"role": "user", "text": text, "timestamp": 1_700_000_000 + index}
            for index, text in enumerate(texts)
        ],
    )


def test_search_returns_searchhit_dataclass_fields(conn: sqlite3.Connection) -> None:
    _insert_search_messages(
        conn,
        session_id="session-a",
        texts=["alpha unique-token bravo"],
    )

    hits = search.search(conn, "unique-token")

    assert len(hits) == 1
    hit = hits[0]
    assert hit.session_id == "session-a"
    assert hit.source == "copilot_cli"
    assert hit.title == "t"
    assert hit.workspace == "/tmp/repo"
    assert hit.role == "user"
    assert "<<unique-token>>" in hit.snippet
    assert isinstance(hit.rank, float)
    assert hit.last_activity is not None


def test_search_empty_query_raises_value_error(conn: sqlite3.Connection) -> None:
    try:
        search.search(conn, "   ")
    except ValueError:
        return
    raise AssertionError("expected ValueError for empty query")


def test_search_zero_limit_returns_empty(conn: sqlite3.Connection) -> None:
    _insert_search_messages(conn, session_id="session-a", texts=["limittest"])

    assert search.search(conn, "limittest", limit=0) == []


def test_search_filters_by_source(conn: sqlite3.Connection) -> None:
    _insert_search_messages(
        conn,
        session_id="cli-session",
        source="copilot_cli",
        texts=["shared term"],
    )
    _insert_search_messages(
        conn,
        session_id="other-session",
        source="other_source",
        texts=["shared term"],
    )

    hits = search.search(conn, "shared", source="copilot_cli")

    assert [hit.session_id for hit in hits] == ["cli-session"]


def test_search_filters_by_workspace_substring(conn: sqlite3.Connection) -> None:
    _insert_search_messages(
        conn,
        session_id="foo-session",
        workspace="/workspaces/foo-repo",
        texts=["workspace match"],
    )
    _insert_search_messages(
        conn,
        session_id="bar-session",
        workspace="/workspaces/bar-repo",
        texts=["workspace match"],
    )

    hits = search.search(conn, "workspace", workspace="foo")

    assert [hit.session_id for hit in hits] == ["foo-session"]


def test_search_special_chars_in_query_no_crash(conn: sqlite3.Connection) -> None:
    _insert_search_messages(
        conn,
        session_id="session-a",
        texts=['hello world', 'parens test', 'quote"thing'],
    )

    for query in ["hello: world?", "(parens) test", 'quote"thing']:
        hits = search.search(conn, query)
        assert isinstance(hits, list)


def test_search_fts_expression_passthrough(conn: sqlite3.Connection) -> None:
    _insert_search_messages(conn, session_id="cats", texts=["cat"])
    _insert_search_messages(conn, session_id="dogs", texts=["dog"])

    hits = search.search(conn, "cat OR dog")

    assert {hit.session_id for hit in hits} == {"cats", "dogs"}


def test_search_fts_expression_fallback_on_parse_error(conn: sqlite3.Connection) -> None:
    _insert_search_messages(conn, session_id="session-a", texts=["literal cat AND token"])

    hits = search.search(conn, "cat AND")

    assert [hit.session_id for hit in hits] == ["session-a"]
    assert "<<cat AND>>" in hits[0].snippet


def test_search_results_ordered_by_rank(conn: sqlite3.Connection) -> None:
    _insert_search_messages(conn, session_id="weak", texts=["ranktest"])
    _insert_search_messages(conn, session_id="strong", texts=["ranktest ranktest ranktest"])

    hits = search.search(conn, "ranktest")

    assert len(hits) >= 2
    assert [hit.rank for hit in hits] == sorted(hit.rank for hit in hits)


def test_search_limit_caps_results(conn: sqlite3.Connection) -> None:
    _insert_search_messages(
        conn,
        session_id="session-a",
        texts=[f"limittest {index}" for index in range(10)],
    )

    hits = search.search(conn, "limittest", limit=3)

    assert len(hits) == 3


def test_search_includes_unicode(conn: sqlite3.Connection) -> None:
    _insert_search_messages(conn, session_id="session-a", texts=["contains 日本語 token"])

    hits = search.search(conn, "日本語")

    assert [hit.session_id for hit in hits] == ["session-a"]


def test_search_only_matches_text_column(conn: sqlite3.Connection) -> None:
    _insert_search_messages(
        conn,
        session_id="session-a",
        title="findme",
        texts=["other"],
    )

    assert search.search(conn, "findme") == []
