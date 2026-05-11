"""Resolve and execute "open this session in its origin" actions.

Each source produces a different kind of pointer:
- vscode_chat: a local folder path or a `vscode-remote://` URI -> open in VS Code
- copilot_cli: a local cwd -> open the folder in VS Code
- gh_agent:    a PR URL (or none) -> open in the browser

This module returns a structured `OpenAction` so the CLI can either execute it
or just print it (`--print` for scripting).
"""
from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from typing import Optional


# Common install locations for the VS Code CLI on macOS, in case it's not on PATH.
_MAC_VSCODE_CANDIDATES = (
    "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
    "/Applications/Visual Studio Code - Insiders.app/Contents/Resources/app/bin/code",
)


def find_vscode_cli() -> Optional[str]:
    cli = shutil.which("code")
    if cli:
        return cli
    if platform.system() == "Darwin":
        for path in _MAC_VSCODE_CANDIDATES:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None


def _platform_url_opener() -> Optional[list[str]]:
    sysname = platform.system()
    if sysname == "Darwin":
        return ["open"]
    if sysname == "Windows":
        return ["cmd", "/c", "start", ""]
    if shutil.which("xdg-open"):
        return ["xdg-open"]
    return None


@dataclass
class OpenAction:
    kind: str           # "vscode_folder" | "vscode_remote_uri" | "browser" | "noop"
    target: str         # path or URL
    cmd: list[str]      # exact command we'd execute; empty if noop
    note: str = ""      # human-readable explanation

    def execute(self) -> int:
        if not self.cmd:
            return 1
        # We deliberately use Popen + detach so VS Code/browser launches don't
        # tie up the CLI. stdout/stderr go to /dev/null to avoid clobbering.
        with open(os.devnull, "wb") as devnull:
            subprocess.Popen(
                self.cmd,
                stdout=devnull, stderr=devnull, stdin=devnull,
                start_new_session=True,
            )
        return 0


def _open_vscode_folder(path: str, reuse: bool) -> OpenAction:
    cli = find_vscode_cli()
    if not cli:
        return OpenAction(
            kind="noop", target=path, cmd=[],
            note="VS Code CLI (`code`) not found on PATH or in /Applications.",
        )
    flag = "-r" if reuse else "-n"
    return OpenAction(
        kind="vscode_folder", target=path, cmd=[cli, flag, path],
        note=f"Open folder in VS Code ({'reuse' if reuse else 'new'} window).",
    )


def _open_remote_uri(uri: str) -> OpenAction:
    """Codespaces / vscode-remote workspaces. The `code` CLI in this version
    has no --folder-uri flag, so fall back to the vscode:// URL scheme handler
    which works on macOS/Windows and most Linux desktops."""
    opener = _platform_url_opener()
    # Convert `vscode-remote://...` into the `vscode://vscode-remote/...` URL
    # form that the OS protocol handler understands.
    if uri.startswith("vscode-remote://"):
        url = "vscode://vscode-remote/" + uri[len("vscode-remote://"):]
    else:
        url = uri
    if not opener:
        return OpenAction(
            kind="noop", target=url, cmd=[],
            note="No URL opener available on this platform.",
        )
    return OpenAction(
        kind="vscode_remote_uri", target=url, cmd=opener + [url],
        note="Open remote workspace via vscode:// protocol handler.",
    )


_TERM_PROGRAM_BUNDLES = {
    # Maps $TERM_PROGRAM values to known macOS bundle ids.
    "ghostty": "com.mitchellh.ghostty",
    "iterm.app": "com.googlecode.iterm2",
    "alacritty": "org.alacritty",
    "wezterm": "com.github.wez.wezterm",
    "kitty": "net.kovidgoyal.kitty",
    "warp": "dev.warp.Warp-Stable",
    "tabby": "org.tabby",
    "hyper": "co.zeit.hyper",
    # Apple Terminal already handles .command natively; we don't need to dispatch.
}


def _macos_default_terminal_bundle() -> Optional[str]:
    """Best-effort: find the bundle id the user wants for terminal work.

    Order of precedence:
    1. ``CSM_TERMINAL_APP`` env var (app name OR bundle id).
    2. LaunchServices handler for ``public.unix-executable`` (what most
       terminal apps register as during install / "Set as default").
    3. ``$TERM_PROGRAM`` of the current shell, mapped through a small
       known-app table.

    Returns ``None`` if we should let ``open`` use its built-in default
    (which for ``.command`` files is Terminal.app).
    """
    forced = os.environ.get("CSM_TERMINAL_APP", "").strip()
    if forced:
        return forced  # Used with `open -a` which accepts either name or bundle id.

    # LaunchServices handler for public.unix-executable.
    try:
        import plistlib
        plist_path = os.path.expanduser(
            "~/Library/Preferences/com.apple.LaunchServices/"
            "com.apple.launchservices.secure.plist"
        )
        if os.path.exists(plist_path):
            with open(plist_path, "rb") as f:
                data = plistlib.load(f)
            for entry in data.get("LSHandlers", []):
                if entry.get("LSHandlerContentType") == "public.unix-executable":
                    bundle = entry.get("LSHandlerRoleShell") or entry.get("LSHandlerRoleAll")
                    if bundle and bundle != "com.apple.terminal":
                        return bundle
    except Exception:
        # Plist read can fail for any number of reasons; fall through.
        pass

    term_program = (os.environ.get("TERM_PROGRAM") or "").lower()
    if term_program in _TERM_PROGRAM_BUNDLES:
        return _TERM_PROGRAM_BUNDLES[term_program]

    return None


def _macos_copilot_cli_action(sid: str, inner: str, expanded_cwd: Optional[str]) -> "OpenAction":
    """Build an OpenAction that resumes a Copilot CLI session in the user's
    preferred macOS terminal app.

    macOS is annoying here: ``.command`` files have UTI
    ``com.apple.terminal.shell-script``, and that UTI only re-routes when
    the user explicitly does "Open With → Change All…" on a .command
    file. Setting "default terminal" in (say) Ghostty's preferences only
    rebinds ``public.unix-executable``, which ``open <foo>.command``
    ignores. So we look up the actual handler ourselves and dispatch
    via ``open -b <bundle-id>``.
    """
    import tempfile

    fd, script_path = tempfile.mkstemp(prefix="csm-resume-", suffix=".command")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("#!/bin/bash\n")
            f.write("set -e\n")
            # Self-delete the script after the shell reads it so /tmp doesn't accumulate.
            f.write(f"trap 'rm -f {shlex.quote(script_path)}' EXIT\n")
            f.write(inner + "\n")
        os.chmod(script_path, 0o755)
    except OSError:
        if fd >= 0:
            os.close(fd)
        # Fall back to AppleScript+Terminal if we can't write to TMPDIR.
        as_str = inner.replace("\\", "\\\\").replace('"', '\\"')
        script = (
            'tell application "Terminal"\n'
            "  activate\n"
            f'  do script "{as_str}"\n'
            "end tell"
        )
        return OpenAction(
            kind="copilot_cli_resume",
            target=sid,
            cmd=["osascript", "-e", script],
            note=f"Resume Copilot CLI session in a new Terminal window (cwd={expanded_cwd or '~'}).",
        )

    target = _macos_default_terminal_bundle()
    if target and "." in target:
        # Looks like a bundle id (com.foo.bar) — use `open -b`.
        cmd = ["open", "-b", target, script_path]
        note = (
            f"Resume Copilot CLI session via bundle {target} "
            f"(cwd={expanded_cwd or '~'}). Override with CSM_TERMINAL_APP."
        )
    elif target:
        # App name from CSM_TERMINAL_APP env var.
        cmd = ["open", "-a", target, script_path]
        note = (
            f"Resume Copilot CLI session in {target} "
            f"(cwd={expanded_cwd or '~'}). Override with CSM_TERMINAL_APP."
        )
    else:
        cmd = ["open", script_path]
        note = (
            f"Resume Copilot CLI session in your default terminal app "
            f"(cwd={expanded_cwd or '~'}). Set CSM_TERMINAL_APP to override."
        )
    return OpenAction(
        kind="copilot_cli_resume",
        target=sid,
        cmd=cmd,
        note=note,
    )


def _open_copilot_cli_resume(sid: str, cwd: Optional[str]) -> OpenAction:
    """Resume a Copilot CLI session in a new terminal window.

    Uses `copilot --resume=<id>` which the CLI supports natively. Because that
    needs a real TTY, we have to spawn a terminal emulator rather than just
    Popen'ing the binary detached.
    """
    cli = shutil.which("copilot")
    if not cli:
        return OpenAction(
            kind="noop", target=sid, cmd=[],
            note="copilot CLI not found on PATH; install it or run `copilot --resume=" + sid + "` manually.",
        )

    expanded_cwd = os.path.expanduser(cwd) if cwd else None
    parts: list[str] = []
    if expanded_cwd:
        parts.append(f"cd {shlex.quote(expanded_cwd)}")
    parts.append(f"{shlex.quote(cli)} --resume={shlex.quote(sid)}")
    inner = " && ".join(parts)

    sysname = platform.system()
    if sysname == "Darwin":
        return _macos_copilot_cli_action(sid, inner, expanded_cwd)

    if sysname == "Linux":
        wrapped = f"{inner}; exec ${{SHELL:-bash}}"
        for term in ("x-terminal-emulator", "gnome-terminal", "konsole", "xterm"):
            if not shutil.which(term):
                continue
            if term == "gnome-terminal":
                cmd = [term, "--", "bash", "-lc", wrapped]
            elif term == "konsole":
                cmd = [term, "-e", "bash", "-lc", wrapped]
            else:
                cmd = [term, "-e", f"bash -lc {shlex.quote(wrapped)}"]
            return OpenAction(
                kind="copilot_cli_resume", target=sid, cmd=cmd,
                note=f"Resume Copilot CLI session in a new {term} window.",
            )
        return OpenAction(
            kind="noop", target=sid, cmd=[],
            note=f"No terminal emulator found. Run manually: copilot --resume={sid}",
        )

    if sysname == "Windows":
        return OpenAction(
            kind="copilot_cli_resume", target=sid,
            cmd=["cmd", "/c", "start", "", "cmd", "/k", inner],
            note="Resume Copilot CLI session in a new cmd window.",
        )

    return OpenAction(
        kind="noop", target=sid, cmd=[],
        note=f"Unsupported platform {sysname}; run manually: copilot --resume={sid}",
    )


def _open_browser(url: str) -> OpenAction:
    opener = _platform_url_opener()
    if not opener:
        return OpenAction(
            kind="noop", target=url, cmd=[],
            note="No URL opener available; copy this URL manually.",
        )
    return OpenAction(
        kind="browser", target=url, cmd=opener + [url],
        note="Open URL in the default browser.",
    )


def resolve(session_row, *, reuse: bool = True, browser_only: bool = False) -> OpenAction:
    """Build an OpenAction for a sqlite3.Row from the sessions table."""
    source = session_row["source"]
    workspace = session_row["workspace"]
    extra = {}
    if session_row["extra_json"]:
        try:
            extra = json.loads(session_row["extra_json"])
        except json.JSONDecodeError:
            extra = {}

    if source == "gh_agent":
        url = extra.get("pull_request_url")
        if url:
            return _open_browser(url)
        if session_row["native_id"]:
            return OpenAction(
                kind="browser", target=session_row["native_id"],
                cmd=["gh", "agent-task", "view", "--web", session_row["native_id"]],
                note="Open the agent-task session page in the browser.",
            )
        return OpenAction(
            kind="noop", target="", cmd=[],
            note="No PR URL or task id available to open.",
        )

    if browser_only:
        url = extra.get("pull_request_url") or extra.get("url")
        if url:
            return _open_browser(url)
        return OpenAction(
            kind="noop", target="", cmd=[],
            note=f"--browser requested but no URL recorded for source {source}.",
        )

    if source == "copilot_cli":
        return _open_copilot_cli_resume(session_row["native_id"], workspace)

    if not workspace:
        return OpenAction(
            kind="noop", target="", cmd=[],
            note=f"Session {session_row['id']} has no workspace recorded.",
        )

    if workspace.startswith("vscode-remote://") or workspace.startswith("vscode://"):
        return _open_remote_uri(workspace)

    if workspace.startswith(("file://", "/", "~")):
        path = os.path.expanduser(workspace[len("file://"):] if workspace.startswith("file://") else workspace)
        return _open_vscode_folder(path, reuse=reuse)

    # Otherwise treat it as some other URI we don't know how to launch.
    return OpenAction(
        kind="noop", target=workspace, cmd=[],
        note=f"Don't know how to open workspace: {workspace}",
    )
