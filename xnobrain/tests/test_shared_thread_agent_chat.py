import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xnobrain.integrations.conversation_runner import (
    ConversationRunnerMixin,
    _annotate_shared_history,
    _latest_session_message_id,
    _stamp_turn_speaker_metadata,
)
from xnobrain.models.conversations import ChatRequest


def _create_messages_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            compacted INTEGER DEFAULT 0,
            display_metadata TEXT
        )
        """
    )
    return conn


class SharedThreadAgentChatTests(unittest.TestCase):
    def test_chat_request_accepts_target_agent_id(self) -> None:
        req = ChatRequest(input="lấy dữ liệu HPG", target_agent_id="agent-fb36fd6e0d30")
        self.assertEqual(req.target_agent_id, "agent-fb36fd6e0d30")

    def test_stamp_and_annotate_shared_history_preserves_db_and_isolates_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            conn = _create_messages_db(db_path)
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("c1", "user", "hi brain"),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("c1", "assistant", "Chào bạn"),
            )
            conn.commit()
            conn.close()

            before_id = _latest_session_message_id(db_path, "c1")
            self.assertEqual(before_id, 2)

            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("c1", "user", "lấy dữ liệu HPG"),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, display_metadata) VALUES (?, ?, ?, ?)",
                ("c1", "assistant", "Lỗi DNS Server Failure", json.dumps({"existing": True})),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("c1", "tool", '{"error":"dns"}'),
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("other", "assistant", "unrelated"),
            )
            conn.commit()
            conn.close()

            _stamp_turn_speaker_metadata(
                db_path,
                "c1",
                before_id,
                "agent-hpg-1",
                "HPG - Dữ liệu thị trường",
            )

            conn = sqlite3.connect(str(db_path))
            rows = conn.execute(
                "SELECT id, role, content, display_metadata FROM messages WHERE session_id = 'c1' ORDER BY id ASC"
            ).fetchall()
            other_meta = conn.execute(
                "SELECT display_metadata FROM messages WHERE session_id = 'other'"
            ).fetchone()[0]
            conn.close()

            self.assertIsNone(rows[1][3])  # earlier Brain answer stays unattributed
            self.assertIsNone(rows[2][3])  # user row not stamped
            stamped = json.loads(rows[3][3])
            self.assertEqual(stamped["agent_id"], "agent-hpg-1")
            self.assertEqual(stamped["agent_name"], "HPG - Dữ liệu thị trường")
            self.assertTrue(stamped["existing"])
            self.assertIsNone(rows[4][3])  # tool row not stamped
            self.assertIsNone(other_meta)  # other session not touched

            history = [
                {"role": "user", "content": "hi brain"},
                {"role": "assistant", "content": "Chào bạn"},
                {"role": "user", "content": "lấy dữ liệu HPG"},
                {"role": "assistant", "content": "Lỗi DNS Server Failure"},
            ]

            for_brain = _annotate_shared_history(db_path, "c1", history, "big-brother")
            self.assertEqual(for_brain[1]["content"], "Chào bạn")
            self.assertEqual(
                for_brain[3]["content"],
                '[Phản hồi từ agent "HPG - Dữ liệu thị trường" (agent-hpg-1)]\nLỗi DNS Server Failure',
            )
            # Original input list items & SQLite content were not mutated
            self.assertEqual(history[3]["content"], "Lỗi DNS Server Failure")

            for_same_agent = _annotate_shared_history(db_path, "c1", history, "agent-hpg-1")
            self.assertEqual(for_same_agent[1]["content"], "[Phản hồi từ Brain]\nChào bạn")
            self.assertEqual(for_same_agent[3]["content"], "Lỗi DNS Server Failure")

    def test_annotate_shared_history_prefixes_brain_and_other_agents_for_specialist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            conn = _create_messages_db(db_path)
            conn.executemany(
                "INSERT INTO messages (session_id, role, content, display_metadata) VALUES (?, ?, ?, ?)",
                [
                    ("c1", "user", "hi brain", None),
                    ("c1", "assistant", "Tôi là Brain.", None),
                    ("c1", "user", "giá HPG?", None),
                    (
                        "c1",
                        "assistant",
                        "HPG đang đi ngang.",
                        json.dumps({"agent_id": "agent-hpg-1", "agent_name": "HPG Analyst"}),
                    ),
                    ("c1", "user", "quán ngon Q2?", None),
                    (
                        "c1",
                        "assistant",
                        "Tôi là Thám tử ẩm thực.",
                        json.dumps(
                            {
                                "agent_id": "agent-30d73a6f58d4",
                                "agent_name": "Thám tử ẩm thực",
                            }
                        ),
                    ),
                ],
            )
            conn.commit()
            conn.close()

            history = [
                {"role": "user", "content": "hi brain"},
                {"role": "assistant", "content": "Tôi là Brain."},
                {"role": "user", "content": "giá HPG?"},
                {"role": "assistant", "content": "HPG đang đi ngang."},
                {"role": "user", "content": "quán ngon Q2?"},
                {"role": "assistant", "content": "Tôi là Thám tử ẩm thực."},
            ]

            for_food_detective = _annotate_shared_history(
                db_path, "c1", history, "agent-30d73a6f58d4"
            )
            self.assertEqual(for_food_detective[1]["content"], "[Phản hồi từ Brain]\nTôi là Brain.")
            self.assertEqual(
                for_food_detective[3]["content"],
                '[Phản hồi từ agent "HPG Analyst" (agent-hpg-1)]\nHPG đang đi ngang.',
            )
            self.assertEqual(for_food_detective[5]["content"], "Tôi là Thám tử ẩm thực.")

            for_brain = _annotate_shared_history(db_path, "c1", history, "big-brother")
            self.assertEqual(for_brain[1]["content"], "Tôi là Brain.")
            self.assertEqual(
                for_brain[3]["content"],
                '[Phản hồi từ agent "HPG Analyst" (agent-hpg-1)]\nHPG đang đi ngang.',
            )
            self.assertEqual(
                for_brain[5]["content"],
                '[Phản hồi từ agent "Thám tử ẩm thực" (agent-30d73a6f58d4)]\nTôi là Thám tử ẩm thực.',
            )

    def test_agent_own_thread_is_not_attributed_to_brain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            conn = _create_messages_db(db_path)
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("c1", "assistant", "Tôi là HPG Analyst."),
            )
            conn.commit()
            conn.close()
            history = [{"role": "assistant", "content": "Tôi là HPG Analyst."}]
            self.assertEqual(
                _annotate_shared_history(db_path, "c1", history, "agent-hpg-1", "agent-hpg-1"),
                history,
            )


    def test_prepare_chat_command_skips_override_stored_guidance_for_target_agent(self) -> None:
        class DummyManager(ConversationRunnerMixin):
            def __init__(self, root: Path) -> None:
                self.root = root
                self.root_profile = root / "big-brother"
                self.override_calls: list[tuple[Path, str, Path | None]] = []

            def _agent_name(self, raw_name):
                return str(raw_name)

            def _require_profile(self, name: str) -> Path:
                return self.root / name

            def _ensure_router_profile(self, profile_dir: Path, model=None) -> None:
                return None

            def _ensure_agent_workspace(self, name: str, profile_dir: Path) -> Path:
                ws = profile_dir / "workspace"
                ws.mkdir(parents=True, exist_ok=True)
                return ws

            def _workspace_dir(self, name: str) -> Path:
                return self.root / name / "workspace"

            def _text_value(self, value, *, field: str, max_chars: int) -> str:
                return str(value)

            def _session_id(self, value) -> str:
                return str(value)

            def _session(self, profile_dir: Path, session_id: str):
                return {"id": session_id, "model": "cc/claude-sonnet-5-5"}

            def _override_stored_runtime_help_guidance(self, profile_dir, session_id, workspace_dir=None):
                self.override_calls.append((profile_dir, session_id, workspace_dir))

            def _conversation_provider(self, profile_dir, body):
                return "custom:xnobrain"

            def _conversation_model(self, profile_dir, body):
                return "cc/claude-sonnet-5-5"

            def _read_config(self, profile_dir: Path) -> dict:
                return {"name": profile_dir.name}

            @staticmethod
            def _get_nested(mapping, path, default=None):
                return default

            def _hermes_binary(self) -> str:
                return "hermes"

            def _disabled_skills(self, config) -> set[str]:
                return set()

            def _normalize_skill_list(self, skills) -> list[str]:
                return list(skills or [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "big-brother").mkdir()
            (root / "agent-30d73a6f58d4").mkdir()
            mgr = DummyManager(root)
            with patch(
                "xnobrain.integrations.conversation_runner.brain_model",
                return_value="cc/claude-sonnet-5-5",
            ):
                prepared_target = mgr._prepare_chat_command(
                    "big-brother",
                    {
                        "conversation_id": "conv-1",
                        "message": "ê m tên gì",
                        "target_agent_id": "agent-30d73a6f58d4",
                        "target_agent_name": "Thám tử ẩm thực",
                    },
                    require_conversation=True,
                )
                self.assertEqual(prepared_target["target_agent_id"], "agent-30d73a6f58d4")
                self.assertEqual(mgr.override_calls, [])

                prepared_brain = mgr._prepare_chat_command(
                    "big-brother",
                    {
                        "conversation_id": "conv-1",
                        "message": "ê m tên gì",
                    },
                    require_conversation=True,
                )
                self.assertEqual(prepared_brain["target_agent_id"], "")
                self.assertEqual(len(mgr.override_calls), 1)
                self.assertEqual(mgr.override_calls[0][0], root / "big-brother")


if __name__ == "__main__":
    unittest.main()
