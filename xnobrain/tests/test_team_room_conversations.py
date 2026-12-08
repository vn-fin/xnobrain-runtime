"""Focused tests for Team Room conversations, attachments, final-only output, and session isolation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from xnobrain.integrations.team_room_isolation import (
    TEAM_EXEC_SESSION_PREFIX,
    constrain_tools,
    is_isolated_session,
)
from xnobrain.repositories.team_rooms import LEGACY_CONVERSATION_ID, normalize_room_state
from xnobrain.services.team_room_context import room_prompt


class TestTeamRoomConversationPrimitives(unittest.TestCase):
    """Stdlib-only unit checks for room normalization, isolation, and prompt context."""

    def test_normalize_legacy_room_state_is_idempotent(self):
        raw = {
            "revision": 3,
            "messages": [
                {
                    "id": "rm_1",
                    "role": "user",
                    "text": "Analyze quarterly retention numbers",
                    "created_at": "2026-04-01T10:00:00Z",
                },
                {
                    "id": "rm_2",
                    "role": "agent",
                    "agent_id": "analyst",
                    "text": "Retention grew 4% QoQ.",
                    "created_at": "2026-04-01T10:01:00Z",
                },
            ],
            "turns": {
                "rt_1": {
                    "id": "rt_1",
                    "message_id": "rm_1",
                    "status": "completed",
                    "created_at": "2026-04-01T10:00:00Z",
                }
            },
            "pinned_message_ids": ["rm_2"],
        }
        normalized = normalize_room_state(raw)
        self.assertIn(LEGACY_CONVERSATION_ID, normalized["conversations"])
        self.assertEqual(len(normalized["conversations"]), 1)
        conv = normalized["conversations"][LEGACY_CONVERSATION_ID]
        self.assertTrue(conv["is_legacy"])
        self.assertEqual(conv["title"], "Analyze quarterly retention numbers")
        self.assertEqual(len(conv["messages"]), 2)
        self.assertEqual(conv["pinned_message_ids"], ["rm_2"])
        self.assertEqual(conv["last_activity_at"], "2026-04-01T10:01:00Z")

        # Re-normalizing must never duplicate the legacy conversation.
        again = normalize_room_state(normalized)
        self.assertEqual(list(again["conversations"].keys()), [LEGACY_CONVERSATION_ID])
        self.assertEqual(len(again["conversations"][LEGACY_CONVERSATION_ID]["messages"]), 2)

    def test_isolated_session_prefixes_detected(self):
        self.assertTrue(is_isolated_session("room-session-abc123"))
        self.assertTrue(is_isolated_session(f"{TEAM_EXEC_SESSION_PREFIX}deadbeef"))
        self.assertFalse(is_isolated_session("sess_private_123"))
        self.assertFalse(is_isolated_session(""))

    def test_room_prompt_includes_conversation_attachments(self):
        prompt = room_prompt(
            "Review attached CSV",
            [
                {
                    "id": "rm_1",
                    "role": "user",
                    "text": "Review attached CSV",
                    "created_at": "2026-04-01T10:00:00Z",
                    "attachments": [
                        {
                            "id": "ratt_1",
                            "name": "metrics.csv",
                            "media_type": "text/csv",
                            "size_bytes": 128,
                        }
                    ],
                }
            ],
            attachments=[
                {
                    "id": "ratt_1",
                    "name": "metrics.csv",
                    "media_type": "text/csv",
                    "size_bytes": 128,
                }
            ],
        )
        self.assertIn("Conversation attachments (JSON):", prompt)
        self.assertIn("attachments/ratt_1/metrics.csv", prompt)
        self.assertIn('"name": "metrics.csv"', prompt)

    def test_constrain_tools_mounts_attachments_readonly_and_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attachments_rel = "team-room-attachments/team_1/conv_1"
            att_dir = root / attachments_rel / "ratt_1"
            att_dir.mkdir(parents=True)
            (att_dir / "brief.txt").write_text("confidential brief", encoding="utf-8")

            other_dir = root / "team-room-attachments" / "team_1" / "conv_other" / "ratt_2"
            other_dir.mkdir(parents=True)
            (other_dir / "leak.txt").write_text("other conversation secret", encoding="utf-8")

            agent_ws = root / "agent-workspace"
            agent_ws.mkdir()

            agent = SimpleNamespace(
                tools=[],
                valid_tool_names=set(),
                _invoke_tool=lambda *args, **kwargs: (_ for _ in ()).throw(
                    AssertionError("must not fall through for attachments")
                ),
            )
            dispatch = constrain_tools(
                agent,
                toolsets=[],
                workspace=str(agent_ws),
                relative_root=None,
                attachments_root=attachments_rel,
                attachments_workspace=str(root),
                allowed_attachment_paths={"ratt_1/brief.txt"},
            )

            self.assertEqual(agent.valid_tool_names, {"read_file", "list_files"})

            listed = json.loads(dispatch("list_files", {"path": "attachments"}, lambda: None))
            self.assertTrue(
                any(entry["path"] == "attachments/ratt_1/brief.txt" for entry in listed["entries"])
            )

            read_ok = json.loads(
                dispatch("read_file", {"path": "attachments/ratt_1/brief.txt"}, lambda: None)
            )
            self.assertIn("confidential brief", read_ok["content"])

            blocked_write = json.loads(
                dispatch(
                    "write_file",
                    {"path": "attachments/ratt_1/brief.txt", "content": "tamper"},
                    lambda: None,
                )
            )
            self.assertIn("error", blocked_write)

            blocked_escape = json.loads(
                dispatch(
                    "read_file",
                    {"path": "attachments/../conv_other/ratt_2/leak.txt"},
                    lambda: None,
                )
            )
            self.assertIn("error", blocked_escape)

            # Agent workspace remains completely untouched.
            self.assertEqual(list(agent_ws.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
