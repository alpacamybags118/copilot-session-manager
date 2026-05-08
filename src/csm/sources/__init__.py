from .base import Source, DiscoveredSession
from .vscode_chat import VSCodeChatSource
from .copilot_cli import CopilotCliSource
from .gh_agent import GhAgentSource

ALL_SOURCES: list[type[Source]] = [VSCodeChatSource, CopilotCliSource, GhAgentSource]

__all__ = [
    "Source", "DiscoveredSession",
    "VSCodeChatSource", "CopilotCliSource", "GhAgentSource",
    "ALL_SOURCES",
]
