from __future__ import annotations

import subprocess

import pytest

from csm import cli
from tests.conftest import insert_messages, insert_session


def test_main_no_args_exits_with_help():
    with pytest.raises(SystemExit):
        cli.main([])


def test_cmd_list_no_sessions_prints_hint(tmp_db, capsys):
    assert cli.main(["list"]) == 0

    captured = capsys.readouterr()
    assert "no sessions" in captured.out.lower()


def test_cmd_list_filters_by_source(conn, capsys):
    insert_session(conn, id="copilot-1", source="copilot_cli", title="copilot title", message_count=1)
    insert_session(conn, id="vscode-1", source="vscode_chat", title="vscode title", message_count=1)

    assert cli.main(["list", "--source", "copilot_cli"]) == 0

    captured = capsys.readouterr()
    assert "copilot title" in captured.out
    assert "vscode title" not in captured.out


def test_cmd_list_hides_empty_by_default(conn, capsys):
    insert_session(conn, source="vscode_chat", message_count=0, title="empty title")

    assert cli.main(["list"]) == 0
    captured = capsys.readouterr()
    assert "no sessions" in captured.out.lower()

    assert cli.main(["list", "--all"]) == 0
    captured = capsys.readouterr()
    assert "empty title" in captured.out


def test_cmd_show_unknown_id_returns_1(tmp_db, capsys):
    assert cli.main(["show", "missing"]) == 1

    captured = capsys.readouterr()
    assert "no session" in captured.err.lower()


def test_cmd_show_prints_messages(conn, capsys, monkeypatch):
    insert_session(conn, id="s1", message_count=2)
    insert_messages(
        conn,
        "s1",
        [
            {"role": "user", "text": "first message", "timestamp": 1_700_000_000},
            {"role": "assistant", "text": "second message", "timestamp": 1_700_000_001},
        ],
    )
    monkeypatch.setattr(
        cli.os,
        "get_terminal_size",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()),
    )

    assert cli.main(["show", "s1", "--no-fetch"]) == 0

    captured = capsys.readouterr()
    assert "first message" in captured.out
    assert "second message" in captured.out


def test_cmd_search_no_matches(tmp_db, capsys):
    assert cli.main(["search", "anything"]) == 0

    captured = capsys.readouterr()
    assert "(no matches)" in captured.out


def test_cmd_search_finds_message(conn, capsys):
    insert_session(conn, id="search-me", message_count=1, title="search title")
    insert_messages(
        conn,
        "search-me",
        [{"role": "user", "text": "unique-cli-token", "timestamp": 1_700_000_000}],
    )

    assert cli.main(["search", "unique-cli-token"]) == 0

    captured = capsys.readouterr()
    assert "search-me" in captured.out


def test_cmd_search_bad_query_returns_2(tmp_db, capsys):
    assert cli.main(["search", "   "]) == 2

    captured = capsys.readouterr()
    assert "bad query" in captured.err.lower()


def test_cmd_open_unknown_id_returns_1(tmp_db, capsys):
    assert cli.main(["open", "missing"]) == 1

    captured = capsys.readouterr()
    assert "no session" in captured.err.lower()


def test_cmd_open_print_mode_does_not_execute(conn, capsys, monkeypatch):
    insert_session(conn, id="s1", source="copilot_cli", native_id="abc", message_count=1)
    monkeypatch.setattr("csm.opener.platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "csm.opener.shutil.which",
        lambda name: "/usr/local/bin/copilot" if name == "copilot" else None,
    )
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return object()

    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)

    assert cli.main(["open", "s1", "--print"]) == 0

    captured = capsys.readouterr()
    assert "$ open" in captured.out
    assert ".command" in captured.out
    assert calls == []


def test_cmd_send_unknown_id_returns_1(tmp_db, capsys):
    assert cli.main(["send", "missing", "hi"]) == 1

    captured = capsys.readouterr()
    assert "no session" in captured.err.lower()


def test_cmd_send_unsupported_source_returns_2(conn, capsys):
    insert_session(conn, id="s1", source="vscode_chat", message_count=1)

    assert cli.main(["send", "s1", "hi"]) == 2

    captured = capsys.readouterr()
    assert "not yet supported" in captured.err.lower()


def test_cmd_send_no_copilot_binary(conn, capsys, monkeypatch):
    insert_session(conn, id="s1", source="copilot_cli", native_id="abc", workspace=".", message_count=1)
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cli.os.path, "isdir", lambda path: True)

    rc = cli.main(["send", "s1", "hi"])

    captured = capsys.readouterr()
    assert rc != 0
    assert "copilot cli not found" in captured.err.lower()


def test_cmd_send_print_mode(conn, tmp_path, capsys, monkeypatch):
    insert_session(conn, id="s1", source="copilot_cli", native_id="abc", workspace=str(tmp_path), message_count=1)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.main(["send", "s1", "hi", "--print"]) == 0

    captured = capsys.readouterr()
    assert "$ /bin/copilot -p hi --resume=abc" in captured.out
    assert calls == []


def test_cmd_send_executes_subprocess_run(conn, tmp_path, monkeypatch):
    insert_session(conn, id="s1", source="copilot_cli", native_id="abc", workspace=str(tmp_path), message_count=1)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.main(["send", "s1", "hi"]) == 0
    assert len(calls) == 1
    assert calls[0][0] == ["/bin/copilot", "-p", "hi", "--resume=abc"]
    assert calls[0][1]["cwd"] == str(tmp_path)
    assert calls[0][1]["check"] is False


def test_cmd_send_passes_allow_all_tools_when_flag_set(conn, tmp_path, monkeypatch):
    insert_session(conn, id="s1", source="copilot_cli", native_id="abc", workspace=str(tmp_path), message_count=1)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.main(["send", "s1", "hi", "--allow-all-tools"]) == 0
    assert calls[0][0] == ["/bin/copilot", "-p", "hi", "--resume=abc", "--allow-all-tools"]


def test_cmd_new_print_mode_does_not_execute(tmp_db, capsys, monkeypatch, tmp_path):
    """`csm new <path> --print` resolves the command without running it."""
    monkeypatch.setattr("csm.opener.platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "csm.opener.shutil.which",
        lambda name: "/usr/local/bin/copilot" if name == "copilot" else None,
    )
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)
    calls = []
    monkeypatch.setattr(cli.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))

    assert cli.main(["new", str(tmp_path), "--print"]) == 0

    captured = capsys.readouterr()
    assert "$ open" in captured.out
    assert ".command" in captured.out
    assert calls == []


def test_cmd_new_defaults_to_pwd(tmp_db, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr("csm.opener.platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "csm.opener.shutil.which",
        lambda name: "/usr/local/bin/copilot" if name == "copilot" else None,
    )
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)
    # Run from a known cwd so the default flows through getcwd.
    monkeypatch.chdir(tmp_path)

    assert cli.main(["new", "--print"]) == 0

    out = capsys.readouterr().out
    # Pull the generated script path from the printed line and check cwd.
    script_path = out.strip().split()[-1]
    assert str(tmp_path) in open(script_path).read()


def test_cmd_new_rejects_nonexistent_cwd(tmp_db, capsys, monkeypatch):
    assert cli.main(["new", "/this/does/not/exist", "--print"]) == 1
    assert "does not exist" in capsys.readouterr().err
