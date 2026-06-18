"""Minimal curses-based TUI: top N most-recent sessions, auto-rescan every 5s.

Stdlib-only (curses) to keep the project zero-dep.

Keys (list view):
    ↑/↓ or j/k   move selection (clears row highlight)
    Enter / o    open the selected session (csm open)
    s            show transcript inline (scrollable pane)
    f            full-text search across all transcripts (FTS5)
    m            send a follow-up message (copilot_cli sessions only)
    N            start a new Copilot CLI session in a new terminal
    r            force rescan
    a            toggle empty-session visibility
    n            toggle macOS notifications (in-TUI beep/flash always on)
    /            filter by title/workspace (Enter to apply, Esc to cancel)
                 (special: type "/help" + Enter to open the help pane)
    ? or h       show this help
    q            quit

Keys (transcript pane):
    ↑/↓/j/k      scroll one line
    PgUp/PgDn    scroll one page
    g/G          jump to top/bottom
    q or Esc     close

Keys (search results pane):
    ↑/↓/j/k      move selection
    Enter / o    open the selected session
    s            show transcript for the selected hit
    q or Esc     close
"""
from __future__ import annotations

import curses
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from . import _md, db
from .opener import new_copilot_cli_session, resolve as resolve_open
from .search import search as fts_search
from .sources import ALL_SOURCES
from .sources.gh_agent import fetch_transcript
from .watcher import scan_once


# Style → curses-attr lookup is built lazily in _main_loop (after start_color),
# stashed on `state["attr_map"]`, and threaded through to the panes. A row whose
# message is rendered as styled segments uses this mapping; tests/direct callers
# that don't supply one fall back to plain attributes (no color, no emphasis).
_DEFAULT_ATTR_MAP: dict[str, int] = {}


REFRESH_HZ = 10
DEFAULT_LIMIT = 200
DEFAULT_SCAN_INTERVAL = 5.0
HIGHLIGHT_TTL = 60.0  # seconds a "new" marker persists before fading

_OSASCRIPT = shutil.which("osascript") if sys.platform == "darwin" else None


def _os_notify(title: str, body: str) -> None:
    """Best-effort native notification; silently no-ops on non-macOS."""
    if not _OSASCRIPT:
        return
    # Escape double-quotes for AppleScript string literals.
    t = (title or "").replace('"', '\\"')
    b = (body or "").replace('"', '\\"')
    script = f'display notification "{b}" with title "{t}"'
    try:
        subprocess.Popen(
            [_OSASCRIPT, "-e", script],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _fmt_ts(ts: Optional[int]) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


class Scanner(threading.Thread):
    """Background worker: runs scan_once on an interval and exposes status."""

    def __init__(self, interval: float):
        super().__init__(daemon=True)
        self.interval = interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        # The connection is shared between the periodic loop and any one-shot
        # threads spawned by trigger(); allow cross-thread use and serialize
        # all access through _scan_lock.
        self._conn = db.connect(check_same_thread=False)
        self._scan_lock = threading.Lock()
        self._sources = [cls() for cls in ALL_SOURCES]
        self.last_run_at: Optional[float] = None
        self.last_result: tuple[int, int] = (0, 0)
        self.last_error: Optional[str] = None
        self.scanning: bool = False
        # Snapshot of (id -> (last_activity, message_count)) from the prior tick,
        # used to detect new sessions and bumped activity. None until first tick
        # completes — first tick never reports anything as "new".
        self._prev_snapshot: Optional[dict[str, tuple[Optional[int], int]]] = None
        # Pending changes for the UI to consume; cleared on consume_changes().
        # Dict so repeated detections coalesce: {id: kind} where kind in
        # {"new", "bumped"}; "new" wins over "bumped".
        self._pending_changes: dict[str, str] = {}

    def run(self) -> None:
        self._tick()
        while not self._stop.wait(self.interval):
            self._tick()

    def _tick(self) -> None:
        with self._scan_lock:
            with self._lock:
                self.scanning = True
            try:
                seen, updated = scan_once(self._conn, self._sources)
                # Snapshot post-scan state for diffing. We only consider rows
                # that the inbox would actually show (non-archived); empty
                # filter is applied UI-side so it isn't relevant here.
                rows = self._conn.execute(
                    "SELECT id, last_activity, message_count "
                    "FROM sessions WHERE archived = 0"
                ).fetchall()
                snap = {r["id"]: (r["last_activity"], r["message_count"]) for r in rows}
                if self._prev_snapshot is not None:
                    changes: dict[str, str] = {}
                    for sid, (la, mc) in snap.items():
                        prev = self._prev_snapshot.get(sid)
                        if prev is None:
                            changes[sid] = "new"
                        else:
                            p_la, p_mc = prev
                            if (la or 0) > (p_la or 0) or mc > p_mc:
                                changes[sid] = "bumped"
                    if changes:
                        with self._lock:
                            for sid, kind in changes.items():
                                # "new" beats a previously-pending "bumped".
                                if kind == "new" or sid not in self._pending_changes:
                                    self._pending_changes[sid] = kind
                self._prev_snapshot = snap
                with self._lock:
                    self.last_result = (seen, updated)
                    self.last_error = None
            except Exception as exc:
                with self._lock:
                    self.last_error = f"{type(exc).__name__}: {exc}"
            finally:
                with self._lock:
                    self.scanning = False
                    self.last_run_at = time.time()

    def consume_changes(self) -> dict[str, str]:
        """Return and clear pending {session_id: 'new'|'bumped'} changes."""
        with self._lock:
            out = self._pending_changes
            self._pending_changes = {}
            return out

    def trigger(self) -> None:
        threading.Thread(target=self._tick, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        with self._lock:
            return {
                "scanning": self.scanning,
                "last_run_at": self.last_run_at,
                "last_result": self.last_result,
                "last_error": self.last_error,
            }


def _fetch_recent(limit: int, include_empty: bool, query: str) -> list[dict]:
    conn = db.connect()
    sql = ("SELECT id, source, native_id, workspace, title, message_count, last_activity "
           "FROM sessions WHERE archived = 0")
    params: list = []
    if not include_empty:
        # gh_agent rows are intentionally message_count=0; don't hide them.
        sql += " AND (message_count > 0 OR source = 'gh_agent')"
    if query:
        sql += " AND (title LIKE ? OR workspace LIKE ?)"
        like = f"%{query}%"
        params.extend([like, like])
    sql += " ORDER BY (last_activity IS NULL), last_activity DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _fetch_messages(session_id: str) -> list[dict]:
    conn = db.connect()
    return [dict(r) for r in conn.execute(
        "SELECT role, text, timestamp FROM messages WHERE session_id = ? ORDER BY seq",
        (session_id,),
    ).fetchall()]


def _maybe_lazy_fetch_transcript(session: dict) -> None:
    """If a gh_agent session has no messages yet, fetch + persist them."""
    if session.get("source") != "gh_agent" or session.get("message_count", 0) > 0:
        return
    log = fetch_transcript(session["native_id"])
    if not log:
        return
    conn = db.connect()
    with db.transaction(conn):
        db.replace_messages(conn, session["id"], [
            {"role": "assistant", "text": log,
             "timestamp": session.get("last_activity")},
        ])
        conn.execute(
            "UPDATE sessions SET message_count = 1 WHERE id = ?",
            (session["id"],),
        )


# ──── drawing ────────────────────────────────────────────────────────────────


def _addnstr(stdscr, y: int, x: int, s: str, n: int, attr: int = 0) -> None:
    try:
        stdscr.addnstr(y, x, s, n, attr)
    except curses.error:
        pass


def _clip(s: str, w: int) -> str:
    return s if len(s) <= w else s[: max(0, w - 1)] + "…"


def _clip_left(s: str, w: int) -> str:
    return s if len(s) <= w else "…" + s[-(w - 1):]


def _fmt_clock(ts: Optional[float]) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _next_in(last_run_at: Optional[float], interval: float) -> int:
    if not last_run_at:
        return 0
    return max(0, int(last_run_at + interval - time.time()))


def _draw_list(stdscr, scanner: Scanner, rows: list[dict], state: dict) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < 5 or w < 40:
        _addnstr(stdscr, 0, 0, "terminal too small", w - 1)
        stdscr.refresh()
        return

    status = scanner.status()
    last = _fmt_clock(status["last_run_at"])
    next_in = _next_in(status["last_run_at"], scanner.interval)
    seen, updated = status["last_result"]
    scan_label = "scanning…" if status["scanning"] else f"last: {last}  next: {next_in}s"
    counts = f"{seen} sessions / {updated} updated"
    mode = "all" if state["include_empty"] else "non-empty"
    notif = "on" if state.get("notify") else "off"

    # Active (unfaded) highlights, for the header badge.
    now = time.time()
    active = sum(1 for exp in state["highlight"].values() if exp > now)
    badge = f"  ●{active} new" if active else ""

    header = "Copilot Session Manager" + badge
    right = (f"{scan_label}  |  {counts}  |  view: {mode}  |  notify: {notif}  |  "
             f"[↑↓] [enter] open [s] show [f] search [m] send [N] new [/] filter [?] help [q]uit")
    _addnstr(stdscr, 0, 0, header, w - 1, curses.A_BOLD)
    _addnstr(stdscr, 0, max(0, w - len(right) - 1), right, w - 1)

    if status["last_error"]:
        _addnstr(stdscr, 1, 0, f"scan error: {status['last_error']}", w - 1, curses.A_REVERSE)

    if state.get("filter_mode"):
        _addnstr(stdscr, 1, 0, f"/ {state['filter_buf']}", w - 1, curses.A_REVERSE)
    elif state.get("filter"):
        _addnstr(stdscr, 1, 0, f"filter: {state['filter']} (press / again to edit)", w - 1, curses.A_DIM)

    if state.get("flash"):
        _addnstr(stdscr, 2, 0, state["flash"], w - 1, curses.A_BOLD)

    col_mark_w = 1
    col_last_w = 17
    col_src_w = 12
    col_msgs_w = 5
    fixed = col_mark_w + 1 + col_last_w + 1 + col_src_w + 1 + col_msgs_w + 2
    remaining = max(20, w - 1 - fixed)
    title_w = max(20, remaining * 2 // 3)
    ws_w = max(10, remaining - title_w - 2)

    header_row = (
        f"{' ':<{col_mark_w}} "
        f"{'LAST':<{col_last_w}} {'SRC':<{col_src_w}} {'MSGS':>{col_msgs_w}}  "
        f"{'TITLE':<{title_w}}  {'WORKSPACE':<{ws_w}}"
    )
    _addnstr(stdscr, 3, 0, header_row, w - 1, curses.A_UNDERLINE)

    if not rows:
        _addnstr(stdscr, 5, 0, "(no sessions yet — waiting for first scan)", w - 1, curses.A_DIM)
    else:
        sel = state["selected"]
        highlight = state["highlight"]
        blue = state.get("color_blue", curses.A_BOLD)
        body_h = max(1, h - 1 - 4)
        scroll = max(0, min(state.get("scroll", 0), max(0, len(rows) - body_h)))
        state["scroll"] = scroll
        visible = rows[scroll: scroll + body_h]
        for i, r in enumerate(visible):
            y = 4 + i
            if y >= h - 1:
                break
            row_idx = scroll + i
            title = (r["title"] or "").replace("\n", " ").strip()
            ws = (r["workspace"] or "").replace("\n", " ")
            is_new = highlight.get(r["id"], 0.0) > now
            row_attr = curses.A_REVERSE if row_idx == sel else 0
            # Marker drawn separately so it can be blue without tinting the rest.
            mark = "●" if is_new else " "
            _addnstr(stdscr, y, 0, mark, col_mark_w, (blue | row_attr) if is_new else row_attr)
            rest = (
                f" {_fmt_ts(r['last_activity']):<{col_last_w}} "
                f"{r['source']:<{col_src_w}} "
                f"{r['message_count']:>{col_msgs_w}}  "
                f"{_clip(title, title_w):<{title_w}}  "
                f"{_clip_left(ws, ws_w):<{ws_w}}"
            )
            attr = row_attr | (curses.A_BOLD if is_new else 0)
            _addnstr(stdscr, y, col_mark_w, rest, w - 1 - col_mark_w, attr)

        # Footer: position indicator + scroll hint when the list overflows.
        footer = f"  {sel + 1}/{len(rows)}"
        if len(rows) > body_h:
            footer += f"  (rows {scroll + 1}-{min(scroll + body_h, len(rows))}, PgUp/PgDn g/G to scroll)"
        _addnstr(stdscr, h - 1, 0, footer, w - 1, curses.A_DIM)

    stdscr.refresh()


def _build_transcript_rows(
    messages: list[dict], ts_w: int, actor_w: int, msg_w: int,
) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """Build display rows: (timestamp, actor, segments). One message expands
    into N rows when wrapped; only the first row carries ts/actor.

    Each row's third element is a list of `(text, style)` segments produced by
    `_md.render` + `_md.wrap_segments`. Styles map to curses attributes via
    `attr_map` at draw time. Code-block lines are hard-wrapped so indentation
    is preserved.
    """
    out: list[tuple[str, str, list[tuple[str, str]]]] = []
    # Newest first.
    ordered = sorted(
        messages,
        key=lambda m: (m.get("timestamp") or 0),
        reverse=True,
    )
    for m in ordered:
        ts = _fmt_ts(m.get("timestamp"))
        actor = (m.get("role") or "").strip() or "?"
        logical_lines = _md.render((m.get("text") or "").strip())
        # Flatten into wrapped display rows.
        first = True
        for line in logical_lines:
            if not line:
                # Blank logical line → blank display row.
                if first:
                    out.append((ts[:ts_w], actor[:actor_w], []))
                    first = False
                else:
                    out.append(("", "", []))
                continue
            is_code = any(s == "code" for _, s in line)
            wrapped = _md.wrap_segments(line, msg_w, hard=is_code) or [[]]
            for seg_line in wrapped:
                if first:
                    out.append((ts[:ts_w], actor[:actor_w], seg_line))
                    first = False
                else:
                    out.append(("", "", seg_line))
        # Visual gap between messages.
        out.append(("", "", []))
    if out and out[-1][2] == [] and out[-1][0] == "":
        out.pop()
    return out


def _draw_pane(
    stdscr, title: str, rows: list[tuple[str, str, list[tuple[str, str]]]],
    offset: int, ts_w: int, actor_w: int,
    attr_map: Optional[dict[str, int]] = None,
) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    _addnstr(stdscr, 0, 0, title, w - 1, curses.A_BOLD)
    _addnstr(stdscr, 0, max(0, w - 60), "[↑↓ pgup pgdn g G scroll]  [q/esc] close", w - 1)

    # Column header.
    header = (f"{'TIMESTAMP':<{ts_w}}  {'ACTOR':<{actor_w}}  MESSAGE")
    _addnstr(stdscr, 1, 0, header, w - 1, curses.A_UNDERLINE)

    amap = attr_map if attr_map is not None else _DEFAULT_ATTR_MAP
    body_h = h - 3
    visible = rows[offset: offset + body_h]
    for i, (ts, actor, segs) in enumerate(visible):
        # New-message rows (with a timestamp) get a subtle visual separation.
        row_attr = curses.A_BOLD if ts else 0
        prefix = f"{ts:<{ts_w}}  {actor:<{actor_w}}  "
        _addnstr(stdscr, 2 + i, 0, prefix, w - 1, row_attr)
        # Walk styled segments, advancing x and clipping to the screen width.
        x = min(len(prefix), w - 1)
        max_x = w - 1
        for text, style in segs:
            if x >= max_x:
                break
            seg_attr = amap.get(style, 0) | row_attr
            _addnstr(stdscr, 2 + i, x, text, max_x - x, seg_attr)
            x += len(text)

    footer = (f"line {offset + 1}-{min(offset + body_h, len(rows))} / {len(rows)} "
              f"  (sorted newest → oldest)")
    _addnstr(stdscr, h - 1, 0, footer, w - 1, curses.A_DIM)
    stdscr.refresh()


# ──── modes ──────────────────────────────────────────────────────────────────


def _show_pane(stdscr, session: dict, attr_map: Optional[dict[str, int]] = None) -> None:
    """Modal transcript viewer; blocks until user closes."""
    h, w = stdscr.getmaxyx()
    ts_w = 16
    actor_w = 10
    msg_w = max(20, w - ts_w - actor_w - 5)

    if session.get("source") == "gh_agent" and session.get("message_count", 0) == 0:
        _draw_pane(
            stdscr, f"transcript: {session['title'] or session['id']}",
            [("", "", [("fetching transcript from gh agent-task view…", "text")])],
            0, ts_w, actor_w, attr_map,
        )
        _maybe_lazy_fetch_transcript(session)

    msgs = _fetch_messages(session["id"])
    if not msgs:
        rows = [("", "", [("(no messages — transcript unavailable)", "text")])]
    else:
        rows = _build_transcript_rows(msgs, ts_w, actor_w, msg_w)

    title = f"transcript: {session.get('title') or session['id']}"
    offset = 0
    body_h = max(1, h - 3)

    while True:
        # Re-derive widths in case of terminal resize between draws.
        h2, w2 = stdscr.getmaxyx()
        if w2 != w:
            w = w2
            msg_w = max(20, w - ts_w - actor_w - 5)
            if msgs:
                rows = _build_transcript_rows(msgs, ts_w, actor_w, msg_w)
        body_h = max(1, h2 - 3)

        _draw_pane(stdscr, title, rows, offset, ts_w, actor_w, attr_map)
        ch = stdscr.getch()
        if ch == -1:
            continue
        if ch in (ord("q"), 27):  # q or ESC
            return
        if ch in (curses.KEY_DOWN, ord("j")):
            offset = min(max(0, len(rows) - body_h), offset + 1)
        elif ch in (curses.KEY_UP, ord("k")):
            offset = max(0, offset - 1)
        elif ch == curses.KEY_NPAGE:
            offset = min(max(0, len(rows) - body_h), offset + body_h)
        elif ch == curses.KEY_PPAGE:
            offset = max(0, offset - body_h)
        elif ch == ord("g"):
            offset = 0
        elif ch == ord("G"):
            offset = max(0, len(rows) - body_h)


_HELP_SECTIONS: list[tuple[str, list[tuple[str, str]]]] = [
    ("List view", [
        ("↑ ↓ / j k", "move selection"),
        ("PgUp / PgDn", "scroll one page"),
        ("g / G", "jump to first/last session"),
        ("Enter / o", "open selected session"),
        ("s / f / m / N", "show, search, send follow-up, or new session"),
        ("/ or /help", "filter by title/workspace or open help"),
        ("a / n / r", "toggle empty rows, notifications, or rescan"),
        ("? / h / q", "help or quit"),
    ]),
    ("Transcript pane (s)", [
        ("↑ ↓ / j k", "scroll one line"),
        ("PgUp / PgDn", "scroll one page"),
        ("g / G / q", "jump to top/bottom or close"),
    ]),
    ("Search results pane (f)", [
        ("↑ ↓ / j k", "move selection"),
        ("PgUp / PgDn / g / G", "page or jump through results"),
        ("Enter / o / s / q", "open, show transcript, or close"),
    ]),
    ("Send prompt (m) / New session (N)", [
        ("type message / cwd", "send via `copilot -p --resume=<id>` or start fresh"),
        ("Enter / Esc", "confirm or cancel"),
    ]),
    ("Equivalent CLI commands", [
        ("csm scan / watch", "one-shot or polling scan"),
        ("csm list / show", "list sessions or show one transcript"),
        ("csm search / send", "FTS5 search or follow-up prompt"),
        ("csm open / new", "resume a session or start a new one"),
        ("csm sources", "per-source rollup"),
    ]),
]


def _help_pane(stdscr) -> None:
    """Modal help viewer. Scrollable list of keys + commands."""
    # Flatten sections into render rows: ("section", text) | ("kv", key, val) | ("blank",)
    rows: list[tuple] = []
    for title, items in _HELP_SECTIONS:
        rows.append(("section", title))
        for k, v in items:
            rows.append(("kv", k, v))
        rows.append(("blank",))
    if rows and rows[-1] == ("blank",):
        rows.pop()

    offset = 0
    while True:
        h, w = stdscr.getmaxyx()
        body_h = max(1, h - 3)
        key_w = 18
        val_w = max(20, w - key_w - 4)

        stdscr.erase()
        _addnstr(stdscr, 0, 0, "csm — keybindings & commands", w - 1, curses.A_BOLD)
        _addnstr(stdscr, 0, max(0, w - 50),
                 "[↑↓ pgup pgdn g G scroll]  [q/esc] close", w - 1)
        _addnstr(stdscr, 1, 0, "─" * (w - 1), w - 1, curses.A_DIM)

        for i, row in enumerate(rows[offset: offset + body_h]):
            y = 2 + i
            if row[0] == "section":
                _addnstr(stdscr, y, 0, row[1], w - 1, curses.A_BOLD | curses.A_UNDERLINE)
            elif row[0] == "kv":
                _, k, v = row
                _addnstr(stdscr, y, 0, f"  {k:<{key_w}}  {_clip(v, val_w)}", w - 1)
            # blank: nothing to draw

        footer = (f"line {offset + 1}-{min(offset + body_h, len(rows))} / {len(rows)}"
                  if rows else "")
        _addnstr(stdscr, h - 1, 0, footer, w - 1, curses.A_DIM)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == -1:
            continue
        if ch in (ord("q"), 27, ord("?"), ord("h")):
            return
        if ch in (curses.KEY_DOWN, ord("j")):
            offset = min(max(0, len(rows) - body_h), offset + 1)
        elif ch in (curses.KEY_UP, ord("k")):
            offset = max(0, offset - 1)
        elif ch == curses.KEY_NPAGE:
            offset = min(max(0, len(rows) - body_h), offset + body_h)
        elif ch == curses.KEY_PPAGE:
            offset = max(0, offset - body_h)
        elif ch == ord("g"):
            offset = 0
        elif ch == ord("G"):
            offset = max(0, len(rows) - body_h)


def _new_session(stdscr, state: dict, selected: Optional[dict]) -> None:
    """Prompt for a cwd and launch a new copilot CLI session there."""
    import os as _os
    cli = shutil.which("copilot")
    if not cli:
        state["flash"] = "new: `copilot` CLI not found on PATH"
        state["flash_until"] = time.time() + 3
        return
    # Default to current process cwd, but offer the selected session's
    # workspace as the prefill if the user has one highlighted.
    default_cwd = (selected or {}).get("workspace") or _os.getcwd()
    cwd = _prompt_inline(stdscr, "new cwd> ", initial=default_cwd)
    if cwd is None:
        state["flash"] = "new cancelled"
        state["flash_until"] = time.time() + 2
        return
    cwd = cwd.strip() or default_cwd
    expanded = _os.path.expanduser(cwd)
    if not _os.path.isdir(expanded):
        state["flash"] = f"new: cwd does not exist: {cwd}"
        state["flash_until"] = time.time() + 3
        return
    action = new_copilot_cli_session(cwd)
    if not action.cmd:
        state["flash"] = f"new: {action.note}"
        state["flash_until"] = time.time() + 3
        return
    rc = action.execute()
    if rc == 0:
        state["flash"] = f"new session launching in {expanded}"
    else:
        state["flash"] = f"new failed ({action.kind}): {action.note}"
    state["flash_until"] = time.time() + 3


def _open_session(state: dict, session: dict) -> None:
    conn = db.connect()
    s = conn.execute("SELECT * FROM sessions WHERE id = ?", (session["id"],)).fetchone()
    if not s:
        state["flash"] = f"missing session {session['id']}"
        return
    action = resolve_open(s)
    if not action.cmd:
        state["flash"] = f"can't open: {action.note}"
        return
    rc = action.execute()
    state["flash"] = (
        f"opened ({action.kind}): {action.target}" if rc == 0
        else f"open failed ({action.kind}): {action.note}"
    )


# ──── modal: full-text search ────────────────────────────────────────────────


def _prompt_inline(stdscr, prompt: str, initial: str = "") -> Optional[str]:
    """Read a single line of input on the bottom row. Returns None on Esc."""
    h, w = stdscr.getmaxyx()
    buf = initial
    while True:
        # Clear the prompt row and redraw.
        try:
            stdscr.move(h - 1, 0)
            stdscr.clrtoeol()
        except curses.error:
            pass
        _addnstr(stdscr, h - 1, 0, f"{prompt}{buf}", w - 1, curses.A_REVERSE)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == -1:
            continue
        if ch in (10, 13, curses.KEY_ENTER):
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            return buf
        if ch == 27:  # ESC
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            return None
        if ch in (curses.KEY_BACKSPACE, 127, 8):
            buf = buf[:-1]
        elif 32 <= ch < 127:
            buf += chr(ch)


def _search_pane(stdscr, query: str, attr_map: Optional[dict[str, int]] = None) -> Optional[dict]:
    """Run an FTS search and show results in a modal pane.

    Returns the selected session dict to act on after the pane closes
    (when the user pressed Enter/o), or None if dismissed.
    """
    conn = db.connect()
    try:
        hits = fts_search(conn, query, limit=200)
    except (RuntimeError, ValueError) as exc:
        # Render a single-line error and wait for any key.
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        _addnstr(stdscr, 0, 0, f"search error: {exc}", w - 1, curses.A_BOLD)
        _addnstr(stdscr, h - 1, 0, "[any key] close", w - 1, curses.A_DIM)
        stdscr.refresh()
        while stdscr.getch() == -1:
            pass
        return None

    sel = 0
    offset = 0
    action: Optional[dict] = None
    while True:
        h, w = stdscr.getmaxyx()
        body_h = max(1, h - 3)
        # Keep selection within the visible window.
        if sel < offset:
            offset = sel
        elif sel >= offset + body_h:
            offset = sel - body_h + 1

        stdscr.erase()
        title = f"search: {query}   ({len(hits)} hit{'s' if len(hits) != 1 else ''})"
        _addnstr(stdscr, 0, 0, title, w - 1, curses.A_BOLD)
        _addnstr(stdscr, 0, max(0, w - 60),
                 "[↑↓] [enter] open [s] show [?] help [q/esc] close", w - 1)

        ts_w, src_w, role_w = 17, 12, 9
        snip_w = max(20, w - ts_w - src_w - role_w - 6)
        header = (f"{'LAST':<{ts_w}} {'SRC':<{src_w}} {'ROLE':<{role_w}}  SNIPPET")
        _addnstr(stdscr, 1, 0, header, w - 1, curses.A_UNDERLINE)

        if not hits:
            _addnstr(stdscr, 3, 0, "(no matches)", w - 1, curses.A_DIM)
        else:
            for i in range(offset, min(len(hits), offset + body_h)):
                h_row = hits[i]
                snippet = " ".join((h_row.snippet or "").split())
                line = (f"{_fmt_ts(h_row.last_activity):<{ts_w}} "
                        f"{h_row.source:<{src_w}} {h_row.role:<{role_w}}  "
                        f"{_clip(snippet, snip_w)}")
                attr = curses.A_REVERSE if i == sel else 0
                _addnstr(stdscr, 2 + (i - offset), 0, line, w - 1, attr)

        footer = (f"hit {sel + 1}/{len(hits)}" if hits else "")
        _addnstr(stdscr, h - 1, 0, footer, w - 1, curses.A_DIM)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == -1:
            continue
        if ch in (ord("q"), 27):
            return None
        if not hits:
            continue
        if ch in (curses.KEY_DOWN, ord("j")):
            sel = min(len(hits) - 1, sel + 1)
        elif ch in (curses.KEY_UP, ord("k")):
            sel = max(0, sel - 1)
        elif ch == curses.KEY_NPAGE:
            sel = min(len(hits) - 1, sel + body_h)
        elif ch == curses.KEY_PPAGE:
            sel = max(0, sel - body_h)
        elif ch == ord("g"):
            sel = 0
        elif ch == ord("G"):
            sel = len(hits) - 1
        elif ch in (10, 13, curses.KEY_ENTER, ord("o")):
            action = _hit_to_session(hits[sel])
            if action:
                return action
        elif ch == ord("s"):
            sess = _hit_to_session(hits[sel])
            if sess:
                _show_pane(stdscr, sess, attr_map)
        elif ch in (ord("?"), ord("h")):
            _help_pane(stdscr)


def _hit_to_session(hit) -> Optional[dict]:
    conn = db.connect()
    row = conn.execute(
        "SELECT id, source, native_id, workspace, title, message_count, last_activity "
        "FROM sessions WHERE id = ?",
        (hit.session_id,),
    ).fetchone()
    return dict(row) if row else None


# ──── modal: send message (copilot_cli only) ────────────────────────────────


def _send_message(stdscr, state: dict, session: dict) -> None:
    if session.get("source") != "copilot_cli":
        state["flash"] = f"send: not supported for source '{session.get('source')}'"
        state["flash_until"] = time.time() + 3
        return
    cli = shutil.which("copilot")
    if not cli:
        state["flash"] = "send: `copilot` CLI not found on PATH"
        state["flash_until"] = time.time() + 3
        return

    msg = _prompt_inline(stdscr, "send> ")
    if msg is None or not msg.strip():
        state["flash"] = "send cancelled"
        state["flash_until"] = time.time() + 2
        return

    conn = db.connect()
    row = conn.execute(
        "SELECT native_id, workspace FROM sessions WHERE id = ?",
        (session["id"],),
    ).fetchone()
    if not row:
        state["flash"] = "send: session vanished"
        state["flash_until"] = time.time() + 3
        return

    cwd = row["workspace"]
    cmd = [cli, "-p", msg, f"--resume={row['native_id']}", "--allow-all-tools"]

    # Suspend curses so the child process owns the TTY.
    curses.endwin()
    try:
        print()
        print(f"$ {' '.join(_shell_quote(c) for c in cmd)}")
        print(f"(cwd: {cwd or '~'})")
        print("─" * 60)
        try:
            rc = subprocess.run(cmd, cwd=cwd or None).returncode
        except FileNotFoundError as exc:
            rc = 127
            print(f"send failed: {exc}")
        print("─" * 60)
        print(f"[done] exit={rc}  press Enter to return to TUI…")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
    finally:
        # Re-enter curses; clear the screen and force a redraw.
        stdscr.clear()
        stdscr.refresh()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
    state["flash"] = f"send: {'ok' if rc == 0 else f'exit {rc}'}"
    state["flash_until"] = time.time() + 3


def _shell_quote(s: str) -> str:
    if not s or any(c in s for c in ' "\'$&|;<>()[]{}`\\'):
        return "'" + s.replace("'", "'\\''") + "'"
    return s


def run(limit: int = DEFAULT_LIMIT, interval: float = DEFAULT_SCAN_INTERVAL) -> None:
    scanner = Scanner(interval=interval)
    scanner.start()
    state = {
        "include_empty": False,
        "selected": 0,
        "scroll": 0,
        "filter": "",
        "filter_mode": False,
        "filter_buf": "",
        "flash": "",
        "flash_until": 0.0,
        # session_id -> expires_at (epoch). Pruned lazily.
        "highlight": {},
        # OS notifications on by default; toggle with 'n'.
        "notify": True,
    }
    try:
        curses.wrapper(_main_loop, scanner, limit, state)
    finally:
        scanner.stop()


def _main_loop(stdscr, scanner: Scanner, limit: int, state: dict) -> None:
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.timeout(int(1000 / REFRESH_HZ))
    # Initialize colors so we can paint the "new" marker blue and apply
    # markdown styles in the transcript pane. Falls back to plain attrs if
    # the terminal can't do color.
    attr_map: dict[str, int] = {
        "text": 0,
        "bold": curses.A_BOLD,
        "header": curses.A_BOLD | curses.A_UNDERLINE,
        "code": curses.A_DIM,
        "inline_code": curses.A_REVERSE,
        "quote": curses.A_DIM,
        "bullet": curses.A_BOLD,
        "link_text": curses.A_UNDERLINE,
        "rule": curses.A_DIM,
    }
    try:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLUE, -1)
        state["color_blue"] = curses.color_pair(1) | curses.A_BOLD
        # Pairs 2..6 power markdown styles; chosen for legibility on both
        # light and dark terminals when -1 (default bg) is honored.
        curses.init_pair(2, curses.COLOR_CYAN, -1)     # header
        curses.init_pair(3, curses.COLOR_YELLOW, -1)   # code block
        curses.init_pair(4, curses.COLOR_GREEN, -1)    # inline code
        curses.init_pair(5, curses.COLOR_MAGENTA, -1)  # quote
        curses.init_pair(6, curses.COLOR_BLUE, -1)     # link text
        attr_map["header"] = curses.color_pair(2) | curses.A_BOLD
        attr_map["code"] = curses.color_pair(3)
        attr_map["inline_code"] = curses.color_pair(4) | curses.A_REVERSE
        attr_map["quote"] = curses.color_pair(5) | curses.A_DIM
        attr_map["link_text"] = curses.color_pair(6) | curses.A_UNDERLINE
    except curses.error:
        state["color_blue"] = curses.A_BOLD
    state["attr_map"] = attr_map
    while True:
        # Expire flash messages after 3s.
        if state["flash"] and time.time() > state["flash_until"]:
            state["flash"] = ""

        # Drain scanner-detected changes into the highlight map and notify.
        changes = scanner.consume_changes()
        if changes:
            now = time.time()
            for sid in changes:
                state["highlight"][sid] = now + HIGHLIGHT_TTL
            # Audible cue inside the TUI. (No curses.flash(); it inverts the
            # whole screen and reads as a jarring white flash on most
            # terminals. The blue ● highlight + badge already signal changes.)
            try:
                curses.beep()
            except curses.error:
                pass
            # Optional OS-native banner; look up titles for a useful message.
            if state.get("notify"):
                try:
                    conn = db.connect()
                    placeholders = ",".join("?" * len(changes))
                    rows_meta = conn.execute(
                        f"SELECT id, title, source FROM sessions WHERE id IN ({placeholders})",
                        list(changes.keys()),
                    ).fetchall()
                    titles = []
                    for r in rows_meta:
                        kind = changes.get(r["id"], "bumped")
                        prefix = "NEW" if kind == "new" else "↑"
                        titles.append(f"{prefix} {(r['title'] or r['source'])[:60]}")
                    body = "\n".join(titles[:3])
                    if len(titles) > 3:
                        body += f"\n…and {len(titles) - 3} more"
                    new_n = sum(1 for k in changes.values() if k == "new")
                    bumped_n = len(changes) - new_n
                    parts = []
                    if new_n:
                        parts.append(f"{new_n} new")
                    if bumped_n:
                        parts.append(f"{bumped_n} updated")
                    _os_notify(f"csm: {', '.join(parts)}", body)
                except Exception:
                    pass

        # Lazily prune expired highlights so the badge count stays honest.
        if state["highlight"]:
            now = time.time()
            expired = [sid for sid, exp in state["highlight"].items() if exp <= now]
            for sid in expired:
                del state["highlight"][sid]

        rows = _fetch_recent(limit, state["include_empty"], state["filter"])
        # Clamp selection to current row count.
        if rows:
            state["selected"] = max(0, min(state["selected"], len(rows) - 1))
        else:
            state["selected"] = 0

        # Keep the selection inside the visible viewport.
        h, _w = stdscr.getmaxyx()
        body_h = max(1, h - 1 - 4)
        scroll = state.get("scroll", 0)
        if rows:
            if state["selected"] < scroll:
                scroll = state["selected"]
            elif state["selected"] >= scroll + body_h:
                scroll = state["selected"] - body_h + 1
            scroll = max(0, min(scroll, max(0, len(rows) - body_h)))
        else:
            scroll = 0
        state["scroll"] = scroll

        _draw_list(stdscr, scanner, rows, state)

        try:
            ch = stdscr.getch()
        except KeyboardInterrupt:
            return
        if ch == -1:
            continue

        # Filter input mode: capture chars, Enter applies, Esc cancels.
        if state["filter_mode"]:
            if ch in (10, 13, curses.KEY_ENTER):
                # Special-case the "/help" shortcut so users who reflexively
                # type slash-commands get the help pane instead of a useless
                # filter that hides every row.
                if state["filter_buf"].strip().lower() in ("help", "?"):
                    state["filter_mode"] = False
                    state["filter_buf"] = ""
                    _help_pane(stdscr)
                else:
                    state["filter"] = state["filter_buf"]
                    state["filter_mode"] = False
            elif ch == 27:  # ESC
                state["filter_mode"] = False
                state["filter_buf"] = ""
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                state["filter_buf"] = state["filter_buf"][:-1]
            elif 32 <= ch < 127:
                state["filter_buf"] += chr(ch)
            continue

        # Normal-mode keys.
        if ch in (curses.KEY_DOWN, ord("j")):
            if rows:
                state["selected"] = min(len(rows) - 1, state["selected"] + 1)
                # Selecting clears the highlight on that row.
                state["highlight"].pop(rows[state["selected"]]["id"], None)
        elif ch in (curses.KEY_UP, ord("k")):
            state["selected"] = max(0, state["selected"] - 1)
            if rows:
                state["highlight"].pop(rows[state["selected"]]["id"], None)
        elif ch == curses.KEY_NPAGE:
            if rows:
                state["selected"] = min(len(rows) - 1, state["selected"] + body_h)
                state["highlight"].pop(rows[state["selected"]]["id"], None)
        elif ch == curses.KEY_PPAGE:
            if rows:
                state["selected"] = max(0, state["selected"] - body_h)
                state["highlight"].pop(rows[state["selected"]]["id"], None)
        elif ch == ord("g"):
            if rows:
                state["selected"] = 0
                state["highlight"].pop(rows[0]["id"], None)
        elif ch == ord("G"):
            if rows:
                state["selected"] = len(rows) - 1
                state["highlight"].pop(rows[state["selected"]]["id"], None)
        elif ch in (10, 13, curses.KEY_ENTER, ord("o")):
            if rows:
                state["highlight"].pop(rows[state["selected"]]["id"], None)
                _open_session(state, rows[state["selected"]])
                state["flash_until"] = time.time() + 3
        elif ch == ord("s"):
            if rows:
                state["highlight"].pop(rows[state["selected"]]["id"], None)
                _show_pane(stdscr, rows[state["selected"]], state.get("attr_map"))
        elif ch == ord("f"):
            query = _prompt_inline(stdscr, "search> ")
            if query and query.strip():
                picked = _search_pane(stdscr, query.strip(), state.get("attr_map"))
                if picked:
                    _open_session(state, picked)
                    state["flash_until"] = time.time() + 3
        elif ch == ord("m"):
            if rows:
                state["highlight"].pop(rows[state["selected"]]["id"], None)
                _send_message(stdscr, state, rows[state["selected"]])
        elif ch == ord("N"):
            selected = rows[state["selected"]] if rows else None
            _new_session(stdscr, state, selected)
        elif ch == ord("/"):
            state["filter_mode"] = True
            state["filter_buf"] = state["filter"]
        elif ch == ord("r"):
            scanner.trigger()
        elif ch == ord("a"):
            state["include_empty"] = not state["include_empty"]
        elif ch == ord("n"):
            state["notify"] = not state["notify"]
            state["flash"] = f"OS notifications {'on' if state['notify'] else 'off'}"
            state["flash_until"] = time.time() + 2
        elif ch in (ord("?"), ord("h")):
            _help_pane(stdscr)
        elif ch == ord("q"):
            return
