"""Polling watcher: scan all sources, upsert into SQLite, repeat."""
from __future__ import annotations

import json
import logging
import time
from typing import Iterable

from . import db
from .sources import ALL_SOURCES, Source
from .sources.base import DiscoveredSession

log = logging.getLogger("csm.watcher")


def scan_once(conn, sources: Iterable[Source]) -> tuple[int, int]:
    """Return (seen, updated)."""
    seen = updated = 0
    with db.transaction(conn):
        for src in sources:
            try:
                if not src.is_available():
                    continue
                for session in src.discover():
                    seen += 1
                    known_mtime = db.get_known_mtime(conn, str(session.source_path))
                    if known_mtime is not None and known_mtime >= session.source_mtime:
                        continue
                    _persist(conn, session)
                    updated += 1
            except Exception:
                log.exception("source scan failed: %s", getattr(src, "name", type(src).__name__))
    return seen, updated


def _persist(conn, s: DiscoveredSession) -> None:
    db.upsert_session(conn, {
        "id": s.id,
        "source": s.source,
        "native_id": s.native_id,
        "workspace": s.workspace,
        "title": s.title,
        "status": s.status,
        "message_count": s.message_count,
        "created_at": s.created_at,
        "last_activity": s.last_activity,
        "source_path": str(s.source_path),
        "source_mtime": s.source_mtime,
        "extra_json": json.dumps(s.extra) if s.extra else None,
    })
    if s.messages:
        db.replace_messages(conn, s.id, s.messages)


def watch(interval: float = 5.0) -> None:
    conn = db.connect()
    sources = [cls() for cls in ALL_SOURCES]
    log.info("watching %d sources every %.1fs", len(sources), interval)
    while True:
        try:
            seen, updated = scan_once(conn, sources)
            log.info("scan: %d seen, %d updated", seen, updated)
        except Exception:
            log.exception("scan failed")
        time.sleep(interval)
