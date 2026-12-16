"""Tests for 3-branch parallel market briefing execution, timeouts, partial failure, and CLI warning sanitization (MB-01)."""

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
from xnobrain.integrations.conversation_runner import sanitize_cli_output
from xnobrain.trusted_context import TrustedRequestContext


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}

    async def ensure_auto_combo(self):
        return {}


class MarketBriefingParallelTests(unittest.IsolatedAsyncioTestCase):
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

    async def _create_agent(self, client: AsyncClient, name: str) -> str:
        resp = await client.post("/xnobrain/api/runtime/v1/agents", json={"display_name": name})
        self.assertEqual(resp.status_code, 201, resp.text)
        return str(resp.json()["data"]["id"])

    async def _create_parallel_team(
        self, *, timeout_foreign: int | None = None
    ) -> tuple[str, dict[str, str]]:
        async with self.client() as client:
            idx_agent = await self._create_agent(client, "Index Branch Agent")
            fgn_agent = await self._create_agent(client, "Foreign Branch Agent")
            nws_agent = await self._create_agent(client, "News Branch Agent")
        team = self.service.create_team(
            {
                "name": "Market Briefing 3-Branch",
                "orchestrator_id": "big-brother",
                "coordinator_prompt": "",
                "max_parallel": 3,
                "members": [
                    {"agent_id": idx_agent, "role": "index_analyst", "allowed_tools": []},
                    {"agent_id": fgn_agent, "role": "foreign_analyst", "allowed_tools": []},
                    {"agent_id": nws_agent, "role": "news_analyst", "allowed_tools": []},
                ],
                "workflow": [
                    {
                        "id": "branch_index",
                        "agent_id": idx_agent,
                        "role": "VN-Index",
                        "task": "Read VN-Index and liquidity",
                        "branch_key": "index_liquidity",
                        "allowed_tools": ["vn-index-levels-by-date"],
                    },
                    {
                        "id": "branch_foreign",
                        "agent_id": fgn_agent,
                        "role": "Foreign Flows",
                        "task": "Read FPT/VCB/VNM foreign flows",
                        "branch_key": "foreign_flows",
                        **({"timeout_seconds": timeout_foreign} if timeout_foreign else {}),
                    },
                    {
                        "id": "branch_news",
                        "agent_id": nws_agent,
                        "role": "Corporate News",
                        "task": "Read approved news",
                        "branch_key": "corporate_news",
                    },
                    {
                        "id": "synthesize",
                        "agent_id": idx_agent,
                        "role": "Synthesis",
                        "task": "Synthesize briefing",
                        "needs": ["branch_index", "branch_foreign", "branch_news"],
                    },
                ],
            }
        )
        return str(team["id"]), {"idx": idx_agent, "fgn": fgn_agent, "nws": nws_agent}

    def test_sanitize_cli_output_strips_warnings_and_ansi(self) -> None:
        raw = (
            "\x1b[33m⚠ Warning: Hermes tool schema deprecation\x1b[0m\n"
            "\U0001f527 Auto-repaired tool name: 'xno_0123456789abcdef01234567' -> 'vn_index'\n"
            "WARNING: deprecated option ignored\n"
            "VN-Index closed at 1250.50 (+0.85%).\n"
        )
        cleaned, had_warn = sanitize_cli_output(raw)
        self.assertTrue(had_warn)
        self.assertEqual(cleaned, "VN-Index closed at 1250.50 (+0.85%).")

        only_warnings, had_only = sanitize_cli_output(
            "⚠ Warning: server stderr leak\nDeprecationWarning: foo"
        )
        self.assertTrue(had_only)
        self.assertEqual(only_warnings, "")

    async def test_parallel_branches_warning_only_rejection_missing_evidence_and_partial_failure(
        self,
    ) -> None:
        team_id, _ = await self._create_parallel_team()

        # Case 1: Warning-only output with exit_code=0 fails cleanly; sibling branches succeed and are preserved!
        active_branches: set[str] = set()
        both_parallel = asyncio.Event()
        seen_prompts: list[str] = []

        async def _warning_only_chat(agent_id: str, body: dict) -> dict:
            msg = str(body.get("message") or "")
            seen_prompts.append(msg)
            if "VN-Index and liquidity" in msg:
                active_branches.add("idx")
                if len(active_branches) >= 2:
                    both_parallel.set()
                await asyncio.sleep(0.02)
                return {
                    "response": "⚠ Warning: harmless banner\nVNINDEX=1250.50",
                    "conversation_id": "team-exec-idx",
                    "exit_code": 0,
                    "evidence_records": [
                        {
                            "evidence_id": "ev_idx_1",
                            "tool_name": "vn-index-levels-by-date",
                            "row_count": 1,
                            "truncated": False,
                            "payload_sha256": "sha256:" + ("1" * 64),
                        }
                    ],
                }
            if "foreign flows" in msg:
                active_branches.add("fgn")
                if len(active_branches) >= 2:
                    both_parallel.set()
                await asyncio.sleep(0.02)
                return {
                    "response": "⚠ Warning: ONLY CLI warning, no real market summary",
                    "conversation_id": "team-exec-fgn",
                    "exit_code": 0,
                }
            return {
                "response": "News source unconfigured.",
                "conversation_id": "team-exec-nws",
                "exit_code": 0,
            }

        with patch.object(self.service.agents, "chat", side_effect=_warning_only_chat):
            started = await self.service.team_runs.start_test_run(
                team_id,
                {
                    "prompt": "Run market briefing",
                    "execution_context": {
                        "organization_id": "org_1",
                        "target_session_date": "2026-04-17",
                        "step_mcp_grants": {
                            "branch_index": {
                                "catalog_id": "xno-financial-statements",
                                "step_id": "branch_index",
                                "grant": "mcp_wf_" + ("a" * 64),
                                "allowed_tools": ["vn-index-levels-by-date"],
                                "max_rows": 500,
                                "expires_at": "2099-01-01T00:00:00Z",
                            }
                        },
                    },
                },
                trusted_context=TrustedRequestContext(
                    subject="usr_nghiem",
                    tenant_id="t_1",
                    organization_id="org_1",
                    control_execution_org="org_1",
                ),
            )
            # Wait for completion via get_run
            for _ in range(50):
                snap = self.service.team_runs.get_test_run(team_id, started["test_run_id"])
                if snap["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)

        self.assertTrue(both_parallel.is_set(), "Parallel branches must run concurrently")
        self.assertEqual(snap["status"], "failed")
        by_step = {s["id"]: s for s in snap["steps"]}
        self.assertEqual(by_step["branch_index"]["status"], "completed")
        self.assertEqual(by_step["branch_index"]["branch_key"], "index_liquidity")
        self.assertEqual(by_step["branch_index"]["session_date"], "2026-04-17")
        self.assertEqual(by_step["branch_index"]["summary"], "VNINDEX=1250.50")
        self.assertEqual(by_step["branch_foreign"]["status"], "failed")
        self.assertEqual(by_step["branch_foreign"]["error"], "worker_warning_only_or_empty")
        self.assertEqual(by_step["branch_news"]["status"], "completed")
        self.assertEqual(by_step["synthesize"]["status"], "failed")
        self.assertEqual(by_step["synthesize"]["error"], "dependency_failed")

        # Case 2: Step granted MCP tools exiting 0 with NO evidence records fails closed.
        async def _no_evidence_chat(agent_id: str, body: dict) -> dict:
            return {"response": "Fabricated numbers without calling MCP", "exit_code": 0}

        with patch.object(self.service.agents, "chat", side_effect=_no_evidence_chat):
            started2 = await self.service.team_runs.start_test_run(
                team_id,
                {
                    "prompt": "Run without calling MCP",
                    "execution_context": {
                        "organization_id": "org_1",
                        "target_session_date": "2026-04-17",
                        "step_mcp_grants": {
                            "branch_index": {
                                "catalog_id": "xno-financial-statements",
                                "step_id": "branch_index",
                                "grant": "mcp_wf_" + ("a" * 64),
                                "allowed_tools": ["vn-index-levels-by-date"],
                                "max_rows": 500,
                                "expires_at": "2099-01-01T00:00:00Z",
                            }
                        },
                    },
                },
                trusted_context=TrustedRequestContext(
                    subject="usr_nghiem",
                    tenant_id="t_1",
                    organization_id="org_1",
                    control_execution_org="org_1",
                ),
            )
            for _ in range(50):
                snap2 = self.service.team_runs.get_test_run(team_id, started2["test_run_id"])
                if snap2["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)

        self.assertEqual(snap2["status"], "failed")
        by_step2 = {s["id"]: s for s in snap2["steps"]}
        self.assertEqual(by_step2["branch_index"]["status"], "failed")
        self.assertEqual(by_step2["branch_index"]["error"], "missing_mcp_evidence")

    async def test_per_step_timeout_and_all_branches_success_synthesis(self) -> None:
        team_id, _ = await self._create_parallel_team(timeout_foreign=1)

        async def _slow_foreign_chat(agent_id: str, body: dict) -> dict:
            msg = str(body.get("message") or "")
            if "foreign flows" in msg:
                await asyncio.sleep(2.5)
            return {"response": "Done", "exit_code": 0}

        with patch.object(self.service.agents, "chat", side_effect=_slow_foreign_chat):
            started = await self.service.team_runs.start_test_run(
                team_id,
                {
                    "prompt": "Check per-step timeout",
                    "execution_context": {
                        "organization_id": "org_1",
                        "target_session_date": "2026-04-17",
                    },
                },
                trusted_context=TrustedRequestContext(
                    subject="usr_nghiem",
                    tenant_id="t_1",
                    organization_id="org_1",
                    control_execution_org="org_1",
                ),
            )
            for _ in range(160):
                snap = self.service.team_runs.get_test_run(team_id, started["test_run_id"])
                if snap["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)

        self.assertEqual(snap["status"], "failed")
        by_step = {s["id"]: s for s in snap["steps"]}
        self.assertEqual(by_step["branch_foreign"]["status"], "failed")
        self.assertEqual(by_step["branch_foreign"]["error"], "step_timeout")
        self.assertEqual(by_step["branch_index"]["status"], "completed")
        self.assertEqual(by_step["synthesize"]["status"], "failed")
        self.assertEqual(by_step["synthesize"]["error"], "dependency_failed")

        # Now test clean 3-branch success -> synthesis includes shared target_session_date!
        async def _happy_chat(agent_id: str, body: dict) -> dict:
            msg = str(body.get("message") or "")
            if "Target market trading session date" in msg:
                self.assertIn("2026-04-17", msg)
            return {"response": "Verified branch output", "exit_code": 0}

        with patch.object(self.service.agents, "chat", side_effect=_happy_chat):
            ok_start = await self.service.team_runs.start_test_run(
                team_id,
                {
                    "prompt": "Happy 3-branch run",
                    "execution_context": {
                        "organization_id": "org_1",
                        "target_session_date": "2026-04-17",
                    },
                },
                trusted_context=TrustedRequestContext(
                    subject="usr_nghiem",
                    tenant_id="t_1",
                    organization_id="org_1",
                    control_execution_org="org_1",
                ),
            )
            for _ in range(50):
                ok_snap = self.service.team_runs.get_test_run(team_id, ok_start["test_run_id"])
                if ok_snap["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)

        self.assertEqual(ok_snap["status"], "completed", ok_snap)
        self.assertEqual(ok_snap["result"]["output_markdown"], "Verified branch output")
