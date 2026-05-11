"""Discover Copilot CLI sessions.

The CLI's storage layout has evolved:

- Legacy: `~/.copilot/session-state/<id>.jsonl` — per-session event stream.
- Current: `~/.copilot/session-store.db` (global SQLite) holding `sessions`
  and `turns` tables, plus per-session directories at
  `~/.copilot/session-state/<id>/{workspace.yaml, events.jsonl, ...}`.

We prefer the global DB because it has summaries (titles), full turn history,
and `updated_at` timestamps in one place. Legacy `.jsonl` files are still
parsed for backward compatibility.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .base import DiscoveredSession, Source


def _parse_iso(ts: Optional[str]) -> Optional[int]:
    if not ts:
        return None
    s = ts.replace("Z", "+00:00")
    # Trim sub-second precision past microseconds (Go can emit 9 digits).
    if "." in s:
        head, _, tail = s.partition(".")
        if "+" in tail or "-" in tail[1:]:
            sep = "+" if "+" in tail else "-"
            frac, _, tz = tail.partition(sep)
            s = f"{head}.{frac[:6]}{sep}{tz}"
        else:
            s = f"{head}.{tail[:6]}"
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return None


def _parse_events_jsonl(path: Path) -> dict:
    """Parse a copilot CLI ``events.jsonl`` stream into normalized fields.

    Returns a dict with keys ``messages`` (list of {role,text,timestamp}),
    ``message_count`` (count of user messages), ``title``, ``workspace``,
    ``created_at``, ``last_activity``. Used both by the legacy top-level
    ``*.jsonl`` reader and as a fallback when the global session-store
    DB has a session row but no ``turns`` (e.g. /research and other
    slash-command flows that bypass the turns table).
    """
    created_at: Optional[int] = None
    last_activity: Optional[int] = None
    workspace: Optional[str] = None
    title: Optional[str] = None
    message_count = 0
    messages: list[dict] = []

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = evt.get("type")
            ts = _parse_iso(evt.get("timestamp"))
            if ts:
                last_activity = ts
            if etype == "session.start":
                created_at = ts
                data = evt.get("data") or {}
                ctx = data.get("context") or {}
                workspace = ctx.get("cwd") or data.get("cwd") or workspace
            elif etype == "user.message":
                text = (evt.get("data") or {}).get("content")
                if text and not title:
                    title = text.strip().splitlines()[0][:120]
                messages.append({"role": "user", "text": text, "timestamp": ts})
                message_count += 1
            elif etype in ("assistant.message", "model.response"):
                data = evt.get("data") or {}
                text = data.get("content") or data.get("text")
                messages.append({"role": "assistant", "text": text, "timestamp": ts})

    return {
        "messages": messages,
        "message_count": message_count,
        "title": title,
        "workspace": workspace,
        "created_at": created_at,
        "last_activity": last_activity,
    }


class CopilotCliSource(Source):
    name = "copilot_cli"

    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else Path.home() / ".copilot/session-state"
        self.store_db = (self.root.parent / "session-store.db") if root is None \
            else (self.root.parent / "session-store.db")

    def is_available(self) -> bool:
        return self.root.is_dir() or self.store_db.is_file()

    def discover(self) -> Iterable[DiscoveredSession]:
        seen_ids: set[str] = set()
        if self.store_db.is_file():
            try:
                yield from self._discover_from_db(seen_ids)
            except sqlite3.Error:
                pass
        if self.root.is_dir():
            for jsonl in self.root.glob("*.jsonl"):
                if jsonl.stem in seen_ids:
                    continue
                try:
                    yield self._parse_legacy(jsonl)
                    seen_ids.add(jsonl.stem)
                except (OSError, json.JSONDecodeError):
                    continue

    # ── new format ───────────────────────────────────────────────────────────

    def _discover_from_db(self, seen_ids: set[str]) -> Iterable[DiscoveredSession]:
        # Open read-only via URI so a concurrent CLI write can't be blocked.
        uri = f"file:{self.store_db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            sess_rows = conn.execute(
                "SELECT id, cwd, repository, branch, summary, created_at, updated_at "
                "FROM sessions"
            ).fetchall()
            for s in sess_rows:
                sid = s["id"]
                seen_ids.add(sid)
                yield self._build_from_db(conn, s)
        finally:
            conn.close()

    def _build_from_db(self, conn: sqlite3.Connection, s: sqlite3.Row) -> DiscoveredSession:
        sid = s["id"]
        turns = conn.execute(
            "SELECT turn_index, user_message, assistant_response, timestamp "
            "FROM turns WHERE session_id = ? ORDER BY turn_index",
            (sid,),
        ).fetchall()

        messages: list[dict] = []
        last_turn_ts: Optional[int] = None
        for t in turns:
            ts = _parse_iso(t["timestamp"])
            if ts:
                last_turn_ts = ts
            if t["user_message"]:
                messages.append({"role": "user", "text": t["user_message"], "timestamp": ts})
            if t["assistant_response"]:
                messages.append({"role": "assistant", "text": t["assistant_response"], "timestamp": ts})

        sess_dir = self.root / sid

        # The `turns` table only captures plain prompts. Slash-command flows
        # like /research write to the per-session events.jsonl but never
        # populate `turns`, so we'd otherwise show message_count=0 and
        # hide the session by default. Fall back to events.jsonl in that
        # case so /research, /clear-resumed, etc. still surface.
        if not messages:
            events_path = sess_dir / "events.jsonl"
            if events_path.is_file():
                try:
                    parsed = _parse_events_jsonl(events_path)
                    messages = parsed["messages"]
                    if parsed["last_activity"]:
                        last_turn_ts = parsed["last_activity"]
                except OSError:
                    pass

        title = s["summary"] or None
        if not title:
            for m in messages:
                if m["role"] == "user" and m["text"]:
                    title = m["text"].strip().splitlines()[0][:120]
                    break

        created_at = _parse_iso(s["created_at"])
        last_activity = _parse_iso(s["updated_at"]) or last_turn_ts

        # Use the per-session directory as source_path when present so
        # mtime-based change detection still works against a real file.
        source_path: Path
        source_mtime: int
        if sess_dir.is_dir():
            # Pick the freshest mtime across the dir's contents so we re-ingest
            # whenever any file within it is touched.
            try:
                mtimes = [sess_dir.stat().st_mtime]
                for child in sess_dir.iterdir():
                    try:
                        mtimes.append(child.stat().st_mtime)
                    except OSError:
                        pass
                source_mtime = int(max(mtimes))
            except OSError:
                source_mtime = int(last_activity or 0)
            source_path = sess_dir
        else:
            # Synthetic path — DB-only session (e.g., archived).
            source_path = Path(f"copilot-cli-db://{sid}")
            source_mtime = int(last_activity or 0)

        # Workspace is just the cwd so the opener can launch it directly;
        # branch goes into extra for display/logic that needs it.
        ws = s["cwd"] or s["repository"]

        return DiscoveredSession(
            source="copilot_cli",
            native_id=sid,
            source_path=source_path,
            source_mtime=source_mtime,
            workspace=ws,
            title=title,
            status="idle",
            created_at=created_at,
            last_activity=last_activity,
            message_count=len([m for m in messages if m["role"] == "user"]),
            messages=messages,
            extra={"repository": s["repository"], "branch": s["branch"]},
        )

    # ── legacy format ────────────────────────────────────────────────────────

    @staticmethod
    def _parse_legacy(path: Path) -> DiscoveredSession:
        stat = path.stat()
        parsed = _parse_events_jsonl(path)
        return DiscoveredSession(
            source="copilot_cli",
            native_id=path.stem,
            source_path=path,
            source_mtime=int(stat.st_mtime),
            workspace=parsed["workspace"],
            title=parsed["title"],
            status="idle",
            created_at=parsed["created_at"],
            last_activity=parsed["last_activity"],
            message_count=parsed["message_count"],
            messages=parsed["messages"],
        )
