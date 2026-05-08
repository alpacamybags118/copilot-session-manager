"""Shared fixtures and helpers for integration tests.

Two big helpers live here:

* ``seeded_db`` – a populated inbox DB representing a realistic mix of
  copilot_cli, vscode_chat, and gh_agent sessions across multiple
  workspaces, with messages spanning a date range. Tests can assert
  against deterministic ids/timestamps.

* ``FakeStdscr`` + ``FakeCurses`` – a tiny in-process curses double the
  TUI loop can drive without a real terminal. ``FakeStdscr`` records every
  ``addnstr`` call (so tests can grep the rendered text) and dequeues
  ``getch`` results from a scripted key sequence. Combined with
  ``patch_curses(monkeypatch)`` this lets us exercise ``_main_loop`` and
  the modal panes without subprocesses or TTYs.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

import pytest

from csm import db as db_module


# ───────────────────────── seeded inbox ──────────────────────────────────────


# Stable epoch base so tests can assert on exact timestamps without
# leaking real wall-clock time. 2026-01-01 00:00 UTC.
_T0 = 1_767_225_600


@dataclass
class SeedSession:
    id: str
    source: str
    workspace: str
    title: str
    minute_offset: int   # minutes from _T0 for last_activity
    messages: list[tuple[str, str, int]] = field(default_factory=list)
    """Tuples of (role, text, minute_offset_from_T0)."""
    extra_json: Optional[str] = None

    @property
    def native_id(self) -> str:
        return self.id


SEED: list[SeedSession] = [
    SeedSession(
        id="cli-rebase",
        source="copilot_cli",
        workspace="/tmp/repos/internal-statuspage",
        title="Rebase open PRs in internal-statuspage",
        minute_offset=10,
        messages=[
            ("user",      "can you rebase my open PRs in github/internal-statuspage?", 0),
            ("assistant", "Three PRs found; #5937 has conflicts so a rebase will fail.", 1),
            ("user",      "do the other two then",                                     5),
            ("assistant", "Rebased #6042 and #5977 successfully.",                     10),
        ],
    ),
    SeedSession(
        id="cli-search-feature",
        source="copilot_cli",
        workspace="/tmp/repos/copilot-session-manager",
        title="Add FTS5 search and csm send",
        minute_offset=120,
        messages=[
            ("user",      "any ideas for new features i could add to this copilot session manager?", 30),
            ("assistant", "csm send for follow-ups, FTS5 full-text search, etc.",                    31),
            ("user",      "lets do those",                                                            60),
            ("assistant", "Wired up `csm search` and `csm send`. Snippet markers via bm25.",         120),
        ],
    ),
    SeedSession(
        id="vsc-eslint",
        source="vscode_chat",
        workspace="/tmp/repos/frontend-app",
        title="Migrate ESLint 8 → 9",
        minute_offset=-1440,  # yesterday
        messages=[
            ("user",      "help me migrate the frontend project from eslint 8 to eslint 9",   -1500),
            ("assistant", "I'll walk you through the flat-config migration step by step.",    -1499),
        ],
    ),
    SeedSession(
        id="vsc-empty-codespace",
        source="vscode_chat",
        workspace="vscode-remote://codespace+abc/workspaces/foo",
        title="",
        minute_offset=-60,
        messages=[],  # placeholder Codespaces chat
    ),
    SeedSession(
        id="gh-agent-pr",
        source="gh_agent",
        workspace="github/internal-statuspage",
        title="Update Coverage Requests List",
        minute_offset=240,
        # gh_agent sessions intentionally have message_count=0 at scan time
        messages=[],
        extra_json='{"pull_request_url":"https://github.com/github/internal-statuspage/pull/6040"}',
    ),
    SeedSession(
        id="cli-typecheck",
        source="copilot_cli",
        workspace="/tmp/repos/internal-statuspage",
        title="Fix mypy errors",
        minute_offset=-300,
        messages=[
            ("user",      "fix the mypy errors in src/handlers",          -310),
            ("assistant", "Found 4 unique-token errors. Patching now.",   -305),
            ("user",      "thanks",                                       -301),
        ],
    ),
]


def _seed_into(conn) -> None:
    for s in SEED:
        last = _T0 + s.minute_offset * 60
        # gh_agent rows have message_count=0 by convention even when messages
        # exist; keep that contract here so tests reflect reality.
        msg_count = 0 if s.source == "gh_agent" else sum(
            1 for r, _, _ in s.messages if r == "user"
        )
        db_module.upsert_session(conn, {
            "id": s.id,
            "source": s.source,
            "native_id": s.native_id,
            "workspace": s.workspace,
            "title": s.title,
            "status": "idle",
            "message_count": msg_count,
            "created_at": _T0 + (s.messages[0][2] * 60) if s.messages else last,
            "last_activity": last,
            "source_path": f"/tmp/seed/{s.id}",
            "source_mtime": last,
            "extra_json": s.extra_json,
        })
        if s.messages:
            db_module.replace_messages(conn, s.id, [
                {"role": r, "text": t, "timestamp": _T0 + (m * 60)}
                for r, t, m in s.messages
            ])
    conn.commit()


@pytest.fixture
def seeded_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Path to a fresh inbox DB pre-populated with SEED data.

    Also patches ``db.DEFAULT_DB_PATH`` and ``CSM_DB`` so any code that
    calls ``db.connect()`` lands on this DB without further setup.
    """
    db_path = tmp_path / "inbox.db"
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setenv("CSM_DB", str(db_path))
    conn = db_module.connect(db_path)
    _seed_into(conn)
    conn.close()
    return db_path


@pytest.fixture
def seeded_conn(seeded_db: Path):
    c = db_module.connect(seeded_db)
    yield c
    c.close()


# ───────────────────────── curses doubles ────────────────────────────────────


@dataclass
class _Drawn:
    """One recorded addnstr call."""
    y: int
    x: int
    text: str
    n: int
    attr: int


class FakeStdscr:
    """Minimal curses window stand-in.

    Records every ``addnstr`` and dequeues ``getch`` results from a
    scripted key sequence. ``rendered_text()`` flattens what's currently
    on screen to a single string for substring assertions.
    """

    def __init__(self, *, height: int = 30, width: int = 120,
                 keys: Iterable[int] = ()):
        self._h = height
        self._w = width
        # Per-frame buffer; cleared on erase()/clear().
        self.frame: list[_Drawn] = []
        # Append-only history of every frame ever drawn (just text).
        self.history: list[list[_Drawn]] = []
        self._keys: deque[int] = deque(keys)
        self.refresh_count = 0

    # ── curses surface ────────────────────────────────────────────────
    def getmaxyx(self) -> tuple[int, int]:
        return (self._h, self._w)

    def addnstr(self, y: int, x: int, s: str, n: int, attr: int = 0) -> None:
        self.frame.append(_Drawn(y=y, x=x, text=s, n=n, attr=attr))

    def erase(self) -> None:
        if self.frame:
            self.history.append(list(self.frame))
        self.frame = []

    def clear(self) -> None:
        self.erase()

    def refresh(self) -> None:
        self.refresh_count += 1

    def move(self, y: int, x: int) -> None:
        pass

    def clrtoeol(self) -> None:
        pass

    def nodelay(self, flag: bool) -> None:
        pass

    def timeout(self, ms: int) -> None:
        pass

    def keypad(self, flag: bool) -> None:
        pass

    def getch(self) -> int:
        if not self._keys:
            # Treat a drained queue as 'q' so loops always terminate.
            return ord("q")
        return self._keys.popleft()

    # ── test helpers ──────────────────────────────────────────────────
    def push_keys(self, keys: Iterable[int]) -> None:
        self._keys.extend(keys)

    def rendered_text(self, *, frame_index: int = -1) -> str:
        """All text from the most recently completed frame (default).

        ``frame_index=-1`` returns the latest finished frame from history;
        if nothing has been erase()'d yet, returns the in-progress frame.
        """
        frames = self.history if self.history else [self.frame]
        idx = frame_index if frame_index >= 0 else len(frames) + frame_index
        idx = max(0, min(idx, len(frames) - 1))
        return "\n".join(d.text for d in frames[idx])

    def all_text(self) -> str:
        """Every line ever drawn, across all frames. Useful for sloppy
        substring assertions when you don't care which frame painted it."""
        out: list[str] = []
        for frame in self.history:
            out.extend(d.text for d in frame)
        out.extend(d.text for d in self.frame)
        return "\n".join(out)


def _key(c: str) -> int:
    """Translate a single character to its key code."""
    return ord(c)


def keys(*items) -> list[int]:
    """Build a key sequence. Strings are split into their characters; ints
    pass through. Use this to make tests readable:
        keys('f', 'rebase', '\n', 'q')
    """
    out: list[int] = []
    for item in items:
        if isinstance(item, int):
            out.append(item)
        else:
            for ch in item:
                out.append(ord(ch))
    return out


ENTER = 10
ESC = 27
BACKSPACE = 127


@pytest.fixture
def patch_curses(monkeypatch: pytest.MonkeyPatch):
    """Stub out ``curses`` calls the TUI relies on at module scope.

    Returns a small namespace exposing the patched constants for tests
    that need to push special keys (KEY_DOWN etc.).
    """
    import curses

    # No-op the global side effects.
    monkeypatch.setattr(curses, "curs_set", lambda *_: None, raising=False)
    monkeypatch.setattr(curses, "start_color", lambda: None, raising=False)
    monkeypatch.setattr(curses, "use_default_colors", lambda: None, raising=False)
    monkeypatch.setattr(curses, "init_pair", lambda *_: None, raising=False)
    monkeypatch.setattr(curses, "color_pair", lambda _i: 0, raising=False)
    monkeypatch.setattr(curses, "flash", lambda: None, raising=False)
    monkeypatch.setattr(curses, "beep", lambda: None, raising=False)

    # ``curses.wrapper`` would init a real TTY. Replace with a passthrough.
    def _wrapper(fn, *a, **kw):
        # Tests instead call _main_loop directly with a FakeStdscr.
        raise RuntimeError("curses.wrapper should not be reached in tests; "
                           "drive _main_loop directly with a FakeStdscr")
    monkeypatch.setattr(curses, "wrapper", _wrapper, raising=False)

    return curses
