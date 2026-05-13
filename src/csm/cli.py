"""Minimal CLI: scan once, watch, list, show."""
from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone

from . import db
from .opener import new_copilot_cli_session, resolve as resolve_open
from .sources import ALL_SOURCES
from .watcher import scan_once, watch


def _fmt_ts(ts) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def cmd_scan(_args) -> int:
    conn = db.connect()
    sources = [cls() for cls in ALL_SOURCES]
    seen, updated = scan_once(conn, sources)
    print(f"scanned: {seen} sessions, {updated} new/changed")
    return 0


def cmd_watch(args) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        watch(interval=args.interval)
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


def cmd_list(args) -> int:
    conn = db.connect()
    q = ("SELECT id, source, workspace, title, message_count, last_activity "
         "FROM sessions WHERE archived = 0")
    params: list = []
    if not args.all:
        # Empty placeholder chats (e.g. one VS Code creates on every Codespace
        # launch) are noise; hide them unless --all is passed. gh_agent rows
        # legitimately have message_count=0 (we don't fetch transcripts), so
        # they're always kept.
        q += " AND (message_count > 0 OR source = 'gh_agent')"
    if args.source:
        q += " AND source = ?"
        params.append(args.source)
    if args.workspace:
        q += " AND workspace LIKE ?"
        params.append(f"%{args.workspace}%")
    # SQLite sorts NULLs first in DESC by default; push them to the bottom.
    q += " ORDER BY (last_activity IS NULL), last_activity DESC LIMIT ?"
    params.append(args.limit)
    rows = conn.execute(q, params).fetchall()
    if not rows:
        print("(no sessions; run `csm scan` first)")
        return 0
    print(f"{'LAST':<17} {'SRC':<12} {'MSGS':>4}  {'ID':<20} {'TITLE':<38} WORKSPACE")
    print("-" * 140)
    for r in rows:
        sid = (r["id"] or "")[:20]
        title = (r["title"] or "").replace("\n", " ")[:38]
        ws = (r["workspace"] or "")[-44:]
        print(
            f"{_fmt_ts(r['last_activity']):<17} {r['source']:<12} {r['message_count']:>4}  "
            f"{sid:<20} {title:<38} {ws}"
        )
    return 0


def cmd_show(args) -> int:
    conn = db.connect()
    s = conn.execute("SELECT * FROM sessions WHERE id = ? OR native_id = ?",
                     (args.id, args.id)).fetchone()
    if not s:
        print(f"no session {args.id}", file=sys.stderr)
        return 1

    # gh_agent rows have no transcript at scan time; fetch on demand.
    if (s["source"] == "gh_agent"
            and s["message_count"] == 0
            and not args.no_fetch):
        from .sources.gh_agent import fetch_transcript
        print(f"fetching transcript for {s['native_id']}…", file=sys.stderr)
        log = fetch_transcript(s["native_id"])
        if log:
            with db.transaction(conn):
                db.replace_messages(conn, s["id"], [
                    {"role": "assistant", "text": log,
                     "timestamp": s["last_activity"]},
                ])
                conn.execute(
                    "UPDATE sessions SET message_count = 1 WHERE id = ?",
                    (s["id"],),
                )
            s = conn.execute("SELECT * FROM sessions WHERE id = ?", (s["id"],)).fetchone()
        else:
            print("(could not fetch transcript — task may not be visible to this token)",
                  file=sys.stderr)

    print(f"id:        {s['id']}")
    print(f"source:    {s['source']}")
    print(f"workspace: {s['workspace']}")
    print(f"title:     {s['title']}")
    print(f"created:   {_fmt_ts(s['created_at'])}")
    print(f"last:      {_fmt_ts(s['last_activity'])}")
    print(f"messages:  {s['message_count']}")
    print(f"path:      {s['source_path']}")
    print()
    msgs = conn.execute(
        "SELECT role, text, timestamp FROM messages WHERE session_id = ? "
        "ORDER BY (timestamp IS NULL), timestamp DESC, seq DESC",
        (s["id"],),
    ).fetchall()
    if not msgs:
        print("(no messages)")
        return 0

    # Table header + rows: TIMESTAMP | ACTOR | MESSAGE (newest first).
    ts_w, actor_w = 16, 10
    try:
        term_w = os.get_terminal_size().columns
    except OSError:
        term_w = 100
    msg_w = max(20, term_w - ts_w - actor_w - 6)
    print(f"{'TIMESTAMP':<{ts_w}}  {'ACTOR':<{actor_w}}  MESSAGE")
    print("-" * (ts_w + actor_w + msg_w + 4))
    for m in msgs:
        ts = _fmt_ts(m["timestamp"])
        actor = (m["role"] or "?")[:actor_w]
        text = (m["text"] or "").strip()
        lines = _wrap_text(text, msg_w) or [""]
        print(f"{ts:<{ts_w}}  {actor:<{actor_w}}  {lines[0]}")
        for cont in lines[1:]:
            print(f"{'':<{ts_w}}  {'':<{actor_w}}  {cont}")
        print()
    return 0


def _wrap_text(text: str, width: int) -> list[str]:
    if width <= 0:
        return [text]
    out: list[str] = []
    for raw in text.splitlines() or [""]:
        if not raw:
            out.append("")
            continue
        i = 0
        while i < len(raw):
            chunk = raw[i: i + width]
            if i + width >= len(raw):
                out.append(chunk)
                break
            br = chunk.rfind(" ")
            if br <= width // 2:
                br = width
            out.append(raw[i: i + br].rstrip())
            i += br
            if i < len(raw) and raw[i] == " ":
                i += 1
    return out or [""]


def cmd_sources(args) -> int:
    conn = db.connect()
    rows = conn.execute(
        """
        SELECT
            source,
            COUNT(*)                                AS total,
            SUM(CASE WHEN message_count > 0 THEN 1 ELSE 0 END) AS non_empty,
            SUM(message_count)                      AS messages,
            MAX(last_activity)                      AS last_activity,
            MAX(source_mtime)                       AS last_seen
        FROM sessions
        WHERE archived = 0
        GROUP BY source
        ORDER BY last_activity DESC
        """
    ).fetchall()
    if not rows:
        print("(no sessions; run `csm scan` first)")
        return 0
    print(f"{'SOURCE':<14} {'TOTAL':>6} {'NON-EMPTY':>10} {'MSGS':>6}  {'LAST ACTIVITY':<17} LAST SEEN")
    print("-" * 80)
    for r in rows:
        print(
            f"{r['source']:<14} {r['total']:>6} {r['non_empty'] or 0:>10} "
            f"{r['messages'] or 0:>6}  {_fmt_ts(r['last_activity']):<17} {_fmt_ts(r['last_seen'])}"
        )
    return 0


def _get_session(session_id: str):
    conn = db.connect()
    try:
        return conn.execute(
            "SELECT * FROM sessions WHERE id = ? OR native_id = ?",
            (session_id, session_id),
        ).fetchone()
    finally:
        conn.close()



def cmd_new(args) -> int:
    cwd = args.cwd or os.getcwd()
    if not os.path.isdir(os.path.expanduser(cwd)):
        print(f"cwd does not exist: {cwd}", file=sys.stderr)
        return 1
    action = new_copilot_cli_session(cwd)
    print(f"[{action.kind}] {action.note}")
    if action.cmd:
        printable = " ".join(_quote(c) for c in action.cmd)
        print(f"$ {printable}")
    if args.print or not action.cmd:
        return 0 if action.cmd else 1
    return action.execute()



def cmd_open(args) -> int:
    s = _get_session(args.id)
    if not s:
        print(f"no session {args.id}", file=sys.stderr)
        return 1
    action = resolve_open(s, reuse=not args.new_window, browser_only=args.browser)
    print(f"[{action.kind}] {action.note}")
    if action.cmd:
        printable = " ".join(_quote(c) for c in action.cmd)
        print(f"$ {printable}")
    if args.print or not action.cmd:
        return 0 if action.cmd else 1
    return action.execute()



def cmd_send(args) -> int:
    s = _get_session(args.id)
    if not s:
        print(f"no session {args.id}", file=sys.stderr)
        return 1
    if s["source"] != "copilot_cli":
        print(f"send is not yet supported for source {s['source']}", file=sys.stderr)
        return 2

    cwd = os.path.expanduser(args.cwd or s["workspace"] or "")
    if not cwd or not os.path.isdir(cwd):
        print(
            f"session {s['id']} has no usable cwd; pass --cwd <dir>",
            file=sys.stderr,
        )
        return 1

    cli = shutil.which("copilot")
    if not cli:
        print(
            "copilot CLI not found on PATH; install it first, then retry `csm send`.",
            file=sys.stderr,
        )
        return 1

    cmd = [cli, "-p", args.message, f"--resume={s['native_id']}"]
    if args.allow_all_tools:
        cmd.append("--allow-all-tools")

    if args.print:
        print("$ " + " ".join(_quote(part) for part in cmd))
        return 0

    return subprocess.run(cmd, cwd=cwd, check=False).returncode



def _quote(s: str) -> str:
    if not s or any(c in s for c in ' "\'$&|;<>()[]{}`\\'):
        return "'" + s.replace("'", "'\\''") + "'"
    return s


def cmd_search(args) -> int:
    from .search import search as fts_search
    conn = db.connect()
    try:
        hits = fts_search(
            conn, args.query,
            limit=args.limit,
            source=args.source,
            workspace=args.workspace,
        )
    except RuntimeError as exc:
        print(f"search unavailable: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"bad query: {exc}", file=sys.stderr)
        return 2
    if not hits:
        print("(no matches)")
        return 0
    try:
        term_w = os.get_terminal_size().columns
    except OSError:
        term_w = 100
    src_w, role_w, title_w = 12, 9, 30
    snip_w = max(20, term_w - src_w - role_w - title_w - 25)
    print(f"{'LAST':<17} {'SRC':<{src_w}} {'ROLE':<{role_w}} "
          f"{'TITLE':<{title_w}}  SNIPPET")
    print("-" * (17 + src_w + role_w + title_w + snip_w + 6))
    for h in hits:
        title = (h.title or "").replace("\n", " ")[:title_w]
        snippet = " ".join((h.snippet or "").split())[:snip_w]
        print(f"{_fmt_ts(h.last_activity):<17} {h.source:<{src_w}} "
              f"{h.role:<{role_w}} {title:<{title_w}}  {snippet}")
        print(f"  {h.session_id}")
    return 0


def cmd_tui(args) -> int:
    from .tui import run as run_tui
    run_tui(limit=args.limit, interval=args.interval)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="csm", description="Copilot Session Manager")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("scan", help="scan all sources once")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("watch", help="continuously poll all sources")
    sp.add_argument("--interval", type=float, default=5.0)
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("list", help="list known sessions (hides empty by default)")
    sp.add_argument("--source")
    sp.add_argument("--workspace")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--all", "-a", action="store_true",
                    help="include empty sessions (e.g. Codespaces placeholder chats)")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("show", help="show one session by id")
    sp.add_argument("id")
    sp.add_argument("--no-fetch", action="store_true",
                    help="don't lazy-fetch transcripts for cloud agent sessions")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("sources", help="per-source rollup: counts and last activity")
    sp.set_defaults(func=cmd_sources)

    sp = sub.add_parser("open", help="jump back to the session's origin (VS Code window or PR)")
    sp.add_argument("id")
    sp.add_argument("--print", action="store_true",
                    help="print the resolved command instead of executing it")
    sp.add_argument("--new-window", action="store_true",
                    help="for VS Code targets, open a new window instead of reusing")
    sp.add_argument("--browser", action="store_true",
                    help="force browser fallback (e.g. open the PR even for vscode_chat)")
    sp.set_defaults(func=cmd_open)

    sp = sub.add_parser("new", help="start a new Copilot CLI session in a fresh terminal (defaults to $PWD)")
    sp.add_argument("cwd", nargs="?", default=None,
                    help="directory to start the session in (defaults to $PWD)")
    sp.add_argument("--print", action="store_true",
                    help="print the resolved command instead of executing it")
    sp.set_defaults(func=cmd_new)

    sp = sub.add_parser("send", help="send a follow-up message to a Copilot CLI session")
    sp.add_argument("id")
    sp.add_argument("message")
    sp.add_argument("--allow-all-tools", action="store_true",
                     help="pass through --allow-all-tools; Copilot CLI requires this for non-interactive -p mode")
    sp.add_argument("--cwd",
                     help="override the session cwd before running `copilot -p`")
    sp.add_argument("--print", action="store_true",
                     help="print the resolved command instead of executing it")
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("search", help="full-text search across all session transcripts (FTS5)")
    sp.add_argument("query", help="search query (literal phrase by default; use AND/OR/quotes for FTS5 syntax)")
    sp.add_argument("--source", help="restrict to one source (vscode_chat, copilot_cli, gh_agent)")
    sp.add_argument("--workspace", help="filter by workspace substring")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("tui", help="interactive TUI (auto-rescan every 5s)")
    from . import tui as _tui
    sp.add_argument("--limit", type=int, default=_tui.DEFAULT_LIMIT)
    sp.add_argument("--interval", type=float, default=5.0)
    sp.set_defaults(func=cmd_tui)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
