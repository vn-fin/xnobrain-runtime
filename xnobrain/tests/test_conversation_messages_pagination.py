"""Bounded cursor pagination tests for conversation message history."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager, conversations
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

SUMMARY = "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted."
SUMMARY_END = "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
MERGED_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
MERGED_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"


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

    def _insert_history(self, session_id: str, rows: list[tuple]) -> list[str]:
        """Insert (role, content, timestamp, active, compacted[, extra]) rows; return ids."""
        ids = []
        with closing(sqlite3.connect(self.root / "state.db")) as conn, conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            for column, kind in (
                ("active", "INTEGER NOT NULL DEFAULT 1"),
                ("compacted", "INTEGER NOT NULL DEFAULT 0"),
                ("display_kind", "TEXT"),
            ):
                if column not in columns:
                    conn.execute(f"ALTER TABLE messages ADD COLUMN {column} {kind}")
            for role, content, timestamp, active, compacted, *extra in rows:
                values = {
                    "session_id": session_id,
                    "role": role,
                    "content": content,
                    "timestamp": timestamp,
                    "active": active,
                    "compacted": compacted,
                    **(extra[0] if extra else {}),
                }
                cursor = conn.execute(
                    f"INSERT INTO messages ({', '.join(values)}) "
                    f"VALUES ({', '.join('?' * len(values))})",
                    tuple(values.values()),
                )
                ids.append(str(cursor.lastrowid))
        return ids

    async def _page(self, client: AsyncClient, session_id: str, query: str = "") -> dict:
        response = await client.get(
            f"/xnobrain/api/runtime/v1/sessions/{session_id}/messages?agent=big-brother{query}"
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    async def _history(self, session_id: str) -> list[tuple[str, str, str]]:
        """Read the history whole and in pages of two, and require the same result."""
        async with self.client() as client:
            whole = (await self._page(client, session_id))["messages"]
            paged: list[dict] = []
            cursor = ""
            while cursor is not None:
                page = await self._page(client, session_id, f"&limit=2&cursor={cursor}")
                paged = page["messages"] + paged
                cursor = page["next_cursor"]
        result = [(str(m["id"]), m["role"], m["content"]) for m in whole]
        self.assertEqual([(str(m["id"]), m["role"], m["content"]) for m in paged], result)
        return result

    async def test_history_keeps_every_turn_once_across_two_compactions(self) -> None:
        session_id = self._create_session("Two compactions")
        ids = self._insert_history(
            session_id,
            [
                ("user", "question A", 100.1, 0, 1),
                ("assistant", "answer A", 101.1, 0, 1),
                ("user", "question B", 102.1, 0, 1),
                ("assistant", "answer B", 103.1, 0, 1),
                # First compaction: summary, then a copy of the B turn.
                ("user", f"{SUMMARY}\n{SUMMARY_END}", 103.5, 0, 1),
                ("user", "question B", 102.1, 0, 1, {"display_kind": "note"}),
                ("assistant", "answer B", 103.1, 0, 1),
                ("user", "question C", 104.1, 0, 1),
                ("assistant", "answer C", 105.1, 0, 1),
                # Second compaction: only the C turn is copied.
                ("user", f"{SUMMARY}\n{SUMMARY_END}", 105.5, 1, 0),
                ("user", "question C", 104.1, 1, 0),
                ("assistant", "answer C", 105.1, 1, 0),
                ("user", "undone", 106.1, 0, 0),
                ("user", "question D", 107.1, 1, 0),
            ],
        )
        self.assertEqual(
            await self._history(session_id),
            [
                (ids[0], "user", "question A"),
                (ids[1], "assistant", "answer A"),
                (ids[2], "user", "question B"),
                (ids[3], "assistant", "answer B"),
                (ids[7], "user", "question C"),
                (ids[8], "assistant", "answer C"),
                (ids[13], "user", "question D"),
            ],
        )

    async def test_history_strips_only_the_summary_merged_into_a_message(self) -> None:
        appended = f"{MERGED_HEADER}\nreal answer\n\n{MERGED_DELIMITER}\n\n{SUMMARY}\n{SUMMARY_END}"
        prepended = f"{SUMMARY}\n{SUMMARY_END}\n\nreal question"
        encoded = "\x00json:" + json.dumps([{"type": "text", "text": prepended}])
        call = json.dumps([{"id": "c1", "function": {"name": "terminal", "arguments": "{}"}}])
        for label, archived, live, expected in (
            (
                "originals archived",
                [("user", "real question", 100.1, 0, 1), ("assistant", "real answer", 101.1, 0, 1)],
                [("user", prepended, 100.1, 1, 0), ("assistant", appended, 101.1, 1, 0)],
                [(0, "user", "real question"), (1, "assistant", "real answer")],
            ),
            (
                "no original",
                [("user", "old", 99.1, 0, 1)],
                [("user", prepended, 100.1, 1, 0)],
                [(0, "user", "old"), (1, "user", "real question")],
            ),
            (
                "no original, summary appended",
                [("user", "old", 99.1, 0, 1)],
                [("assistant", appended, 100.1, 1, 0)],
                [(0, "user", "old"), (1, "assistant", "real answer")],
            ),
            (
                "multimodal copy",
                [("user", "real question", 100.1, 0, 1)],
                [("user", encoded, 100.1, 1, 0)],
                [(0, "user", "real question")],
            ),
            (
                "tool call without text",
                [("user", "old", 99.1, 0, 1)],
                [("assistant", f"{SUMMARY}\n{SUMMARY_END}", 100.1, 1, 0, {"tool_calls": call})],
                [(0, "user", "old"), (1, "assistant", "")],
            ),
        ):
            with self.subTest(label):
                session_id = self._create_session(label)
                ids = self._insert_history(session_id, archived + live)
                self.assertEqual(
                    await self._history(session_id),
                    [(ids[index], role, text) for index, role, text in expected],
                )

    async def test_history_keeps_summary_text_pasted_by_the_user(self) -> None:
        session_id = self._create_session("Pasted")
        pasted = [
            f"{SUMMARY}\n{SUMMARY_END}\n\nwhat is this?",
            f"{SUMMARY}\n{SUMMARY_END}",
            MERGED_HEADER,
        ]
        self._insert_history(
            session_id,
            [
                ("user", "old", 99.1, 0, 1),
                ("user", "old", 99.1, 1, 0),
                *(("user", text, 100.1 + index, 1, 0) for index, text in enumerate(pasted)),
            ],
        )
        self.assertEqual([m[2] for m in await self._history(session_id)], ["old", *pasted])

    async def test_history_merges_restamped_copies_but_not_repeated_messages(self) -> None:
        session_id = self._create_session("Repeats")
        ids = self._insert_history(
            session_id,
            [
                # A chat platform gives whole seconds, so two messages can share one.
                ("user", "first", 90.0, 0, 1),
                ("user", "second", 90.0, 0, 1),
                ("user", "hi", 100.1, 0, 1),
                ("assistant", "hello", 101.1, 0, 1),
                ("user", "hi", 102.1, 0, 1),
                ("user", "and this", 103.1, 0, 1),
                # Stamped with the compaction time, followed by an older tail row.
                ("assistant", "hello", 110.1, 1, 0),
                # Two questions in a row are joined under the first one's timestamp.
                ("user", "hi\n\nand this", 102.1, 1, 0),
                ("assistant", "hello", 111.1, 1, 0),
                ("user", "hi", 112.1, 1, 0),
                ("user", "hi", 113.1, 1, 0),
            ],
        )
        self.assertEqual(
            [(m[0], m[2]) for m in await self._history(session_id)],
            [
                (ids[0], "first"),
                (ids[1], "second"),
                (ids[2], "hi"),
                (ids[3], "hello"),
                (ids[4], "hi"),
                (ids[5], "and this"),
                (ids[8], "hello"),
                (ids[9], "hi"),
                (ids[10], "hi"),
            ],
        )

    async def test_history_keeps_repeated_answers_before_a_compaction(self) -> None:
        session_id = self._create_session("Repeated answers")
        pasted = f"{SUMMARY}\n{SUMMARY_END}"
        ids = self._insert_history(
            session_id,
            [
                ("user", "install", 100.1, 0, 1),
                ("user", "ok", 101.1, 0, 1),
                ("user", "ok", 102.1, 0, 1),
                ("user", pasted, 103.1, 0, 1),
                ("user", "ok", 104.1, 0, 1),
                ("user", f"{SUMMARY}\n{SUMMARY_END}", 105.1, 0, 1),
                ("user", "ok", 102.1, 0, 1),
                ("user", pasted, 103.1, 0, 1),
                ("user", "ok", 104.1, 0, 1),
                ("user", "ok", 106.1, 0, 1),
                ("user", f"{SUMMARY}\n{SUMMARY_END}\n\nok", 104.1, 1, 0),
                ("user", "ok", 106.1, 1, 0),
            ],
        )
        self.assertEqual([m[0] for m in await self._history(session_id)], [*ids[:5], ids[9]])

    async def test_history_hides_a_turn_undone_after_compaction(self) -> None:
        session_id = self._create_session("Undo")
        self._insert_history(
            session_id,
            [
                ("user", "kept", 100.1, 0, 1),
                ("user", "undone", 101.1, 0, 1),
                ("user", "kept", 100.1, 1, 0),
                ("user", "undone", 101.1, 0, 0),
            ],
        )
        self.assertEqual([m[2] for m in await self._history(session_id)], ["kept"])

    async def test_cursor_stays_valid_when_compaction_runs_between_pages(self) -> None:
        session_id = self._create_session("Compaction while reading")
        turns = [("user", f"message {index}", 100.1 + index) for index in range(6)]
        self._insert_history(session_id, [(*turn, 1, 0) for turn in turns])
        async with self.client() as client:
            newest = await self._page(client, session_id, "&limit=2")
            with closing(sqlite3.connect(self.root / "state.db")) as conn, conn:
                conn.execute(
                    "UPDATE messages SET active = 0, compacted = 1 WHERE session_id = ?",
                    (session_id,),
                )
            self._insert_history(
                session_id,
                [("user", f"{SUMMARY}\n{SUMMARY_END}", 106.0, 1, 0), (*turns[-1], 1, 0)],
            )
            older = await self._page(
                client, session_id, f"&limit=10&cursor={newest['next_cursor']}"
            )
        self.assertEqual(
            [m["content"] for m in older["messages"] + newest["messages"]],
            [turn[1] for turn in turns],
        )

    async def test_answers_name_the_question_that_started_their_turn(self) -> None:
        session_id = self._create_session("Question links")
        called = {"tool_calls": '[{"id": "call-1"}]', "finish_reason": "tool_calls"}
        ids = self._insert_history(
            session_id,
            [
                ("user", "question A", 100.1, 0, 1),
                ("assistant", "answer A", 101.1, 0, 1),
                # The row of question B is missing from storage.
                ("assistant", "answer B", 103.1, 0, 1),
                ("user", "question C", 104.1, 0, 1),
                ("assistant", "", 105.1, 0, 1, called),
                # Compaction runs in the middle of turn C and copies the turns before it.
                ("user", f"{SUMMARY}\n{SUMMARY_END}", 105.5, 1, 0),
                ("assistant", "answer B", 103.1, 1, 0),
                ("user", "question C", 104.1, 1, 0),
                ("assistant", "", 105.1, 1, 0, called),
                ("assistant", "answer C", 106.1, 1, 0),
                ("user", "undone", 107.1, 0, 0),
                ("assistant", "answer without a question", 108.1, 1, 0),
            ],
        )
        expected = {ids[1]: ids[0], ids[9]: ids[3]}
        async with self.client() as client:
            for query in ("", "&limit=1", "&limit=2", "&limit=50"):
                messages: list[dict] = []
                cursor: str | None = ""
                while cursor is not None:
                    page = await self._page(
                        client, session_id, f"{query}&cursor={cursor}" if query else ""
                    )
                    messages += page["messages"]
                    cursor = page.get("next_cursor")
                links = {
                    str(m["id"]): str(m["question_id"]) for m in messages if "question_id" in m
                }
                self.assertEqual(links, expected, query)

    async def test_compaction_committed_during_a_read_stays_out_of_it(self) -> None:
        turns = [("user", "question", 100.1), ("assistant", "answer", 101.1)]
        plan = conversations._compaction_display_plan

        def plan_then_compact(conn, session_id):
            result = plan(conn, session_id)
            with closing(sqlite3.connect(self.root / "state.db")) as writer, writer:
                writer.execute(
                    "UPDATE messages SET active = 0, compacted = 1 WHERE session_id = ?",
                    (session_id,),
                )
            self._insert_history(
                session_id,
                [
                    ("user", f"{SUMMARY}\n{SUMMARY_END}", 101.5, 1, 0),
                    *((*turn, 1, 0) for turn in turns),
                ],
            )
            return result

        for query in ("", "&limit=10"):
            with self.subTest(query=query):
                session_id = self._create_session(f"Compaction inside a read {query}")
                self._insert_history(session_id, [(*turn, 1, 0) for turn in turns])
                with closing(sqlite3.connect(self.root / "state.db")) as conn:
                    conn.execute("PRAGMA journal_mode = WAL")
                async with self.client() as client:
                    with patch.object(conversations, "_compaction_display_plan", plan_then_compact):
                        during = await self._page(client, session_id, query)
                    after = await self._page(client, session_id, query)
                for page in (during, after):
                    self.assertEqual(
                        [m["content"] for m in page["messages"]], [turn[1] for turn in turns]
                    )


if __name__ == "__main__":
    unittest.main()
