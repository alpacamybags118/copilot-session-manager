from __future__ import annotations

import subprocess

from csm import db, opener
from tests.conftest import insert_session


def _session_row(conn, **kwargs):
    session_id = kwargs.get("id", "s1")
    insert_session(conn, **kwargs)
    return conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()


def test_resolve_copilot_cli_macos_uses_default_terminal(conn, monkeypatch, tmp_path):
    monkeypatch.setattr(opener.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener.shutil, "which", lambda name: "/usr/local/bin/copilot" if name == "copilot" else None)
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)

    row = _session_row(conn, native_id="abc", workspace="/tmp/repo")

    action = opener.resolve(row)

    assert action.kind == "copilot_cli_resume"
    # Default path: `open <script.command>` lets macOS pick the default handler.
    assert action.cmd[0] == "open"
    assert action.cmd[-1].endswith(".command")
    script_body = open(action.cmd[-1]).read()
    assert "cd /tmp/repo" in script_body
    assert "--resume=abc" in script_body


def test_resolve_copilot_cli_macos_respects_csm_terminal_app(conn, monkeypatch):
    monkeypatch.setattr(opener.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener.shutil, "which", lambda name: "/usr/local/bin/copilot" if name == "copilot" else None)
    monkeypatch.setenv("CSM_TERMINAL_APP", "Ghostty")

    row = _session_row(conn, native_id="abc", workspace="/tmp/repo")

    action = opener.resolve(row)

    assert action.kind == "copilot_cli_resume"
    assert action.cmd[:3] == ["open", "-a", "Ghostty"]
    assert action.cmd[-1].endswith(".command")


def test_resolve_copilot_cli_macos_uses_bundle_id_for_known_terminal(conn, monkeypatch):
    """When the LaunchServices handler is a real bundle id, dispatch with `open -b`."""
    monkeypatch.setattr(opener.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener.shutil, "which", lambda name: "/usr/local/bin/copilot" if name == "copilot" else None)
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)
    monkeypatch.setattr(opener, "_macos_default_terminal_bundle", lambda: "com.mitchellh.ghostty")

    row = _session_row(conn, native_id="abc", workspace="/tmp/repo")

    action = opener.resolve(row)

    assert action.cmd[:3] == ["open", "-b", "com.mitchellh.ghostty"]


def test_macos_default_terminal_bundle_uses_term_program_fallback(monkeypatch, tmp_path):
    """If the LaunchServices plist doesn't bind a non-Terminal app, fall back to $TERM_PROGRAM."""
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)
    # Point the plist lookup at an empty file so we skip straight to $TERM_PROGRAM.
    fake_plist = tmp_path / "ls.plist"
    import plistlib
    fake_plist.write_bytes(plistlib.dumps({"LSHandlers": []}))
    real_expanduser = opener.os.path.expanduser
    monkeypatch.setattr(
        opener.os.path,
        "expanduser",
        lambda p: str(fake_plist) if "LaunchServices" in p else real_expanduser(p),
    )
    monkeypatch.setenv("TERM_PROGRAM", "ghostty")

    assert opener._macos_default_terminal_bundle() == "com.mitchellh.ghostty"


def test_macos_default_terminal_bundle_returns_none_for_apple_terminal(monkeypatch, tmp_path):
    """We treat com.apple.terminal as 'no preference' so `open` uses its own default."""
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    fake_plist = tmp_path / "ls.plist"
    import plistlib
    fake_plist.write_bytes(plistlib.dumps({"LSHandlers": [
        {"LSHandlerContentType": "public.unix-executable",
         "LSHandlerRoleAll": "com.apple.terminal"},
    ]}))
    real_expanduser = opener.os.path.expanduser
    monkeypatch.setattr(
        opener.os.path,
        "expanduser",
        lambda p: str(fake_plist) if "LaunchServices" in p else real_expanduser(p),
    )

    assert opener._macos_default_terminal_bundle() is None


def test_resolve_copilot_cli_no_binary(conn, monkeypatch):
    monkeypatch.setattr(opener.shutil, "which", lambda _name: None)

    row = _session_row(conn)

    action = opener.resolve(row)

    assert action.kind == "noop"
    assert "install" in action.note.lower()


def test_resolve_copilot_cli_no_workspace_falls_back_to_home(conn, monkeypatch):
    monkeypatch.setattr(opener.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener.shutil, "which", lambda name: "/usr/local/bin/copilot" if name == "copilot" else None)

    row = _session_row(conn, workspace=None, native_id="abc")

    action = opener.resolve(row)

    assert action.kind == "copilot_cli_resume"
    script_body = open(action.cmd[-1]).read()
    assert "--resume=abc" in script_body
    assert "cd " not in script_body


def test_resolve_copilot_cli_linux_picks_first_terminal(conn, monkeypatch):
    def fake_which(name):
        mapping = {
            "copilot": "/usr/local/bin/copilot",
            "gnome-terminal": "/usr/bin/gnome-terminal",
        }
        return mapping.get(name)

    monkeypatch.setattr(opener.platform, "system", lambda: "Linux")
    monkeypatch.setattr(opener.shutil, "which", fake_which)

    row = _session_row(conn, native_id="abc")

    action = opener.resolve(row)

    assert action.kind == "copilot_cli_resume"
    assert action.cmd[0] == "gnome-terminal"


def test_resolve_copilot_cli_linux_no_terminal(conn, monkeypatch):
    monkeypatch.setattr(opener.platform, "system", lambda: "Linux")
    monkeypatch.setattr(opener.shutil, "which", lambda name: "/usr/local/bin/copilot" if name == "copilot" else None)

    row = _session_row(conn, native_id="abc")

    action = opener.resolve(row)

    assert action.kind == "noop"
    assert "run manually" in action.note.lower()


def test_resolve_vscode_chat_local_path(conn, monkeypatch):
    monkeypatch.setattr(opener, "find_vscode_cli", lambda: "/usr/bin/code")

    row = _session_row(conn, source="vscode_chat", workspace="/tmp/myproj")

    action = opener.resolve(row)

    assert action.kind == "vscode_folder"
    assert "-r" in action.cmd
    assert "/tmp/myproj" in action.cmd


def test_resolve_vscode_chat_new_window_flag(conn, monkeypatch):
    monkeypatch.setattr(opener, "find_vscode_cli", lambda: "/usr/bin/code")

    row = _session_row(conn, source="vscode_chat", workspace="/tmp/myproj")

    action = opener.resolve(row, reuse=False)

    assert action.kind == "vscode_folder"
    assert "-n" in action.cmd
    assert "-r" not in action.cmd


def test_resolve_vscode_chat_remote_uri(conn, monkeypatch):
    monkeypatch.setattr(opener, "_platform_url_opener", lambda: ["open"])

    row = _session_row(
        conn,
        source="vscode_chat",
        workspace="vscode-remote://ssh-remote+box/path",
    )

    action = opener.resolve(row)

    assert action.kind == "vscode_remote_uri"
    assert action.target == "vscode://vscode-remote/ssh-remote+box/path"
    assert action.cmd == ["open", "vscode://vscode-remote/ssh-remote+box/path"]


def test_resolve_gh_agent_with_pr_url(conn, monkeypatch):
    monkeypatch.setattr(opener, "_platform_url_opener", lambda: ["open"])

    row = _session_row(
        conn,
        source="gh_agent",
        extra_json='{"pull_request_url":"https://github.com/foo/bar/pull/1"}',
    )

    action = opener.resolve(row)

    assert action.kind == "browser"
    assert action.target == "https://github.com/foo/bar/pull/1"


def test_resolve_gh_agent_falls_back_to_gh_view(conn):
    row = _session_row(conn, source="gh_agent", native_id="task-123", extra_json=None)

    action = opener.resolve(row)

    assert action.kind == "browser"
    assert action.cmd == ["gh", "agent-task", "view", "--web", "task-123"]


def test_resolve_gh_agent_noop_when_nothing(conn):
    row = _session_row(conn, source="gh_agent", native_id="task-123")
    conn.execute("UPDATE sessions SET native_id = '' WHERE id = ?", (row["id"],))
    conn.commit()
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (row["id"],)).fetchone()

    action = opener.resolve(row)

    assert action.kind == "noop"


def test_resolve_browser_only_for_vscode_chat_with_pr_url(conn, monkeypatch):
    monkeypatch.setattr(opener, "_platform_url_opener", lambda: ["open"])

    row = _session_row(
        conn,
        source="vscode_chat",
        extra_json='{"pull_request_url":"https://github.com/foo/bar/pull/1"}',
    )

    action = opener.resolve(row, browser_only=True)

    assert action.kind == "browser"


def test_resolve_browser_only_no_url(conn):
    row = _session_row(conn, source="vscode_chat", extra_json=None)

    action = opener.resolve(row, browser_only=True)

    assert action.kind == "noop"


def test_resolve_no_workspace_for_local_source(conn):
    row = _session_row(conn, source="vscode_chat", workspace=None)

    action = opener.resolve(row)

    assert action.kind == "noop"
    assert "no workspace" in action.note.lower()


def test_open_action_execute_invokes_popen(monkeypatch):
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return object()

    monkeypatch.setattr(opener.subprocess, "Popen", fake_popen)

    action = opener.OpenAction(kind="browser", target="echo", cmd=["echo", "hi"])

    assert action.execute() == 0
    assert len(calls) == 1
    assert calls[0][0] == ["echo", "hi"]
    assert calls[0][1]["start_new_session"] is True


def test_open_action_execute_noop_returns_1():
    action = opener.OpenAction(kind="noop", target="", cmd=[])

    assert action.execute() == 1


# ───────────────────── new_copilot_cli_session ───────────────────────────────


def test_new_copilot_cli_session_no_binary(monkeypatch):
    monkeypatch.setattr(opener.shutil, "which", lambda _name: None)

    action = opener.new_copilot_cli_session("/tmp/repo")

    assert action.kind == "noop"
    assert "not found" in action.note.lower()


def test_new_copilot_cli_session_macos_defaults_to_getcwd(monkeypatch, tmp_path):
    monkeypatch.setattr(opener.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener.shutil, "which", lambda name: "/opt/copilot" if name == "copilot" else None)
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)
    monkeypatch.setattr(opener.os, "getcwd", lambda: str(tmp_path))

    action = opener.new_copilot_cli_session()  # no explicit cwd

    assert action.kind == "copilot_cli_new"
    assert action.cmd[0] == "open"
    assert action.cmd[-1].endswith(".command")
    body = open(action.cmd[-1]).read()
    assert f"cd {str(tmp_path)!r}".replace("'", "'") in body or str(tmp_path) in body
    assert "--resume=" not in body  # NEW session, no resume flag
    assert "/opt/copilot" in body


def test_new_copilot_cli_session_macos_uses_provided_cwd(monkeypatch, tmp_path):
    monkeypatch.setattr(opener.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener.shutil, "which", lambda name: "/opt/copilot" if name == "copilot" else None)
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)

    action = opener.new_copilot_cli_session(str(tmp_path))

    assert action.kind == "copilot_cli_new"
    body = open(action.cmd[-1]).read()
    assert str(tmp_path) in body
    assert "--resume=" not in body
