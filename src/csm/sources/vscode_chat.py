"""Discover VS Code Copilot Chat sessions from on-disk workspaceStorage.

Two on-disk shapes have to be supported:

1. Older `chatSessions/<id>.json` — a single JSON object with a `requests`
   array. Parsed directly.
2. Newer `chatSessions/<id>.jsonl` — first line is a `{"kind":0,"v":{...}}`
   snapshot (typically empty `requests`), followed by `kind:1`/`kind:2`
   patches. Each patch is `{"k": <path>, "v": <value>}` where `k` is a list
   of dict keys / array indices and `v` replaces the value at that path.
   We replay all patches against the snapshot to reconstruct live state.
   File mtime is used as the authoritative `last_activity` because no
   per-message timestamps survive the patch stream reliably.
"""
from __future__ import annotations

import json
import os
import platform
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .base import DiscoveredSession, Source


def _default_vscode_user_dir() -> Path:
    home = Path.home()
    sysname = platform.system()
    if sysname == "Darwin":
        return home / "Library/Application Support/Code/User"
    if sysname == "Windows":
        return Path(os.environ.get("APPDATA", home)) / "Code/User"
    return home / ".config/Code/User"


def _parse_iso(ts: Optional[str]) -> Optional[int]:
    if not ts:
        return None
    s = ts.replace("Z", "+00:00")
    if "." in s:
        head, _, tail = s.partition(".")
        if "+" in tail or "-" in tail:
            sep = "+" if "+" in tail else "-"
            frac, _, tz = tail.partition(sep)
            s = f"{head}.{frac[:6]}{sep}{tz}"
        else:
            s = f"{head}.{tail[:6]}"
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return None


def _apply_patch(root: dict, path: list, value, extend: bool = False) -> None:
    """Apply a `kind:1`/`kind:2` patch to the snapshot.

    Each patch addresses a path (list of dict keys / array indices) into the
    snapshot. `kind:1` replaces the value at that path. `kind:2` extends the
    list at that path with `value`'s items (treating absent as empty list);
    if either side isn't a list it falls back to a plain replace.

    Missing intermediate containers are created on demand based on the type
    of the next path segment (int → list, str → dict). Out-of-range list
    assignments are padded with None so subsequent indices stay aligned.
    """
    if not path:
        return
    cur = root
    for i, seg in enumerate(path[:-1]):
        nxt = path[i + 1]
        want_list = isinstance(nxt, int)
        if isinstance(seg, int):
            if not isinstance(cur, list):
                return
            while len(cur) <= seg:
                cur.append(None)
            if cur[seg] is None or (want_list and not isinstance(cur[seg], list)) \
                    or (not want_list and not isinstance(cur[seg], dict)):
                cur[seg] = [] if want_list else {}
            cur = cur[seg]
        else:
            if not isinstance(cur, dict):
                return
            existing = cur.get(seg)
            if existing is None or (want_list and not isinstance(existing, list)) \
                    or (not want_list and not isinstance(existing, dict)):
                cur[seg] = [] if want_list else {}
            cur = cur[seg]

    leaf = path[-1]
    if isinstance(leaf, int):
        if not isinstance(cur, list):
            return
        while len(cur) <= leaf:
            cur.append(None)
        cur[leaf] = value
        return

    if not isinstance(cur, dict):
        return
    if extend and isinstance(value, list):
        existing = cur.get(leaf)
        if isinstance(existing, list):
            existing.extend(value)
            return
        # Existing is missing/non-list; treat as a fresh list of items.
        cur[leaf] = list(value)
        return
    cur[leaf] = value


class VSCodeChatSource(Source):
    name = "vscode_chat"

    def __init__(self, user_dir: Optional[Path] = None):
        self.user_dir = Path(user_dir) if user_dir else _default_vscode_user_dir()
        self.workspace_storage = self.user_dir / "workspaceStorage"

    def is_available(self) -> bool:
        return self.workspace_storage.is_dir()

    def discover(self) -> Iterable[DiscoveredSession]:
        if not self.is_available():
            return
        for ws_dir in self.workspace_storage.iterdir():
            if not ws_dir.is_dir():
                continue
            workspace = self._workspace_label(ws_dir)
            chat_dir = ws_dir / "chatSessions"
            if not chat_dir.is_dir():
                continue
            transcripts_dir = ws_dir / "GitHub.copilot-chat" / "transcripts"
            for chat_file in chat_dir.iterdir():
                if chat_file.suffix not in (".json", ".jsonl"):
                    continue
                try:
                    if chat_file.suffix == ".jsonl":
                        yield self._parse_jsonl(chat_file, workspace, transcripts_dir)
                    else:
                        yield self._parse_json(chat_file, workspace)
                except (OSError, json.JSONDecodeError):
                    continue

    @staticmethod
    def _workspace_label(ws_dir: Path) -> Optional[str]:
        ws_json = ws_dir / "workspace.json"
        if ws_json.is_file():
            try:
                data = json.loads(ws_json.read_text())
                return data.get("folder") or data.get("workspace")
            except (OSError, json.JSONDecodeError):
                pass
        return None

    @staticmethod
    def _extract_text(value) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            if isinstance(value.get("text"), str):
                return value["text"]
            if isinstance(value.get("value"), str):
                return value["value"]
            if isinstance(value.get("parts"), list):
                return "".join(
                    p.get("text", "") for p in value["parts"] if isinstance(p, dict)
                )
        if isinstance(value, list):
            parts = []
            for item in value:
                t = VSCodeChatSource._extract_text(item)
                if t:
                    parts.append(t)
            return "".join(parts) or None
        return None

    @classmethod
    def _from_snapshot(
        cls,
        data: dict,
        path: Path,
        workspace: Optional[str],
        message_override: Optional[list[dict]] = None,
        last_activity_override: Optional[int] = None,
    ) -> DiscoveredSession:
        stat = path.stat()
        requests = data.get("requests") or []
        messages: list[dict] = []
        for r in requests:
            if not isinstance(r, dict):
                # Patch padding leaves None entries when indices arrive out of order.
                continue
            ts_ms = r.get("timestamp")
            # VS Code stores per-request timestamps in milliseconds; normalize to seconds.
            ts = int(ts_ms / 1000) if isinstance(ts_ms, (int, float)) else None
            user_text = cls._extract_text(r.get("message"))
            if user_text:
                messages.append({"role": "user", "text": user_text, "timestamp": ts})
            resp_text = cls._extract_text(r.get("response"))
            if resp_text:
                messages.append({"role": "assistant", "text": resp_text, "timestamp": ts})

        if message_override is not None:
            messages = message_override

        title = data.get("customTitle")
        if not title:
            for m in messages:
                if m.get("role") == "user" and m.get("text"):
                    title = m["text"].strip().splitlines()[0][:120]
                    break

        creation = data.get("creationDate")
        last = data.get("lastMessageDate") or creation
        created_at = int(creation / 1000) if creation else None
        last_activity = int(last / 1000) if last else None
        if last_activity_override is not None:
            last_activity = last_activity_override

        message_count = len([m for m in messages if m.get("role") == "user"]) or len(requests)

        return DiscoveredSession(
            source="vscode_chat",
            native_id=data.get("sessionId") or path.stem,
            source_path=path,
            source_mtime=int(stat.st_mtime),
            workspace=workspace,
            title=title,
            status="idle" if message_count else "empty",
            created_at=created_at,
            last_activity=last_activity,
            message_count=message_count,
            messages=messages,
            extra={"location": data.get("initialLocation"), "format": path.suffix.lstrip(".")},
        )

    @classmethod
    def _parse_json(cls, path: Path, workspace: Optional[str]) -> DiscoveredSession:
        data = json.loads(path.read_text())
        return cls._from_snapshot(data, path, workspace)

    @classmethod
    def _parse_jsonl(
        cls, path: Path, workspace: Optional[str], transcripts_dir: Path,
    ) -> DiscoveredSession:
        snapshot: dict = {}
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = obj.get("kind")
                if kind == 0:
                    if isinstance(obj.get("v"), dict):
                        snapshot = obj["v"]
                elif kind in (1, 2):
                    k = obj.get("k")
                    if isinstance(k, list):
                        _apply_patch(snapshot, k, obj.get("v"), extend=(kind == 2))

        # If the live patch stream produced no requests (very new session, or
        # malformed file), fall back to the legacy companion transcript.
        messages_override = None
        last_activity_override = None
        if not snapshot.get("requests"):
            session_id = snapshot.get("sessionId") or path.stem
            transcript = transcripts_dir / f"{session_id}.jsonl"
            if transcript.is_file():
                msgs, t_last = cls._parse_transcript(transcript)
                if msgs:
                    messages_override = msgs
                    last_activity_override = t_last

        # File mtime is the most accurate "last activity" signal for live
        # jsonl sessions, since per-request timestamps inside the patch
        # stream may lag well behind the actual write.
        try:
            mtime = int(path.stat().st_mtime)
        except OSError:
            mtime = 0
        if last_activity_override is None:
            last_activity_override = mtime

        return cls._from_snapshot(
            snapshot, path, workspace,
            message_override=messages_override,
            last_activity_override=last_activity_override,
        )

    @staticmethod
    def _parse_transcript(path: Path) -> tuple[list[dict], Optional[int]]:
        messages: list[dict] = []
        last_ts: Optional[int] = None
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = _parse_iso(evt.get("timestamp"))
                if ts:
                    last_ts = ts
                etype = evt.get("type")
                data = evt.get("data") or {}
                if etype == "user.message":
                    text = data.get("content")
                    if text:
                        messages.append({"role": "user", "text": text, "timestamp": ts})
                elif etype in ("assistant.message", "model.response"):
                    text = data.get("content") or data.get("text")
                    if text:
                        messages.append({"role": "assistant", "text": text, "timestamp": ts})
        return messages, last_ts
