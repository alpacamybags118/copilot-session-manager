from __future__ import annotations

import re
import subprocess
from pathlib import Path

from csm import cli
from csm import opener as opener_module


def _list_data_lines(output: str) -> list[str]:
    return [
        line for line in output.splitlines()
        if line and not line.startswith("LAST") and not set(line) <= {"-"}
    ]


def _search_result_id_lines(output: str) -> list[str]:
    return [line.strip() for line in output.splitlines() if line.startswith("  ")]


class RecordingPopen:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        return object()


class RecordingRun:
    def __init__(self, returncode: int = 0) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.returncode = returncode

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(args=cmd, returncode=self.returncode)


def test_list_default_hides_empty_vscode_codespace(seeded_db: Path, capsys) -> None:
    assert cli.main(["list"]) == 0

    out = capsys.readouterr().out
    for session_id in [
        "cli-rebase",
        "cli-search-feature",
        "cli-typecheck",
        "vsc-eslint",
        "gh-agent-pr",
    ]:
        assert session_id in out
    assert "vsc-empty-codespace" not in out



def test_list_all_includes_empty(seeded_db: Path, capsys) -> None:
    assert cli.main(["list", "-a"]) == 0

    out = capsys.readouterr().out
    assert "vsc-empty-codespace" in out



def test_list_filters_by_source_copilot_cli(seeded_db: Path, capsys) -> None:
    assert cli.main(["list", "--source", "copilot_cli"]) == 0

    rows = _list_data_lines(capsys.readouterr().out)
    assert len(rows) == 3
    assert all("copilot_cli" in row for row in rows)
    assert {session_id for session_id in ["cli-rebase", "cli-search-feature", "cli-typecheck"] if any(session_id in row for row in rows)} == {
        "cli-rebase",
        "cli-search-feature",
        "cli-typecheck",
    }



def test_list_filters_by_workspace_substring(seeded_db: Path, capsys) -> None:
    assert cli.main(["list", "--workspace", "internal-statuspage"]) == 0

    out = capsys.readouterr().out
    assert "cli-rebase" in out
    assert "gh-agent-pr" in out
    assert "cli-search-feature" not in out



def test_list_orders_by_last_activity_desc(seeded_db: Path, capsys) -> None:
    assert cli.main(["list"]) == 0

    out = capsys.readouterr().out
    assert out.index("gh-agent-pr") < out.index("cli-search-feature") < out.index("cli-rebase")



def test_show_by_id_prints_all_messages(seeded_db: Path, capsys) -> None:
    assert cli.main(["show", "cli-rebase", "--no-fetch"]) == 0

    out = capsys.readouterr().out
    for text in [
        "can you rebase my open PRs in github/internal-statuspage?",
        "Three PRs found; #5937 has conflicts so a rebase will fail.",
        "do the other two then",
        "Rebased #6042 and #5977 successfully.",
    ]:
        assert text in out



def test_show_unknown_id_returns_1_with_stderr(seeded_db: Path, capsys) -> None:
    assert cli.main(["show", "does-not-exist", "--no-fetch"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no session does-not-exist" in captured.err



def test_show_handles_empty_session_gracefully(seeded_db: Path, capsys) -> None:
    assert cli.main(["show", "vsc-empty-codespace", "--no-fetch"]) == 0

    out = capsys.readouterr().out
    assert "id:        vsc-empty-codespace" in out
    assert "source:    vscode_chat" in out
    assert "messages:  0" in out
    assert "(no messages)" in out



def test_search_finds_rebase_across_sources(seeded_db: Path, capsys) -> None:
    assert cli.main(["search", "rebase"]) == 0

    out = capsys.readouterr().out
    assert "cli-rebase" in out



def test_search_filters_by_source(seeded_db: Path, capsys) -> None:
    assert cli.main(["search", "rebase", "--source", "vscode_chat"]) == 0

    out = capsys.readouterr().out
    assert "(no matches)" in out



def test_search_with_workspace_filter(seeded_db: Path, capsys) -> None:
    assert cli.main(["search", "FTS5", "--workspace", "copilot-session-manager"]) == 0

    out = capsys.readouterr().out
    assert "cli-search-feature" in out
    assert "FTS5" in out



def test_search_unicode_token(seeded_conn, capsys) -> None:
    next_seq = seeded_conn.execute(
        "SELECT COALESCE(MAX(seq), -1) + 1 FROM messages WHERE session_id = ?",
        ("cli-search-feature",),
    ).fetchone()[0]
    seeded_conn.execute(
        "INSERT INTO messages (session_id, seq, role, text, timestamp) VALUES (?, ?, ?, ?, ?)",
        ("cli-search-feature", next_seq, "user", "contains 日本語 token", 1_767_226_000),
    )
    seeded_conn.commit()

    assert cli.main(["search", "日本語"]) == 0

    out = capsys.readouterr().out
    assert "cli-search-feature" in out
    assert "日本語" in out



def test_search_special_chars_no_crash(seeded_db: Path, capsys) -> None:
    assert cli.main(["search", "hello: world?"]) == 0

    out = capsys.readouterr().out
    assert "(no matches)" in out



def test_search_empty_query_returns_2(seeded_db: Path, capsys) -> None:
    assert cli.main(["search", ""]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "bad query" in captured.err



def test_search_limit_caps_results(seeded_conn, capsys) -> None:
    for index in range(5):
        session_id = f"limit-hit-{index}"
        last_activity = 1_767_230_000 + index
        seeded_conn.execute(
            """
            INSERT INTO sessions (
                id, source, native_id, workspace, title, status, message_count,
                created_at, last_activity, source_path, source_mtime, archived, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                session_id,
                "copilot_cli",
                session_id,
                f"/workspace/{index}",
                f"Limit test {index}",
                "idle",
                1,
                last_activity,
                last_activity,
                f"/seed/{session_id}",
                last_activity,
                None,
            ),
        )
        seeded_conn.execute(
            "INSERT INTO messages (session_id, seq, role, text, timestamp) VALUES (?, ?, ?, ?, ?)",
            (session_id, 0, "user", f"limittest token {index}", last_activity),
        )
    seeded_conn.commit()

    assert cli.main(["search", "limittest", "--limit", "2"]) == 0

    out = capsys.readouterr().out
    assert len(_search_result_id_lines(out)) <= 2



def test_open_print_mode_for_copilot_cli_prints_resume_command(seeded_db: Path, capsys, monkeypatch) -> None:
    popen = RecordingPopen()
    monkeypatch.setattr(opener_module.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    monkeypatch.setattr(opener_module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener_module.subprocess, "Popen", popen)
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)

    assert cli.main(["open", "cli-rebase", "--print"]) == 0

    out = capsys.readouterr().out
    # The dispatch cmd is `open <script>.command`; the resume flag lives in the script.
    assert "$ open" in out
    # Pull the script path out of the printed line and verify its contents.
    script_path = out.strip().split()[-1]
    assert script_path.endswith(".command")
    assert "--resume=cli-rebase" in open(script_path).read()
    assert popen.calls == []



def test_open_executes_for_copilot_cli(seeded_db: Path, monkeypatch) -> None:
    popen = RecordingPopen()
    monkeypatch.setattr(opener_module.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    monkeypatch.setattr(opener_module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(opener_module.subprocess, "Popen", popen)
    monkeypatch.delenv("CSM_TERMINAL_APP", raising=False)

    assert cli.main(["open", "cli-rebase"]) == 0
    assert len(popen.calls) == 1
    assert popen.calls[0][0][0] == "open"



def test_open_for_gh_agent_uses_pr_url(seeded_db: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(opener_module.platform, "system", lambda: "Darwin")

    assert cli.main(["open", "gh-agent-pr", "--print"]) == 0

    out = capsys.readouterr().out
    assert "https://github.com/github/internal-statuspage/pull/6040" in out



def test_open_unknown_id_returns_1(seeded_db: Path, capsys) -> None:
    assert cli.main(["open", "missing-session"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no session missing-session" in captured.err



def test_send_to_copilot_cli_invokes_copilot_with_resume_flag(
    seeded_conn,
    tmp_path: Path,
    monkeypatch,
) -> None:
    seeded_conn.execute(
        "UPDATE sessions SET workspace = ? WHERE id = ?",
        (str(tmp_path), "cli-rebase"),
    )
    seeded_conn.commit()

    run = RecordingRun()
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    monkeypatch.setattr(cli.subprocess, "run", run)

    assert cli.main(["send", "cli-rebase", "ping"]) == 0
    assert len(run.calls) == 1
    assert run.calls[0][0] == ["/bin/copilot", "-p", "ping", "--resume=cli-rebase"]
    assert run.calls[0][1]["cwd"] == str(tmp_path)
    assert run.calls[0][1]["check"] is False



def test_send_unsupported_source_returns_2(seeded_db: Path, capsys) -> None:
    assert cli.main(["send", "vsc-eslint", "hi"]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not yet supported" in captured.err



def test_send_print_mode_does_not_execute(seeded_conn, tmp_path: Path, capsys, monkeypatch) -> None:
    seeded_conn.execute(
        "UPDATE sessions SET workspace = ? WHERE id = ?",
        (str(tmp_path), "cli-rebase"),
    )
    seeded_conn.commit()

    run = RecordingRun()
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    monkeypatch.setattr(cli.subprocess, "run", run)

    assert cli.main(["send", "cli-rebase", "ping", "--print"]) == 0

    out = capsys.readouterr().out
    assert "$ /bin/copilot -p ping --resume=cli-rebase" in out
    assert run.calls == []



def test_send_with_allow_all_tools_flag_passes_through(
    seeded_conn,
    tmp_path: Path,
    monkeypatch,
) -> None:
    seeded_conn.execute(
        "UPDATE sessions SET workspace = ? WHERE id = ?",
        (str(tmp_path), "cli-rebase"),
    )
    seeded_conn.commit()

    run = RecordingRun()
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/copilot" if name == "copilot" else None)
    monkeypatch.setattr(cli.subprocess, "run", run)

    assert cli.main(["send", "cli-rebase", "ping", "--allow-all-tools"]) == 0
    assert run.calls[0][0] == [
        "/bin/copilot",
        "-p",
        "ping",
        "--resume=cli-rebase",
        "--allow-all-tools",
    ]



def test_sources_rollup(seeded_db: Path, capsys) -> None:
    assert cli.main(["sources"]) == 0

    out = capsys.readouterr().out
    assert re.search(r"^copilot_cli\s+3\b", out, re.MULTILINE)
    assert re.search(r"^vscode_chat\s+2\b", out, re.MULTILINE)
    assert re.search(r"^gh_agent\s+1\b", out, re.MULTILINE)
