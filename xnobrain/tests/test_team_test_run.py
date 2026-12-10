"""Tests for observable team test-run progress, citations, failures, retries, and HMAC proof."""

from __future__ import annotations

import asyncio
import json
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
from xnobrain.services.base import ServiceError
from xnobrain.services.citations import resolve_proof_secret, verify_test_proof


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}


def _parse_sse(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for frame in raw_text.split("\n\n"):
        if not frame.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in frame.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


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

    def test_missing_signing_key_rejects_proof(self):
        with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": ""}):
            with self.assertRaises(ServiceError) as raised:
                resolve_proof_secret()
        self.assertEqual(raised.exception.code, "test_proof_unavailable")
        self.assertEqual(raised.exception.status, 503)

    def client(self) -> AsyncClient:
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    async def _create_agent(self, client: AsyncClient, display_name: str) -> str:
        response = await client.post(
            "/xnobrain/api/runtime/v1/agents",
            json={"display_name": display_name},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["data"]["id"]

    async def _create_sample_team(
        self,
        client: AsyncClient,
        *,
        workflow: list[dict] | None = None,
        members: list[dict] | None = None,
        max_parallel: int = 2,
    ) -> tuple[str, str]:
        agent_id = await self._create_agent(client, "Foreign Flow Desk")
        team_members = members or [
            {
                "agent_id": agent_id,
                "role": "Flow analyst",
                "allowed_tools": ["terminal"],
            }
        ]
        team_workflow = workflow or [
            {
                "id": "stage-flow",
                "agent_id": agent_id,
                "role": "Flow analyst",
                "task": "Fetch VN30 foreign flow",
            }
        ]
        team = await client.post(
            "/xnobrain/api/runtime/v1/teams",
            json={
                "name": "VN30 Foreign Monitor",
                "orchestrator_id": "big-brother",
                "members": team_members,
                "workflow": team_workflow,
                "max_parallel": max_parallel,
            },
        )
        self.assertEqual(team.status_code, 201, team.text)
        return team.json()["data"]["id"], agent_id

    async def test_empty_prompt_and_missing_team_errors(self) -> None:
        async with self.client() as client:
            team_id, _ = await self._create_sample_team(client)
            for suffix in ("test-run", "test-runs"):
                missing = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/does-not-exist/{suffix}",
                    json={"prompt": "Check VN30"},
                )
                self.assertEqual(missing.status_code, 404)

                empty = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/{suffix}",
                    json={"prompt": "   "},
                )
                self.assertEqual(empty.status_code, 422)
                self.assertEqual(empty.json()["error"]["code"], "empty_prompt")

            not_found = await client.get(
                f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/trun_missing"
            )
            self.assertEqual(not_found.status_code, 404)

            stream_not_found = await client.get(
                f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/trun_missing/events"
            )
            self.assertEqual(stream_not_found.status_code, 404)

    async def test_observable_progress_tracks_parallel_steps_and_streams_final_proof(self) -> None:
        async with self.client() as client:
            agent_a = await self._create_agent(client, "Flow Desk")
            agent_b = await self._create_agent(client, "Macro Desk")
            agent_c = await self._create_agent(client, "Summary Desk")
            team_id, _ = await self._create_sample_team(
                client,
                members=[
                    {"agent_id": agent_a, "role": "Flow analyst", "allowed_tools": ["terminal"]},
                    {"agent_id": agent_b, "role": "Macro analyst", "allowed_tools": ["terminal"]},
                    {"agent_id": agent_c, "role": "Report writer", "allowed_tools": ["terminal"]},
                ],
                workflow=[
                    {
                        "id": "step-flow",
                        "agent_id": agent_a,
                        "role": "Flow analyst",
                        "task": "Fetch flow",
                        "needs": [],
                    },
                    {
                        "id": "step-macro",
                        "agent_id": agent_b,
                        "role": "Macro analyst",
                        "task": "Fetch macro",
                        "needs": [],
                    },
                    {
                        "id": "step-report",
                        "agent_id": agent_c,
                        "role": "Report writer",
                        "task": "Compile report",
                        "needs": ["step-flow", "step-macro"],
                    },
                ],
                max_parallel=2,
            )

            both_parallel_started = asyncio.Event()
            release_flow = asyncio.Event()
            release_macro = asyncio.Event()
            release_report = asyncio.Event()
            started_parallel: set[str] = set()

            async def fake_chat(target_agent: str, request: dict) -> dict:
                if target_agent == agent_a:
                    started_parallel.add("step-flow")
                    if len(started_parallel) == 2:
                        both_parallel_started.set()
                    await release_flow.wait()
                    return {
                        "response": "Flow net buy +120B",
                        "conversation_id": "conv-flow",
                        "messages": [
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_flow",
                                        "function": {
                                            "name": "web_fetch",
                                            "arguments": '{"url":"https://example.local/flow"}',
                                        },
                                    }
                                ],
                            },
                            {"role": "tool", "tool_call_id": "call_flow", "content": "flow ok"},
                        ],
                    }
                if target_agent == agent_b:
                    started_parallel.add("step-macro")
                    if len(started_parallel) == 2:
                        both_parallel_started.set()
                    await release_macro.wait()
                    return {"response": "Macro stable", "conversation_id": "conv-macro"}
                if target_agent == agent_c:
                    await release_report.wait()
                    return {"response": "Compiled report", "conversation_id": "conv-report"}
                return {"response": "Final verified output", "conversation_id": "conv-lead"}

            with patch.object(self.service.agents, "chat", side_effect=fake_chat):
                started = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs",
                    json={"prompt": "Analyze VN30 flow and macro"},
                )
                self.assertEqual(started.status_code, 202, started.text)
                initial = started.json()["data"]
                test_run_id = initial["test_run_id"]
                self.assertTrue(test_run_id.startswith("trun_"))
                self.assertIsNone(initial["result"])
                self.assertEqual(
                    [(step["id"], step["status"]) for step in initial["steps"]],
                    [
                        ("step-flow", "pending"),
                        ("step-macro", "pending"),
                        ("step-report", "pending"),
                    ],
                )

                await asyncio.wait_for(both_parallel_started.wait(), timeout=2.0)
                parallel_resp = await client.get(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/{test_run_id}"
                )
                self.assertEqual(parallel_resp.status_code, 200)
                parallel_snap = parallel_resp.json()["data"]
                self.assertEqual(parallel_snap["status"], "running")
                self.assertIsNone(parallel_snap["result"])
                self.assertEqual(
                    {step["id"]: step["status"] for step in parallel_snap["steps"]},
                    {
                        "step-flow": "running",
                        "step-macro": "running",
                        "step-report": "pending",
                    },
                )

                # Finish one parallel step while the other is still running and step-report is pending.
                release_flow.set()
                for _ in range(40):
                    mid_resp = await client.get(
                        f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/{test_run_id}"
                    )
                    mid_snap = mid_resp.json()["data"]
                    statuses = {step["id"]: step["status"] for step in mid_snap["steps"]}
                    if statuses["step-flow"] == "completed":
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(
                    statuses,
                    {
                        "step-flow": "completed",
                        "step-macro": "running",
                        "step-report": "pending",
                    },
                )

                release_macro.set()
                release_report.set()
                stream_resp = await client.get(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/{test_run_id}/events"
                )
                self.assertEqual(stream_resp.status_code, 200)
                parsed = _parse_sse(stream_resp.text)
                event_names = [name for name, _ in parsed]
                self.assertIn("connected", event_names)
                self.assertIn("test_run", event_names)
                self.assertEqual(event_names[-1], "done")

                final_snap = [payload for name, payload in parsed if name == "test_run"][-1]
                self.assertEqual(final_snap["test_run_id"], test_run_id)
                self.assertEqual(final_snap["status"], "completed")
                self.assertIsNone(final_snap["failed_step_id"])
                self.assertEqual(
                    {step["id"]: step["status"] for step in final_snap["steps"]},
                    {
                        "step-flow": "completed",
                        "step-macro": "completed",
                        "step-report": "completed",
                    },
                )
                result = final_snap["result"]
                self.assertIsNotNone(result)
                self.assertEqual(result["test_run_id"], test_run_id)
                self.assertEqual(result["output_markdown"], "Final verified output")
                self.assertTrue(
                    verify_test_proof(
                        proof=result["test_proof"],
                        team_id=team_id,
                        prompt=result["prompt"],
                        output_markdown=result["output_markdown"],
                        citations=result["citations"],
                        bundle_digest=result["bundle_digest"],
                        secret="test-shared-secret",
                    )
                )

            runs = await client.get(f"/xnobrain/api/runtime/v1/teams/{team_id}/runs")
            self.assertEqual(runs.status_code, 200)
            self.assertEqual(runs.json()["data"], [])

    async def test_failed_step_preserves_prior_steps_and_never_emits_proof(self) -> None:
        async with self.client() as client:
            agent_1 = await self._create_agent(client, "Collector")
            agent_2 = await self._create_agent(client, "Validator")
            agent_3 = await self._create_agent(client, "Publisher")
            team_id, _ = await self._create_sample_team(
                client,
                members=[
                    {"agent_id": agent_1, "role": "Collector", "allowed_tools": ["terminal"]},
                    {"agent_id": agent_2, "role": "Validator", "allowed_tools": ["terminal"]},
                    {"agent_id": agent_3, "role": "Publisher", "allowed_tools": ["terminal"]},
                ],
                workflow=[
                    {
                        "id": "step-collect",
                        "agent_id": agent_1,
                        "role": "Collector",
                        "task": "Collect filings",
                        "needs": [],
                    },
                    {
                        "id": "step-validate",
                        "agent_id": agent_2,
                        "role": "Validator",
                        "task": "Validate numbers",
                        "needs": ["step-collect"],
                    },
                    {
                        "id": "step-publish",
                        "agent_id": agent_3,
                        "role": "Publisher",
                        "task": "Write final memo",
                        "needs": ["step-validate"],
                    },
                ],
                max_parallel=1,
            )

            async def failing_second_step(target_agent: str, _request: dict) -> dict:
                if target_agent == agent_2:
                    return {"response": "", "failed": True, "exit_code": 1}
                return {"response": f"ok:{target_agent}", "conversation_id": f"conv-{target_agent}"}

            with patch.object(self.service.agents, "chat", side_effect=failing_second_step):
                started = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs",
                    json={"prompt": "Validate quarterly report"},
                )
                self.assertEqual(started.status_code, 202)
                test_run_id = started.json()["data"]["test_run_id"]
                stream_resp = await client.get(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/{test_run_id}/events"
                )
                parsed = _parse_sse(stream_resp.text)
                final_snap = [payload for name, payload in parsed if name == "test_run"][-1]
                self.assertEqual(final_snap["status"], "failed")
                self.assertEqual(final_snap["failed_step_id"], "step-validate")
                self.assertIsNone(final_snap["result"])
                by_id = {step["id"]: step for step in final_snap["steps"]}
                self.assertEqual(by_id["step-collect"]["status"], "completed")
                self.assertEqual(by_id["step-validate"]["status"], "failed")
                self.assertEqual(by_id["step-publish"]["error"], "dependency_failed")

                # Retry produces an independent run id with its own signed proof.
                async def succeeding_retry(target_agent: str, _request: dict) -> dict:
                    return {
                        "response": f"retry-ok:{target_agent}",
                        "conversation_id": f"retry-{target_agent}",
                    }

            with patch.object(self.service.agents, "chat", side_effect=succeeding_retry):
                retry_started = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs",
                    json={"prompt": "Validate quarterly report"},
                )
                self.assertEqual(retry_started.status_code, 202)
                retry_id = retry_started.json()["data"]["test_run_id"]
                self.assertNotEqual(retry_id, test_run_id)
                retry_stream = await client.get(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/{retry_id}/events"
                )
                retry_parsed = _parse_sse(retry_stream.text)
                retry_final = [payload for name, payload in retry_parsed if name == "test_run"][-1]
                self.assertEqual(retry_final["status"], "completed")
                self.assertIsNotNone(retry_final["result"])
                self.assertEqual(retry_final["result"]["test_run_id"], retry_id)
                self.assertTrue(retry_final["result"]["test_proof"].startswith("v1."))

            # Previous failed run remains failed with no proof.
            old_run = await client.get(
                f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/{test_run_id}"
            )
            self.assertEqual(old_run.status_code, 200)
            self.assertEqual(old_run.json()["data"]["status"], "failed")
            self.assertIsNone(old_run.json()["data"]["result"])

    async def test_sync_test_run_extracts_citations_signs_proof_and_timeout_errors(self) -> None:
        async with self.client() as client:
            team_id, agent_id = await self._create_sample_team(client)
            deleted_sessions: list[tuple[str, str]] = []

            async def fake_chat(target_agent: str, _request: dict) -> dict:
                if target_agent == agent_id:
                    return {"response": "Worker found +597B", "conversation_id": "test-conv-worker"}
                return {
                    "response": "Khoi ngoai mua rong +597 ty",
                    "conversation_id": "test-conv-lead",
                }

            def fake_get_conversation(target_agent: str, conversation_id: str) -> dict:
                if target_agent == agent_id and conversation_id == "test-conv-worker":
                    return {
                        "messages": [
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "function": {
                                            "name": "mcp__xno_data__foreign_flow",
                                            "arguments": '{"index":"VN30"}',
                                        },
                                    },
                                    {
                                        "id": "call_2",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path":"/data/vn30.csv"}',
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
                ["mcp_tool", "file_read", "web_fetch"],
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
            self.assertIn((agent_id, "test-conv-worker"), deleted_sessions)

            async def slow_chat(_agent: str, _request: dict) -> dict:
                await asyncio.sleep(0.25)
                return {"response": "late"}

            original_timeout = self.service.team_runs._test_run_timeout_seconds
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

    async def test_cancel_test_run_stops_active_run_and_withholds_proof(self) -> None:
        async with self.client() as client:
            team_id, agent_id = await self._create_sample_team(client)
            worker_started = asyncio.Event()
            never_done = asyncio.Event()

            async def blocking_chat(target_agent: str, _request: dict) -> dict:
                if target_agent == agent_id:
                    worker_started.set()
                    await never_done.wait()
                return {"response": "plan ok", "conversation_id": "conv-plan"}

            with patch.object(self.service.agents, "chat", side_effect=blocking_chat):
                started = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs",
                    json={"prompt": "Cancel in-flight test"},
                )
                self.assertEqual(started.status_code, 202)
                test_run_id = started.json()["data"]["test_run_id"]
                await asyncio.wait_for(worker_started.wait(), timeout=2.0)

                cancelled = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team_id}/test-runs/{test_run_id}/cancel"
                )
                self.assertEqual(cancelled.status_code, 200, cancelled.text)
                snap = cancelled.json()["data"]
                self.assertEqual(snap["test_run_id"], test_run_id)
                self.assertEqual(snap["status"], "cancelled")
                self.assertIsNone(snap["result"])
                self.assertEqual(snap["steps"][0]["status"], "cancelled")
