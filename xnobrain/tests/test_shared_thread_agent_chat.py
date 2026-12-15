import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from xnobrain.integrations.conversation_runner import (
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


if __name__ == "__main__":
    unittest.main()
