from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Optional

__all__ = ["search", "SearchHit"]

_FTS_EXPRESSION_RE = re.compile(r'\b(?:AND|OR|NOT|NEAR)\b|["()]')


@dataclass
class SearchHit:
    session_id: str
    source: str
    title: Optional[str]
    workspace: Optional[str]
    role: str
    snippet: str
    rank: float
    last_activity: Optional[int]


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = 20,
    source: str | None = None,
    workspace: str | None = None,
) -> list[SearchHit]:
    """Search message text with FTS5.

    Queries are treated as a literal phrase unless they already look like an
    FTS expression (boolean operators, quotes, or parentheses). If an explicit
    expression fails to parse, the search falls back to the literal-phrase form.
    """
    query = query.strip()
    if not query:
        raise ValueError("query must not be empty")
    if limit <= 0:
        return []

    _ensure_fts5_available(conn)

    match_query = _prepare_match_query(query)
    sql = (
        "SELECT "
        "messages_fts.session_id AS session_id, "
        "sessions.source AS source, "
        "sessions.title AS title, "
        "sessions.workspace AS workspace, "
        "messages_fts.role AS role, "
        "snippet(messages_fts, 0, '<<', '>>', '…', 16) AS snippet, "
        "bm25(messages_fts) AS rank, "
        "sessions.last_activity AS last_activity "
        "FROM messages_fts "
        "JOIN sessions ON sessions.id = messages_fts.session_id "
        "WHERE messages_fts MATCH ?"
    )
    params: list[object] = [match_query]
    if source:
        sql += " AND sessions.source = ?"
        params.append(source)
    if workspace:
        sql += " AND sessions.workspace LIKE ?"
        params.append(f"%{workspace}%")
    sql += " ORDER BY rank LIMIT ?"
    params.append(limit)

    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if _fts5_missing(exc):
            raise RuntimeError("FTS5 not available in this SQLite build") from exc
        fallback_query = _quote_as_phrase(query)
        if match_query == fallback_query:
            raise
        params[0] = fallback_query
        rows = conn.execute(sql, params).fetchall()

    return [
        SearchHit(
            session_id=row[0],
            source=row[1],
            title=row[2],
            workspace=row[3],
            role=row[4],
            snippet=row[5],
            rank=float(row[6]),
            last_activity=row[7],
        )
        for row in rows
    ]


def _ensure_fts5_available(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.csm_fts5_probe USING fts5(text)")
        conn.execute("DROP TABLE IF EXISTS temp.csm_fts5_probe")
    except sqlite3.OperationalError as exc:
        if _fts5_missing(exc):
            raise RuntimeError("FTS5 not available in this SQLite build") from exc
        raise


def _prepare_match_query(query: str) -> str:
    if _FTS_EXPRESSION_RE.search(query):
        return query
    return _quote_as_phrase(query)


def _quote_as_phrase(query: str) -> str:
    return '"' + query.replace('"', '""') + '"'


def _fts5_missing(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return (
        "no such module: fts5" in message
        or "no such table: messages_fts" in message
    )
