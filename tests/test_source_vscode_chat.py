from __future__ import annotations

import json
import os
from pathlib import Path

from csm.sources.vscode_chat import VSCodeChatSource


def _workspace_dirs(tmp_path: Path, ws_id: str = "ws-1") -> tuple[Path, Path, Path, Path]:
    user_dir = tmp_path / "User"
    ws_dir = user_dir / "workspaceStorage" / ws_id
    chat_dir = ws_dir / "chatSessions"
    transcripts_dir = ws_dir / "GitHub.copilot-chat" / "transcripts"
    chat_dir.mkdir(parents=True)
    transcripts_dir.mkdir(parents=True)
    return user_dir, ws_dir, chat_dir, transcripts_dir


def test_is_available_false_with_no_storage_root(tmp_path: Path) -> None:
    source = VSCodeChatSource(user_dir=tmp_path / "User")

    assert source.is_available() is False


def test_discover_basic_chat_file(tmp_path: Path) -> None:
    user_dir, ws_dir, chat_dir, _ = _workspace_dirs(tmp_path)
    (ws_dir / "workspace.json").write_text(json.dumps({"folder": "/repo/workspace"}), encoding="utf-8")
    (chat_dir / "chat-1.json").write_text(
        json.dumps(
            {
                "sessionId": "chat-1",
                "customTitle": "Chosen title",
                "creationDate": 1_700_000_000_000,
                "lastMessageDate": 1_700_000_005_000,
                "initialLocation": "panel",
                "requests": [
                    {
                        "timestamp": 1_700_000_001_000,
                        "message": "Hello from user",
                        "response": {"text": "Hello from assistant"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    sessions = list(VSCodeChatSource(user_dir=user_dir).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.native_id == "chat-1"
    assert session.workspace == "/repo/workspace"
    assert session.title == "Chosen title"
    assert session.created_at == 1_700_000_000
    assert session.last_activity == 1_700_000_005
    assert session.message_count == 1
    assert session.messages == [
        {"role": "user", "text": "Hello from user", "timestamp": 1_700_000_001},
        {"role": "assistant", "text": "Hello from assistant", "timestamp": 1_700_000_001},
    ]
    assert session.extra == {"location": "panel", "format": "json"}


def test_discover_handles_invalid_json_gracefully(tmp_path: Path) -> None:
    user_dir, _, chat_dir, _ = _workspace_dirs(tmp_path)
    (chat_dir / "broken.json").write_text("{not valid json", encoding="utf-8")

    sessions = list(VSCodeChatSource(user_dir=user_dir).discover())

    assert sessions == []


def test_discover_handles_empty_messages(tmp_path: Path) -> None:
    user_dir, _, chat_dir, _ = _workspace_dirs(tmp_path)
    (chat_dir / "empty.json").write_text(
        json.dumps({"sessionId": "empty", "creationDate": 1_700_000_000_000, "requests": []}),
        encoding="utf-8",
    )

    sessions = list(VSCodeChatSource(user_dir=user_dir).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.native_id == "empty"
    assert session.message_count == 0
    assert session.messages == []
    assert session.status == "empty"


def test_discover_skips_unparseable_files_but_continues(tmp_path: Path) -> None:
    user_dir, _, chat_dir, _ = _workspace_dirs(tmp_path)
    (chat_dir / "broken.json").write_text("{bad", encoding="utf-8")
    (chat_dir / "good.json").write_text(
        json.dumps({"sessionId": "good", "requests": [{"message": "hi"}]}),
        encoding="utf-8",
    )

    sessions = list(VSCodeChatSource(user_dir=user_dir).discover())

    assert [session.native_id for session in sessions] == ["good"]


def test_discover_jsonl_replays_patches_and_uses_file_mtime(tmp_path: Path) -> None:
    user_dir, _, chat_dir, _ = _workspace_dirs(tmp_path)
    chat_file = chat_dir / "live.jsonl"
    chat_file.write_text(
        "\n".join(
            [
                json.dumps({"kind": 0, "v": {"sessionId": "live", "creationDate": 1_700_000_000_000, "requests": []}}),
                json.dumps(
                    {
                        "kind": 2,
                        "k": ["requests"],
                        "v": [
                            {
                                "timestamp": 1_700_000_002_000,
                                "message": {"parts": [{"text": "patched user"}]},
                                "response": [{"text": "patched assistant"}],
                            }
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(chat_file, (1_700_000_099, 1_700_000_099))

    sessions = list(VSCodeChatSource(user_dir=user_dir).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.native_id == "live"
    assert session.title == "patched user"
    assert session.last_activity == 1_700_000_099
    assert session.message_count == 1
    assert session.messages == [
        {"role": "user", "text": "patched user", "timestamp": 1_700_000_002},
        {"role": "assistant", "text": "patched assistant", "timestamp": 1_700_000_002},
    ]


def test_discover_jsonl_falls_back_to_transcript_when_requests_missing(tmp_path: Path) -> None:
    user_dir, _, chat_dir, transcripts_dir = _workspace_dirs(tmp_path)
    (chat_dir / "transcript-backed.jsonl").write_text(
        json.dumps({"kind": 0, "v": {"sessionId": "transcript-backed", "creationDate": 1_700_000_000_000}})
        + "\n",
        encoding="utf-8",
    )
    (transcripts_dir / "transcript-backed.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user.message",
                        "timestamp": "2024-01-01T00:00:10Z",
                        "data": {"content": "Transcript user"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant.message",
                        "timestamp": "2024-01-01T00:00:11Z",
                        "data": {"content": "Transcript assistant"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    sessions = list(VSCodeChatSource(user_dir=user_dir).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.native_id == "transcript-backed"
    assert session.message_count == 1
    assert session.title == "Transcript user"
    assert session.last_activity == 1_704_067_211
    assert session.messages == [
        {"role": "user", "text": "Transcript user", "timestamp": 1_704_067_210},
        {"role": "assistant", "text": "Transcript assistant", "timestamp": 1_704_067_211},
    ]


def test_discover_title_falls_back_to_first_user_message(tmp_path: Path) -> None:
    user_dir, _, chat_dir, _ = _workspace_dirs(tmp_path)
    (chat_dir / "fallback.json").write_text(
        json.dumps(
            {
                "sessionId": "fallback",
                "requests": [
                    {
                        "timestamp": 1_700_000_001_000,
                        "message": {"parts": [{"text": "First line\nSecond line"}]},
                        "response": {"value": "done"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    sessions = list(VSCodeChatSource(user_dir=user_dir).discover())

    assert len(sessions) == 1
    session = sessions[0]
    assert session.title == "First line"
    assert session.messages == [
        {"role": "user", "text": "First line\nSecond line", "timestamp": 1_700_000_001},
        {"role": "assistant", "text": "done", "timestamp": 1_700_000_001},
    ]
