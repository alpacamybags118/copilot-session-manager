"""Discover GitHub Copilot coding-agent (cloud) sessions via `gh agent-task list`.

Requires the `gh` CLI to be installed and authenticated. The agent-task
command is currently in preview.

Note: `gh agent-task list` returns metadata only — no transcripts. We record
the task as a session with zero messages and lazy-fetch the full log on
demand via `fetch_transcript()` (called from `csm show`).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .base import DiscoveredSession, Source

JSON_FIELDS = (
    "id,name,state,createdAt,updatedAt,completedAt,"
    "repository,pullRequestNumber,pullRequestUrl,pullRequestTitle,"
    "pullRequestState,user"
)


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


def fetch_transcript(
    native_id: str, gh_bin: str = "gh", timeout: float = 30.0,
) -> Optional[str]:
    """Lazy-fetch the full text log for one cloud agent session.

    Returns None if the call fails (e.g. session not visible to this token —
    a known limitation when tasks were initiated from the github.com web UI).
    """
    if not shutil.which(gh_bin):
        return None
    try:
        r = subprocess.run(
            [gh_bin, "agent-task", "view", "--log", native_id],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    out = r.stdout.strip()
    return out or None


class GhAgentSource(Source):
    name = "gh_agent"

    def __init__(self, gh_bin: str = "gh", limit: int = 100, timeout: float = 15.0):
        self.gh_bin = gh_bin
        self.limit = limit
        self.timeout = timeout

    def is_available(self) -> bool:
        if not shutil.which(self.gh_bin):
            return False
        try:
            r = subprocess.run(
                [self.gh_bin, "agent-task", "--help"],
                capture_output=True, timeout=self.timeout,
            )
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def discover(self) -> Iterable[DiscoveredSession]:
        if not self.is_available():
            return
        try:
            r = subprocess.run(
                [self.gh_bin, "agent-task", "list",
                 "--limit", str(self.limit), "--json", JSON_FIELDS],
                capture_output=True, text=True, timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        if r.returncode != 0 or not r.stdout.strip():
            return
        try:
            tasks = json.loads(r.stdout)
        except json.JSONDecodeError:
            return
        for t in tasks:
            yield self._to_session(t)

    @staticmethod
    def _to_session(t: dict) -> DiscoveredSession:
        created = _parse_iso(t.get("createdAt"))
        updated = _parse_iso(t.get("updatedAt")) or created
        task_id = t["id"]
        source_path = Path(f"gh-agent://{task_id}")
        return DiscoveredSession(
            source="gh_agent",
            native_id=task_id,
            source_path=source_path,
            source_mtime=updated or 0,
            workspace=t.get("repository"),
            title=t.get("name"),
            status=t.get("state") or "unknown",
            created_at=created,
            last_activity=updated,
            message_count=0,
            messages=[],
            extra={
                "pull_request_number": t.get("pullRequestNumber"),
                "pull_request_url": t.get("pullRequestUrl"),
                "pull_request_title": t.get("pullRequestTitle"),
                "pull_request_state": t.get("pullRequestState"),
                "completed_at": t.get("completedAt"),
                "user": t.get("user"),
            },
        )
