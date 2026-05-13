# copilot-session-manager

A unified inbox for the AI coding sessions running on your machine: VS Code
Copilot Chat sessions, Copilot CLI sessions, and (later) GitHub Copilot
coding-agent sessions in the cloud.

This first cut is a **read-only watcher + SQLite inbox**. It polls known
on-disk locations, parses session state, and upserts into a local DB so you
can list/search across all of them from one place.

## Sources

| Source        | Where it reads                                                                 |
|---------------|--------------------------------------------------------------------------------|
| `vscode_chat` | `~/Library/Application Support/Code/User/workspaceStorage/*/chatSessions/*.json` (macOS; equivalent paths on Linux/Windows) |
| `copilot_cli` | `~/.copilot/session-state/*.jsonl`                                             |
| `gh_agent`    | `gh agent-task list` — Copilot coding-agent (cloud) sessions, requires `gh` auth |

More sources (`gh_agent`, JetBrains, Cursor, …) plug in by subclassing
`csm.sources.base.Source`.

## Install (editable)

```bash
pip install -e .
```

For running the test suite, install the optional `test` extra:

```bash
pip install -e ".[test]"
```

## Tests

The suite is split into unit tests (under `tests/`) and integration tests
(under `tests/integration/`, which exercise full CLI flows against a
pre-seeded inbox and drive the TUI through a fake curses screen).

```bash
pytest -q                          # full suite (~150 tests, ~2s)
pytest tests -q --ignore=tests/integration   # unit tests only
pytest tests/integration -v        # integration tests only
pytest -k search                   # filter by keyword
pytest -k md                       # markdown renderer tests
```

Integration tests stub all subprocess calls and use temp SQLite DBs, so
they never touch your real `~/Library/Application Support/csm/` inbox or
launch any external tools.

## Usage

```bash
csm scan                  # one-shot scan
csm watch --interval 5    # poll every 5s (no UI)
csm tui                   # interactive TUI: top 10, auto-rescan every 5s
                          # keys: enter open · s show · f search · m send · N new · / filter · q quit
csm sources               # per-source rollup
csm list                  # most-recent sessions across all sources (hides empty)
csm list -a               # include empty placeholder sessions
csm list --source vscode_chat --workspace my-repo
csm show <session-id>     # full transcript
csm search "<query>"      # FTS5 full-text search across all transcripts
csm search "rate limit" --source copilot_cli --limit 10
csm open <session-id>     # jump back to origin (Copilot CLI resume, VS Code window, or PR page)
csm open <id> --print     # show the resolved command, don't execute
csm open <id> --new-window
csm open <id> --browser   # force browser fallback (e.g. PR page for cloud agent)
csm send <id> "fix the failing test" --allow-all-tools
csm new                   # start a fresh Copilot CLI session in $PWD
csm new ~/code/myrepo     # ...or in a specific directory
csm new --print           # show the resolved command, don't execute
```

Example: `csm send abc123 "continue from the last patch" --print`

`csm open` is source-aware:
- `copilot_cli` → spawns a new terminal running `copilot --resume=<id>` in the original cwd. On macOS we detect your preferred terminal app by reading the LaunchServices handler for `public.unix-executable` (what most terminal apps register on install), with `$TERM_PROGRAM` as a secondary signal. Override either with `CSM_TERMINAL_APP="Ghostty"` (app name) or `CSM_TERMINAL_APP="com.mitchellh.ghostty"` (bundle id).
- `vscode_chat` → opens the workspace folder (or `vscode-remote://` URI) in VS Code
- `gh_agent`    → opens the PR (or the agent-task page) in your browser

The DB lives at `~/.local/share/csm/inbox.db` (override with `CSM_DB`).

## TUI transcript rendering

The transcript pane (press `s` on any session in the TUI) renders the
message text as markdown using a tiny stdlib-only renderer
(`csm/_md.py`). No new dependencies — just curses attributes and color
pairs.

Supported markdown:

- Fenced code blocks (` ``` `) — rendered with a `── lang ──` rule, code
  styled in yellow/dim, hard-wrapped so indentation survives.
- ATX headers `# … ######` — H1/H2 uppercased and styled bold + cyan.
- Inline code `` `x` `` — green + reverse video.
- Bold `**x**` and `__x__`.
- Unordered lists (`-`, `*`, `+`) → `•`; ordered lists keep their numbers.
- Blockquotes (`>`) → `│ ` prefix in magenta dim.
- Horizontal rules (`---`, `***`, `___`).
- Links `[txt](url)` → underlined text + visible URL.
- Italic, nested emphasis, tables, and syntax highlighting inside code
  blocks are intentionally not handled (curses has no real italic).

The renderer scrubs `\x00`–`\x1F` and other control bytes from every
emitted segment, so transcripts containing junk bytes can't crash
`curses.addnstr` with `ValueError: embedded null character`.

## Architecture

```
sources/*  --discover-->  DiscoveredSession  --upsert-->  SQLite (sessions, messages)
                                ^                              |
                                |                              v
                            watcher.py                       cli.py
```

Each source is responsible for enumerating sessions and producing
`DiscoveredSession` records. The watcher tracks the source-file `mtime` and
only re-parses files that changed — so polling is cheap.

## Known limitations

- **`gh_agent` only sees sessions you created via the CLI / IDE path.** Coding-agent
  tasks initiated from the github.com web UI (or by Copilot in response to a PR
  comment) are filtered out by the `api.enterprise.githubcopilot.com/agents/sessions`
  endpoint that `gh agent-task` uses, even when you have admin on the repo.
  No public REST endpoint currently exposes the full per-repo list. Re-check
  occasionally; if/when GitHub ships one, add it as a second `gh_agent` mode.
- **Codespaces VS Code chats are remote-only.** The local `chatSessions/*.jsonl`
  is just a placeholder; transcripts live on the codespace container. A future
  `vscode_codespace` source could shell out via `gh codespace ssh` to fetch them.

## Roadmap

- Lazy-fetch full transcripts for `gh_agent` via `gh agent-task view`
- Optional `watchdog`-based file watcher (sub-second updates)
- VS Code companion extension for write actions (send follow-up to a chat,
  focus the originating window)
- TUI (`textual`) and/or web dashboard over the same SQLite
- Tagging / archive / triage
