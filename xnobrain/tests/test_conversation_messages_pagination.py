"""Bounded cursor pagination tests for conversation message history."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.integrations.team_room_isolation import SESSION_PREFIX
from xnobrain.trusted_context import (
    TRUSTED_CONVERSATION_CONTEXT_HEADER,
    TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    conversation_context_signature,
    encode_conversation_context,
    principal_signature,
)


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}

    async def reasoning_for_model(self, _model: str):
        return {"reasoning": ["medium", "high"]}


class ConversationMessagesPaginationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        temporary = Path(self.temporary.name)
        self.root = temporary / "root"
        self.profiles = temporary / "profiles"
        self.root.mkdir()
        self.profiles.mkdir()
        (self.root / "config.yaml").write_text(
            yaml.safe_dump({"model": {"default": "auto"}}),
            encoding="utf-8",
        )
        self.token = "test-internal-token"
        self.environment = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": str(temporary / "data"),
                "RUNTIME_INCLUDE_PACKAGED_SKILLS": "false",
                "RUNTIME_INTERNAL_SERVICE_TOKEN": self.token,
            },
        )
        self.environment.start()
        app = FastAPI()
        self.agents = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=temporary / "legacy",
        )
        composition = XNOBrainApplication(
            self.agents,
            GlobalConfigManager(root_profile=self.root),
            _FakeRouter(),
        )
        composition.register(app)
        self.app = app
        self.service = composition.service

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def client(self) -> AsyncClient:
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    def trusted_headers(
        self,
        subject: str = "user-1",
        organization: str = "",
        context: dict | None = None,
    ) -> dict[str, str]:
        headers = {
            TRUSTED_SUBJECT_HEADER: subject,
            TRUSTED_SIGNATURE_HEADER: principal_signature(
                self.token,
                subject,
                organization_id=organization,
            ),
        }
        if organization:
            headers[TRUSTED_ORGANIZATION_HEADER] = organization
        if context is not None:
            encoded_context = encode_conversation_context(context)
            headers[TRUSTED_CONVERSATION_CONTEXT_HEADER] = encoded_context
            headers[TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER] = (
                conversation_context_signature(
                    self.token,
                    subject,
                    "",
                    organization,
                    encoded_context,
                )
            )
        return headers

    def _create_session(self, title: str = "Paged session") -> str:
        created = self.service.create_conversation("big-brother", {"title": title})
        return created["id"]

    def _insert_rows(self, session_id: str, rows: list[dict]) -> None:
        conn = sqlite3.connect(self.root / "state.db", timeout=1.0)
        try:
            self.agents._ensure_session_schema(conn)
            for row in rows:
                conn.execute(
                    """
                    INSERT INTO messages (
                        session_id, role, content, tool_call_id, tool_calls,
                        tool_name, timestamp, finish_reason, reasoning
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        row["role"],
                        row.get("content"),
                        row.get("tool_call_id"),
                        row.get("tool_calls"),
                        row.get("tool_name"),
                        row["timestamp"],
                        row.get("finish_reason"),
                        row.get("reasoning"),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _visible_rows(count: int, *, start_index: int = 1, base_ts: float = 1000.0) -> list[dict]:
        rows: list[dict] = []
        for offset in range(count):
            number = start_index + offset
            is_user = number % 2 == 1
            rows.append(
                {
                    "role": "user" if is_user else "assistant",
                    "content": f"Message {number}",
                    "timestamp": base_ts + number,
                    "finish_reason": None if is_user else "stop",
                }
            )
        return rows

    async def test_empty_exact_20_and_21_visible_messages(self) -> None:
        empty_id = self._create_session("Empty")
        exact_id = self._create_session("Exact 20")
        twenty_one_id = self._create_session("Twenty One")
        self._insert_rows(exact_id, self._visible_rows(20))
        self._insert_rows(twenty_one_id, self._visible_rows(21))

        async with self.client() as client:
            empty_res = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{empty_id}/messages?agent=big-brother&limit=20"
            )
            exact_res = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{exact_id}/messages?agent=big-brother&limit=20"
            )
            first_21 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{twenty_one_id}/messages"
                "?agent=big-brother&limit=20"
            )
            self.assertEqual(first_21.status_code, 200, first_21.text)
            cursor_21 = first_21.json()["data"]["next_cursor"]
            self.assertIsInstance(cursor_21, str)
            second_21 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{twenty_one_id}/messages"
                f"?agent=big-brother&limit=20&cursor={cursor_21}"
            )

        self.assertEqual(empty_res.status_code, 200)
        self.assertEqual(empty_res.json()["data"], {"messages": [], "next_cursor": None})

        self.assertEqual(exact_res.status_code, 200)
        exact_data = exact_res.json()["data"]
        self.assertEqual([m["content"] for m in exact_data["messages"]], [f"Message {i}" for i in range(1, 21)])
        self.assertIsNone(exact_data["next_cursor"])

        self.assertEqual(
            [m["content"] for m in first_21.json()["data"]["messages"]],
            [f"Message {i}" for i in range(2, 22)],
        )
        self.assertEqual(second_21.status_code, 200)
        self.assertEqual([m["content"] for m in second_21.json()["data"]["messages"]], ["Message 1"])
        self.assertIsNone(second_21.json()["data"]["next_cursor"])

    async def test_53_visible_messages_pages_34_to_53_then_14_to_33_then_1_to_13(self) -> None:
        session_id = self._create_session("Fifty Three")
        self._insert_rows(session_id, self._visible_rows(53))

        async with self.client() as client:
            p1 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother&limit=20"
            )
            self.assertEqual(p1.status_code, 200)
            d1 = p1.json()["data"]
            self.assertEqual(
                [m["content"] for m in d1["messages"]],
                [f"Message {i}" for i in range(34, 54)],
            )
            self.assertIsNotNone(d1["next_cursor"])

            p2 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages"
                f"?agent=big-brother&limit=20&cursor={d1['next_cursor']}"
            )
            self.assertEqual(p2.status_code, 200)
            d2 = p2.json()["data"]
            self.assertEqual(
                [m["content"] for m in d2["messages"]],
                [f"Message {i}" for i in range(14, 34)],
            )
            self.assertIsNotNone(d2["next_cursor"])

            p3 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages"
                f"?agent=big-brother&limit=20&cursor={d2['next_cursor']}"
            )
            self.assertEqual(p3.status_code, 200)
            d3 = p3.json()["data"]
            self.assertEqual(
                [m["content"] for m in d3["messages"]],
                [f"Message {i}" for i in range(1, 14)],
            )
            self.assertIsNone(d3["next_cursor"])

    async def test_tool_activity_stays_grouped_with_its_reply_across_boundaries(self) -> None:
        session_id = self._create_session("Tools at boundary")
        tool_call_1 = json.dumps(
            [{"id": "call_1", "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'}}]
        )
        tool_call_2 = json.dumps(
            [{"id": "call_2", "function": {"name": "terminal", "arguments": '{"command":"ls"}'}}]
        )
        tool_call_3 = json.dumps(
            [{"id": "call_3", "function": {"name": "search_files", "arguments": '{"query":"x"}'}}]
        )
        rows = [
            {"role": "system", "content": "System prompt", "timestamp": 99.0},
            {"role": "user", "content": "U1", "timestamp": 100.0},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": tool_call_1,
                "finish_reason": "tool_calls",
                "timestamp": 101.0,
            },
            {
                "role": "tool",
                "content": '{"ok":true}',
                "tool_call_id": "call_1",
                "tool_name": "read_file",
                "timestamp": 102.0,
            },
            {"role": "assistant", "content": "A1", "finish_reason": "stop", "timestamp": 103.0},
            {"role": "user", "content": "U2", "timestamp": 104.0},
            {
                "role": "assistant",
                "content": "Checking files",
                "tool_calls": tool_call_2,
                "finish_reason": "tool_calls",
                "timestamp": 105.0,
            },
            {
                "role": "tool",
                "content": '{"stdout":"ok"}',
                "tool_call_id": "call_2",
                "tool_name": "terminal",
                "timestamp": 106.0,
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": tool_call_3,
                "finish_reason": "tool_calls",
                "timestamp": 107.0,
            },
            {
                "role": "tool",
                "content": '{"matches":1}',
                "tool_call_id": "call_3",
                "tool_name": "search_files",
                "timestamp": 108.0,
            },
            {"role": "assistant", "content": "A2", "finish_reason": "stop", "timestamp": 109.0},
        ]
        self._insert_rows(session_id, rows)

        async with self.client() as client:
            # limit=1 places the boundary right on assistant reply A2: its tool activity must travel with it.
            p1 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother&limit=1"
            )
            d1 = p1.json()["data"]
            self.assertEqual(
                [(m["role"], m["content"]) for m in d1["messages"]],
                [
                    ("assistant", "Checking files"),
                    ("tool", '{"stdout":"ok"}'),
                    ("assistant", ""),
                    ("tool", '{"matches":1}'),
                    ("assistant", "A2"),
                ],
            )
            self.assertIsNotNone(d1["next_cursor"])

            p2 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages"
                f"?agent=big-brother&limit=2&cursor={d1['next_cursor']}"
            )
            d2 = p2.json()["data"]
            self.assertEqual(
                [(m["role"], m["content"]) for m in d2["messages"]],
                [
                    ("assistant", ""),
                    ("tool", '{"ok":true}'),
                    ("assistant", "A1"),
                    ("user", "U2"),
                ],
            )
            self.assertIsNotNone(d2["next_cursor"])

            # Only U1 remains (plus a preceding system row, which must NOT trigger another page).
            p3 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages"
                f"?agent=big-brother&limit=1&cursor={d2['next_cursor']}"
            )
            d3 = p3.json()["data"]
            self.assertEqual([(m["role"], m["content"]) for m in d3["messages"]], [("user", "U1")])
            self.assertIsNone(d3["next_cursor"])

    async def test_timestamp_ties_and_concurrent_appends_have_no_gaps_or_duplicates(self) -> None:
        session_id = self._create_session("Timestamp ties")
        tied = [
            {
                "role": "user" if i % 2 == 1 else "assistant",
                "content": f"Tied {i}",
                "timestamp": 2000.0,
                "finish_reason": None if i % 2 == 1 else "stop",
            }
            for i in range(1, 8)
        ]
        self._insert_rows(session_id, tied)

        async with self.client() as client:
            p1 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother&limit=3"
            )
            d1 = p1.json()["data"]
            self.assertEqual([m["content"] for m in d1["messages"]], ["Tied 5", "Tied 6", "Tied 7"])

            # Append new messages (including one at the exact same timestamp) between page requests.
            self._insert_rows(
                session_id,
                [
                    {
                        "role": "assistant",
                        "content": "Appended same ts",
                        "timestamp": 2000.0,
                        "finish_reason": "stop",
                    },
                    {"role": "user", "content": "Appended newer", "timestamp": 2001.0},
                ],
            )

            p2 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages"
                f"?agent=big-brother&limit=3&cursor={d1['next_cursor']}"
            )
            d2 = p2.json()["data"]
            self.assertEqual([m["content"] for m in d2["messages"]], ["Tied 2", "Tied 3", "Tied 4"])
            self.assertIsNotNone(d2["next_cursor"])

            p3 = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages"
                f"?agent=big-brother&limit=3&cursor={d2['next_cursor']}"
            )
            d3 = p3.json()["data"]
            self.assertEqual([m["content"] for m in d3["messages"]], ["Tied 1"])
            self.assertIsNone(d3["next_cursor"])

        combined_ids = [m["id"] for m in d3["messages"] + d2["messages"] + d1["messages"]]
        self.assertEqual(len(combined_ids), 7)
        self.assertEqual(len(set(combined_ids)), 7)

    async def test_legacy_table_without_id_column_uses_rowid_tie_breaker(self) -> None:
        session_id = "legacy_noid_session"
        conn = sqlite3.connect(self.root / "state.db", timeout=1.0)
        try:
            conn.execute(
                "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, title TEXT, started_at REAL)"
            )
            conn.execute(
                "INSERT INTO sessions (id, source, model, title, started_at) VALUES (?, 'api', 'auto', 'Legacy', 1.0)",
                (session_id,),
            )
            conn.execute(
                "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT, tool_calls TEXT, timestamp REAL)"
            )
            for idx in range(1, 6):
                conn.execute(
                    "INSERT INTO messages (session_id, role, content, tool_calls, timestamp) VALUES (?, ?, ?, NULL, ?)",
                    (session_id, "user" if idx % 2 else "assistant", f"Legacy {idx}", 500.0),
                )
            conn.commit()
        finally:
            conn.close()

        p1 = self.service.list_conversation_messages("big-brother", session_id, limit=2)
        self.assertEqual([m["content"] for m in p1["messages"]], ["Legacy 4", "Legacy 5"])
        self.assertNotIn("__xnobrain_rowid", p1["messages"][0])
        self.assertIsNotNone(p1["next_cursor"])

        p2 = self.service.list_conversation_messages(
            "big-brother", session_id, limit=2, cursor=p1["next_cursor"]
        )
        self.assertEqual([m["content"] for m in p2["messages"]], ["Legacy 2", "Legacy 3"])
        self.assertIsNotNone(p2["next_cursor"])

        p3 = self.service.list_conversation_messages(
            "big-brother", session_id, limit=2, cursor=p2["next_cursor"]
        )
        self.assertEqual([m["content"] for m in p3["messages"]], ["Legacy 1"])
        self.assertIsNone(p3["next_cursor"])

    async def test_invalid_cursor_cross_conversation_cursor_and_invalid_limit_rejected(self) -> None:
        first_id = self._create_session("First")
        second_id = self._create_session("Second")
        self._insert_rows(first_id, self._visible_rows(5))
        self._insert_rows(second_id, self._visible_rows(5))

        async with self.client() as client:
            first_page = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{first_id}/messages?agent=big-brother&limit=2"
            )
            first_cursor = first_page.json()["data"]["next_cursor"]

            cross_session = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{second_id}/messages"
                f"?agent=big-brother&limit=2&cursor={first_cursor}"
            )
            malformed = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{first_id}/messages"
                "?agent=big-brother&limit=2&cursor=not-valid-base64!!!"
            )
            wrong_json = base64.urlsafe_b64encode(b'{"v":99}').decode("ascii")
            bad_version = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{first_id}/messages"
                f"?agent=big-brother&limit=2&cursor={wrong_json}"
            )
            bad_limit_zero = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{first_id}/messages?agent=big-brother&limit=0"
            )
            bad_limit_over = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{first_id}/messages?agent=big-brother&limit=101"
            )
            bad_limit_str = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{first_id}/messages?agent=big-brother&limit=abc"
            )

        for response in (cross_session, malformed, bad_version):
            self.assertEqual(response.status_code, 422, response.text)
            payload = response.json()
            self.assertFalse(payload["success"])
            self.assertEqual(payload["error"]["code"], "invalid_messages_cursor")
            self.assertNotIn("Message", response.text)

        for response in (bad_limit_zero, bad_limit_over, bad_limit_str):
            self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual(response.json()["error"]["code"], "invalid_pagination_limit")

    async def test_access_checks_and_room_isolation_enforced_before_pagination(self) -> None:
        personal_context = self.service._personal_context()
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                json={"title": "Owned", "ownership_context": personal_context},
                headers=self.trusted_headers(subject="owner-1", context=personal_context),
            )
            self.assertEqual(created.status_code, 201, created.text)
            session_id = created.json()["data"]["id"]
            self._insert_rows(session_id, self._visible_rows(3))

            owner_res = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother&limit=2",
                headers=self.trusted_headers(subject="owner-1"),
            )
            self.assertEqual(owner_res.status_code, 200)
            cursor = owner_res.json()["data"]["next_cursor"]

            forbidden = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages"
                f"?agent=big-brother&limit=2&cursor={cursor}",
                headers=self.trusted_headers(subject="intruder-2"),
            )
            room_isolated = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{SESSION_PREFIX}secret/messages"
                "?agent=big-brother&limit=2",
                headers=self.trusted_headers(subject="owner-1"),
            )

        self.assertEqual(forbidden.status_code, 403)
        self.assertNotIn("Message", forbidden.text)
        self.assertEqual(room_isolated.status_code, 404)

    async def test_legacy_unpaged_call_and_detail_skip_messages_option(self) -> None:
        session_id = self._create_session("Legacy compat")
        self._insert_rows(session_id, self._visible_rows(25))

        async with self.client() as client:
            unpaged = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother"
            )
            legacy_alias = await client.get(
                f"/xnobrain/api/runtime/v1/conversations/{session_id}/messages"
                "?agent=big-brother&limit=5"
            )
            with patch.object(
                self.agents,
                "_messages",
                side_effect=AssertionError("detail(include_messages=false) must not read messages"),
            ):
                detail_no_messages = await client.get(
                    f"/xnobrain/api/runtime/v1/sessions/{session_id}/detail"
                    "?agent=big-brother&include_messages=false"
                )
                reasoning_res = await client.get(
                    f"/xnobrain/api/runtime/v1/sessions/{session_id}/reasoning?agent=big-brother"
                )
            detail_legacy = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/detail?agent=big-brother"
            )

        self.assertEqual(unpaged.status_code, 200)
        unpaged_data = unpaged.json()["data"]
        self.assertEqual(len(unpaged_data["messages"]), 25)
        self.assertNotIn("next_cursor", unpaged_data)

        self.assertEqual(legacy_alias.status_code, 200)
        self.assertEqual(len(legacy_alias.json()["data"]["messages"]), 5)
        self.assertIsNotNone(legacy_alias.json()["data"]["next_cursor"])

        self.assertEqual(detail_no_messages.status_code, 200)
        self.assertNotIn("messages", detail_no_messages.json()["data"])
        self.assertEqual(reasoning_res.status_code, 200)

        self.assertEqual(detail_legacy.status_code, 200)
        self.assertEqual(len(detail_legacy.json()["data"]["messages"]), 25)

    async def test_hides_inactive_compacted_duplicates_and_synthetic_compaction_rows(
        self,
    ) -> None:
        session_id = self._create_session("Compacted thread")
        db_path = self.root / "state.db"
        conn = sqlite3.connect(db_path)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "active" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
            if "compacted" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN compacted INTEGER NOT NULL DEFAULT 0")
            rows = [
                # Archived pre-compaction rows (active=0, compacted=1)
                (session_id, "user", "xong", None, None, None, 100.0, None, 0, 1),
                (
                    session_id,
                    "assistant",
                    "Đọc ghi chú xong",
                    None,
                    None,
                    None,
                    101.0,
                    "stop",
                    0,
                    1,
                ),
                # Active post-compaction synthetic handoff + live tail (active=1, compacted=0)
                (
                    session_id,
                    "user",
                    "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted.",
                    None,
                    None,
                    None,
                    102.0,
                    None,
                    1,
                    0,
                ),
                (
                    session_id,
                    "assistant",
                    "[PRIOR CONTEXT — for reference only; not a new message]\nsummary",
                    None,
                    None,
                    None,
                    102.5,
                    "stop",
                    1,
                    0,
                ),
                (session_id, "user", "xong", None, None, None, 103.0, None, 1, 0),
                (
                    session_id,
                    "assistant",
                    "Đọc ghi chú xong",
                    None,
                    None,
                    None,
                    104.0,
                    "stop",
                    1,
                    0,
                ),
                (session_id, "user", "cảm ơn", None, None, None, 105.0, None, 1, 0),
                (session_id, "assistant", "Không có gì", None, None, None, 106.0, "stop", 1, 0),
            ]
            conn.executemany(
                "INSERT INTO messages "
                "(session_id, role, content, tool_call_id, tool_calls, tool_name, "
                "timestamp, finish_reason, active, compacted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        async with self.client() as client:
            paged = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother&limit=10"
            )
            unpaged = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother"
            )

        self.assertEqual(paged.status_code, 200)
        self.assertEqual(unpaged.status_code, 200)
        expected = [
            ("user", "xong"),
            ("assistant", "Đọc ghi chú xong"),
            ("user", "cảm ơn"),
            ("assistant", "Không có gì"),
        ]
        for label, resp in (("paged", paged), ("unpaged", unpaged)):
            msgs = resp.json()["data"]["messages"]
            pairs = [(m["role"], m["content"]) for m in msgs]
            self.assertEqual(pairs, expected, label)
            for _, text in pairs:
                self.assertNotIn("CONTEXT COMPACTION", text)
                self.assertNotIn("PRIOR CONTEXT", text)


if __name__ == "__main__":
    unittest.main()
