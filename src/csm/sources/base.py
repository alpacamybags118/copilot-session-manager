from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional


@dataclass
class DiscoveredSession:
    source: str
    native_id: str
    source_path: Path
    source_mtime: int
    workspace: Optional[str] = None
    title: Optional[str] = None
    status: Optional[str] = "unknown"
    created_at: Optional[int] = None
    last_activity: Optional[int] = None
    message_count: int = 0
    messages: list[dict] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"{self.source}:{self.native_id}"


class Source:
    """A Source enumerates sessions from one provider on the local machine."""

    name: str = "base"

    def discover(self) -> Iterable[DiscoveredSession]:  # pragma: no cover
        raise NotImplementedError

    def is_available(self) -> bool:
        return True
