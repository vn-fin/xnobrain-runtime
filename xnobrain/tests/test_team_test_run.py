"""Tests for bounded team test-run execution, citation extraction, and HMAC proof."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.services.citations import verify_test_proof


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}


class TeamTestRunTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.root = base / "root"
        self.profiles = base / "profiles"
        self.data = base / "data"
        self.root.mkdir(parents=True)
        self.profiles.mkdir(parents=True)
        (self.root / "config.yaml").write_text(
            yaml.safe_dump({"model": {"provider": "custom:xnobrain", "default": "auto"}}),
            encoding="utf-8",
        )
        self.env = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": str(self.data),
                "RUNTIME_INCLUDE_PACKAGED_SKILLS": "false",
                "RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "",
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "test-shared-secret",
            },
        )
        self.env.start()
        app = FastAPI()
        self.composition = XNOBrainApplication(
            AgentManager(
                root_profile=self.root,
                profiles_root=self.profiles,
                legacy_agents_root=base / "legacy-agents",
            ),
            GlobalConfigManager(root_profile=self.root),
            _FakeRouter(),
        )
        self.composition.register(app)
        self.app = app
        self.service = self.composition.service

    def tearDown(self) -> None:
        self.env.stop()
        self.temporary.cleanup()

    def client(self) -> AsyncClient:
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    async def _create_sample_team(self, client: AsyncClient) -> tuple[str, str]:
        agent = await client.post(
            "/xnobrain/api/runtime/v1/agents",
            json={"display_name": "Foreign Flow Desk"},
        )
        self.assertEqual(agent.status_code, 201, agent.text)
        agent_id = agent.json()["data"]["id"]
        team = await client.post(
            "/xnobrain/api/runtime/v1/teams",
            json={
                "name": "VN30 Foreign Monitor",
                "orchestrator_id": "big-brother",
                "members": [
                    {
                        "agent_id": agent_id,
                        "role": "Flow analyst",
                        "allowed_tools": ["terminal"],
                    }
                ],
                "workflow": [
                    {
                        "id": "stage-flow",
                        "agent_id": agent_id,
                        "role": "Flow analyst",
                        "task": "Fetch VN30 foreign flow",
                    }
                ],
            },
        )
        self.assertEqual(team.status_code, 201, team.text)
        return team.json()["data"]["id"], agent_id

    async def test_empty_prompt_and_missing_team_errors(self) -> None:
        async with self.client() as client:
            team_id, _ = await self._create_sample_team(client)
            missing = await client.post(
                "/xnobrain/api/runtime/v1/teams/does-not-exist/test-run",
                json={"prompt": "Check VN30"},
            )
            self.assertEqual(missing.status_code, 404)

            empty = await client.post(
                f"/xnobrain/api/runtime/v1/teams/{team_id}/test-run",
                json={"prompt": "   "},
            )
            self.assertEqual(empty.status_code, 422)
            self.assertEqual(empty.json()["error"]["code"], "empty_prompt")

    async def test_test_run_extracts_citations_signs_proof_and_cleans_up(self) -> None:
        async with self.client() as client:
            team_id, agent_id = await self._create_sample_team(client)
            deleted_sessions: list[tuple[str, str]] = []

            async def fake_chat(target_agent: str, request: dict) -> dict:
                if target_agent == agent_id:
                    return {
                        "response": "HPG +412 ty, VHM +185 ty",
                        "conversation_id": "test-conv-worker",
                    }
                return {
                    "response": "## Ket qua kiem thu\n- Khoi ngoai mua rong +597 ty",
                    "conversation_id": "test-conv-synth",
                }

            def fake_get_conversation(target_agent: str, conversation_id: str) -> dict:
                if conversation_id == "test-conv-worker":
                    return {
                        "messages": [
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "function": {
                                            "name": "xno_foreign_flow",
                                            "arguments": '{"basket":"VN30","sessions":5}',
                                        },
                                    },
                                    {
                                        "id": "call_2",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path":"notes/vn30.md"}',
                                        },
                                    },
                                    {
                                        "id": "call_3",
                                        "function": {
                                            "name": "web_fetch",
                                            "arguments": '{"url":"https://example.local/hsx"}',
                                        },
                                    },
                                ],
                            },
                            {"role": "tool", "tool_call_id": "call_1", "content": '{"net": 597}'},
                            {"role": "tool", "tool_call_id": "call_2", "content": "note body"},
                            {"role": "tool", "tool_call_id": "call_3", "content": "hsx close"},
                        ]
                    }
                return {"messages": []}

            def fake_delete_conversation(target_agent: str, conversation_id: str) -> dict:
                deleted_sessions.append((target_agent, conversation_id))
                return {"deleted": True}

            with (
                patch.object(self.service.agents, "chat", side_effect=fake_chat),
                patch.object(
                    self.service.agents, "get_conversation", side_effect=fake_get_conversation
                ),
                patch.object(
                    self.service.agents,
                    "delete_conversation",
                    side_effect=fake_delete_conversation,
                ),
            ):
                response = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-run",
                    json={"prompt": "Tong hop khoi ngoai VN30 5 phien"},
                )

            self.assertEqual(response.status_code, 200, response.text)
            data = response.json()["data"]
            self.assertEqual(data["team_id"], team_id)
            self.assertIn("Khoi ngoai mua rong +597 ty", data["output_markdown"])
            self.assertEqual([item["id"] for item in data["bundled_agents"]], [agent_id])
            self.assertEqual(
                [item["kind"] for item in data["citations"]],
                ["tool_query", "file_read", "web_fetch"],
            )
            self.assertTrue(data["bundle_digest"].startswith("sha256:"))
            self.assertTrue(
                verify_test_proof(
                    proof=data["test_proof"],
                    team_id=team_id,
                    prompt=data["prompt"],
                    output_markdown=data["output_markdown"],
                    citations=data["citations"],
                    bundle_digest=data["bundle_digest"],
                    secret="test-shared-secret",
                )
            )
            self.assertFalse(
                verify_test_proof(
                    proof=data["test_proof"],
                    team_id=team_id,
                    prompt=data["prompt"],
                    output_markdown="tampered output",
                    citations=data["citations"],
                    bundle_digest=data["bundle_digest"],
                    secret="test-shared-secret",
                )
            )
            self.assertIn((agent_id, "test-conv-worker"), deleted_sessions)

            runs = await client.get(f"/xnobrain/api/runtime/v1/teams/{team_id}/runs")
            self.assertEqual(runs.status_code, 200)
            self.assertEqual(runs.json()["data"], [])

    async def test_timeout_and_failure_statuses(self) -> None:
        async with self.client() as client:
            team_id, _ = await self._create_sample_team(client)

            async def slow_chat(_agent: str, _request: dict) -> dict:
                await asyncio.sleep(0.25)
                return {"response": "late"}

            original_timeout = self.service.team_runs._test_run_timeout_seconds
            self.assertIsNone(original_timeout)
            self.service.team_runs._test_run_timeout_seconds = 0.02
            try:
                with patch.object(self.service.agents, "chat", side_effect=slow_chat):
                    timed_out = await client.post(
                        f"/xnobrain/api/runtime/v1/teams/{team_id}/test-run",
                        json={"prompt": "Run timeout test"},
                    )
                self.assertEqual(timed_out.status_code, 504)
                self.assertEqual(timed_out.json()["error"]["code"], "test_run_timeout")
            finally:
                self.service.team_runs._test_run_timeout_seconds = original_timeout

            async def failing_chat(_agent: str, _request: dict) -> dict:
                return {"response": "", "failed": True, "exit_code": 1}

            with patch.object(self.service.agents, "chat", side_effect=failing_chat):
                failed = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-run",
                    json={"prompt": "Run failure test"},
                )
            self.assertEqual(failed.status_code, 422)
            self.assertEqual(failed.json()["error"]["code"], "test_run_failed")
