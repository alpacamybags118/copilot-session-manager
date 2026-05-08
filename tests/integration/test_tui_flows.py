from __future__ import annotations

import re
import subprocess
from types import SimpleNamespace

import pytest

from csm import db
from .conftest import BACKSPACE, ENTER, ESC, FakeStdscr, keys


class StubScanner:
    def __init__(self, *, interval: float = 5.0, changes: dict[str, str] | None = None):
        self.interval = interval
        self._changes = dict(changes or {})
        self.triggered = 0
        self.stopped = 0
        self._status = {
            "last_run_at": None,
            "last_result": (5, 0),
            "last_error": None,
            "scanning": False,
        }

    def consume_changes(self) -> dict[str, str]:
        out = self._changes
        self._changes = {}
        return out

    def status(self) -> dict:
        return dict(self._status)

    def trigger(self) -> None:
        self.triggered += 1

    def stop(self) -> None:
        self.stopped += 1


def _make_state(*, selected: int = 0) -> dict:
    return {
        "include_empty": False,
        "selected": selected,
        "filter": "",
        "filter_mode": False,
        "filter_buf": "",
        "flash": "",
        "flash_until": 0.0,
        "highlight": {},
        "notify": False,
    }


def _rows(*, include_empty: bool = False, query: str = "") -> list[dict]:
    from csm import tui

    return tui._fetch_recent(10, include_empty, query)


def _row_index(session_id: str, *, include_empty: bool = False, query: str = "") -> int:
    rows = _rows(include_empty=include_empty, query=query)
    return next(i for i, row in enumerate(rows) if row["id"] == session_id)


def _session(session_id: str) -> dict:
    conn = db.connect()
    row = conn.execute(
        "SELECT id, source, native_id, workspace, title, message_count, last_activity "
        "FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    assert row is not None
    return dict(row)


def _run_main_loop(scr: FakeStdscr, *, state: dict | None = None, limit: int = 10) -> dict:
    from csm import tui

    tui._main_loop(scr, StubScanner(), limit=limit, state=state or _make_state())
    return state or _make_state()


def _tail_from_last(text: str, marker: str) -> str:
    idx = text.rfind(marker)
    assert idx >= 0, f"marker {marker!r} not found in rendered output"
    return text[idx:]


def test_list_view_shows_seeded_sessions(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=keys("q"))
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    text = scr.all_text()
    assert "Rebase open PRs in internal-statuspage" in text
    assert "Add FTS5 search and csm send" in text
    assert "Migrate ESLint 8 → 9" in text
    assert "Update Coverage Requests List" in text
    assert "Fix mypy errors" in text
    assert "workspaces/foo" not in text


def test_list_view_toggle_a_shows_empty_codespace(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=keys("a", "q"))
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert "workspaces/foo" in scr.all_text()


def test_list_view_filter_with_slash(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=[ord("/")] + list(map(ord, "eslint")) + [ENTER, ord("q")])
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    tail = _tail_from_last(scr.all_text(), "filter: eslint")
    assert "Migrate ESLint 8 → 9" in tail
    assert "Rebase open PRs in internal-statuspage" not in tail


def test_list_view_navigation_jk(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=keys("j", "j", "q"))
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert state["selected"] == 2


def test_list_view_help_via_question_mark(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=keys("?", "q", "q"))
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    text = scr.all_text()
    assert any(title in text for title, _items in tui._HELP_SECTIONS)


def test_list_view_help_via_slash_help_shortcut(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=[ord("/")] + list(map(ord, "help")) + [ENTER, ord("q"), ord("q")])
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    text = scr.all_text()
    assert any(title in text for title, _items in tui._HELP_SECTIONS)


def test_search_flow_finds_seeded_messages(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=[ord("f")] + list(map(ord, "rebase")) + [ENTER, ord("q"), ord("q")])
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    text = scr.all_text()
    assert "<<rebase>>" in text
    assert "copilot_cli" in text


def test_search_flow_no_results(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(
        height=30,
        width=120,
        keys=[ord("f")] + list(map(ord, "xyzzynonexistent")) + [ENTER, ord("q"), ord("q")],
    )
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert "(no matches)" in scr.all_text()


def test_search_flow_open_picks_session(seeded_db, patch_curses, monkeypatch: pytest.MonkeyPatch):
    from csm import tui

    opened: list[dict] = []
    monkeypatch.setattr(tui, "_open_session", lambda state, session: opened.append(session))

    scr = FakeStdscr(height=30, width=120, keys=[ord("f")] + list(map(ord, "rebase")) + [ENTER, ENTER, ord("q")])
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert [session["id"] for session in opened] == ["cli-rebase"]


def test_search_flow_esc_cancels_prompt(seeded_db, patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=[ord("f"), ESC, ord("q")])
    state = _make_state()

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert state["flash"] == ""
    assert state["filter_mode"] is False
    assert "search:" not in scr.all_text()


def test_send_flow_runs_subprocess_for_copilot_cli(seeded_db, patch_curses, monkeypatch: pytest.MonkeyPatch):
    from csm import tui

    calls: list[tuple[list[str], str | None]] = []

    monkeypatch.setattr(tui.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    monkeypatch.setattr(tui.curses, "endwin", lambda: None, raising=False)
    monkeypatch.setattr("builtins.input", lambda: "")

    def fake_run(cmd, cwd=None):
        calls.append((list(cmd), cwd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(tui.subprocess, "run", fake_run)

    state = _make_state(selected=_row_index("cli-rebase"))
    scr = FakeStdscr(height=30, width=120, keys=[ord("m")] + list(map(ord, "hello")) + [ENTER, ord("q")])

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert len(calls) == 1
    cmd, cwd = calls[0]
    assert cmd[:3] == ["/bin/copilot", "-p", "hello"]
    assert "--resume=cli-rebase" in cmd
    assert "--allow-all-tools" in cmd
    assert cwd == "/tmp/repos/internal-statuspage"


def test_send_flow_unsupported_source_flashes(seeded_db, patch_curses):
    from csm import tui

    state = _make_state(selected=_row_index("vsc-eslint"))
    scr = FakeStdscr(height=30, width=120, keys=keys("m", "q"))

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert "not supported" in state["flash"]


def test_send_flow_no_copilot_binary_flashes(seeded_db, patch_curses, monkeypatch: pytest.MonkeyPatch):
    from csm import tui

    monkeypatch.setattr(tui.shutil, "which", lambda _name: None)

    state = _make_state(selected=_row_index("cli-rebase"))
    scr = FakeStdscr(height=30, width=120, keys=keys("m", "q"))

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert "not found" in state["flash"] or "PATH" in state["flash"]


def test_send_flow_esc_cancels(seeded_db, patch_curses, monkeypatch: pytest.MonkeyPatch):
    from csm import tui

    calls: list[tuple[list[str], str | None]] = []
    monkeypatch.setattr(tui.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    monkeypatch.setattr(tui.curses, "endwin", lambda: None, raising=False)
    monkeypatch.setattr("builtins.input", lambda: "")
    monkeypatch.setattr(tui.subprocess, "run", lambda cmd, cwd=None: calls.append((list(cmd), cwd)))

    state = _make_state(selected=_row_index("cli-rebase"))
    scr = FakeStdscr(height=30, width=120, keys=[ord("m"), ESC, ord("q")])

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    assert calls == []
    assert "cancelled" in state["flash"]


def test_show_pane_renders_messages(seeded_db, patch_curses):
    from csm import tui

    state = _make_state(selected=_row_index("cli-rebase"))
    scr = FakeStdscr(height=30, width=120, keys=keys("s", "q", "q"))

    tui._main_loop(scr, StubScanner(), limit=10, state=state)

    text = scr.all_text()
    assert "can you rebase my open PRs in github/internal-statuspage?" in text
    assert "Rebased #6042 and #5977 successfully." in text


def test_show_pane_scroll_g_G(seeded_db, seeded_conn, patch_curses):
    from csm import tui

    row = seeded_conn.execute(
        "SELECT id, source, native_id, workspace, title, message_count, last_activity "
        "FROM sessions WHERE id = ?",
        ("cli-rebase",),
    ).fetchone()
    assert row is not None
    scr = FakeStdscr(height=8, width=50, keys=keys("G", "g", "q"))

    tui._show_pane(scr, dict(row))

    text = scr.all_text()
    footers = re.findall(r"line (\d+)-(\d+) / (\d+)", text)
    assert len(footers) >= 2
    assert footers[0][0] == "1"
    assert any(start != "1" for start, _end, _total in footers[1:])


def test_help_pane_lists_all_sections(patch_curses):
    from csm import tui

    scr = FakeStdscr(height=60, width=120, keys=keys("q"))

    tui._help_pane(scr)

    text = scr.all_text()
    assert "List view" in text
    assert "Transcript pane (s)" in text
    assert "Search results pane (f)" in text
    assert "Send prompt (m)" in text
    assert "Equivalent CLI commands" in text


def test_help_pane_question_mark_closes(patch_curses):
    from csm import tui

    scr = FakeStdscr(height=30, width=120, keys=keys("?"))

    tui._help_pane(scr)

    assert scr.refresh_count >= 1


def test_help_pane_scroll(patch_curses):
    from csm import tui

    scr = FakeStdscr(height=8, width=80, keys=keys("G", "q"))

    tui._help_pane(scr)

    text = scr.all_text()
    footers = re.findall(r"line (\d+)-(\d+) / (\d+)", text)
    assert len(footers) >= 2
    assert footers[0][0] == "1"
    assert any(start != "1" for start, _end, _total in footers[1:])
