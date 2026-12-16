"""End-to-end draft market briefing verification: 3 branches, synthesis, 14-indicator Decimal validation, timeline events, step retry, zero external sends (ER-01..MB-03)."""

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
from xnobrain.services.market_briefing_evidence import normalize_market_evidence
from xnobrain.services.market_briefing_validator import validate_market_briefing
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


class MarketBriefingE2ETests(unittest.IsolatedAsyncioTestCase):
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

    async def test_e2e_draft_test_run_validation_and_step_retry_zero_external_sends(self) -> None:
        async with self.client() as client:
            idx_agent = await self._create_agent(client, "Nghiem Index")
            fgn_agent = await self._create_agent(client, "Nghiem Foreign")
            nws_agent = await self._create_agent(client, "Nghiem News")

        team = self.service.create_team(
            {
                "name": "Market Briefing Draft E2E",
                "orchestrator_id": "big-brother",
                "coordinator_prompt": "",
                "max_parallel": 3,
                "result_review": "required",
                "members": [
                    {"agent_id": idx_agent, "role": "index_analyst", "allowed_tools": []},
                    {"agent_id": fgn_agent, "role": "foreign_analyst", "allowed_tools": []},
                    {
                        "agent_id": nws_agent,
                        "role": "news_analyst",
                        "allowed_tools": [],
                    },
                ],
                "workflow": [
                    {
                        "id": "branch_index",
                        "agent_id": idx_agent,
                        "role": "Index & Liquidity",
                        "task": "Fetch VNINDEX and liquidity",
                        "branch_key": "index_liquidity",
                        "allowed_tools": ["vn-index-levels-by-date"],
                    },
                    {
                        "id": "branch_foreign",
                        "agent_id": fgn_agent,
                        "role": "Foreign Trading",
                        "task": "Fetch foreign trading FPT VCB VNM",
                        "branch_key": "foreign_flows",
                        "allowed_tools": ["vn-latest-foreign-trading"],
                    },
                    {
                        "id": "branch_news",
                        "agent_id": nws_agent,
                        "role": "Corporate News",
                        "task": "Check corporate news status",
                        "branch_key": "corporate_news",
                        "allowed_tools": [],
                    },
                    {
                        "id": "synthesize",
                        "agent_id": idx_agent,
                        "role": "Synthesis",
                        "task": "Synthesize 14-indicator market briefing",
                        "needs": ["branch_index", "branch_foreign", "branch_news"],
                    },
                ],
            }
        )
        team_id = str(team["id"])

        idx_ev = {
            "evidence_id": "ev_idx_1",
            "step_id": "branch_index",
            "tool_name": "vn-index-levels-by-date",
            "catalog_id": "xno-financial-statements",
            "executed_at": "2026-04-20T00:30:00Z",
            "row_count": 1,
            "truncated": False,
            "payload_sha256": "sha256:" + ("1" * 64),
            "rows": [
                {
                    "index_code": "VNINDEX",
                    "trade_date": "2026-04-17",
                    "close": "1252.40",
                    "prior_close": "1240.00",
                    "change_pct": "1.00",
                    "total_val": "21500.50",
                    "unit": "points",
                    "liquidity_unit": "billion_vnd",
                }
            ],
        }
        fgn_ev = {
            "evidence_id": "ev_fgn_1",
            "step_id": "branch_foreign",
            "tool_name": "vn-latest-foreign-trading",
            "catalog_id": "xno-financial-statements",
            "executed_at": "2026-04-20T00:30:01Z",
            "row_count": 3,
            "truncated": False,
            "payload_sha256": "sha256:" + ("2" * 64),
            "rows": [
                {
                    "symbol": "FPT",
                    "trade_date": "2026-04-17",
                    "buy_val": "120.50",
                    "sell_val": "80.25",
                    "net_val": "40.25",
                    "unit": "billion_vnd",
                },
                {
                    "symbol": "VCB",
                    "trade_date": "2026-04-17",
                    "buy_val": "90.00",
                    "sell_val": "110.00",
                    "net_val": "-20.00",
                    "unit": "billion_vnd",
                },
                {
                    "symbol": "VNM",
                    "trade_date": "2026-04-17",
                    "buy_val": "65.10",
                    "sell_val": "45.00",
                    "net_val": "20.10",
                    "unit": "billion_vnd",
                },
            ],
        }
        claimed = {
            "vnindex": {
                "value": "1252.40",
                "prior": "1240.00",
                "change_pct": "1.00",
                "total_val": "21500.50",
            },
            "foreign_tickers": [
                {"symbol": "FPT", "buy_val": "120.50", "sell_val": "80.25", "net_val": "40.25"},
                {"symbol": "VCB", "buy_val": "90.00", "sell_val": "110.00", "net_val": "-20.00"},
                {"symbol": "VNM", "buy_val": "65.10", "sell_val": "45.00", "net_val": "20.10"},
            ],
            "total_foreign_net": "40.35",
        }
        external_send_attempts = 0
        call_counts = {"index": 0, "foreign": 0, "news": 0, "synth": 0}
        fail_foreign_once = {"flag": False}

        async def _mock_chat(agent_id: str, body: dict) -> dict:
            nonlocal external_send_attempts
            msg = str(body.get("message") or "")
            if agent_id == "big-brother":
                return {"response": json.dumps(claimed), "exit_code": 0}
            if agent_id == idx_agent and "Synthesize 14-indicator" in msg:
                call_counts["synth"] += 1
                return {"response": json.dumps(claimed), "exit_code": 0}
            if agent_id == idx_agent:
                call_counts["index"] += 1
                return {
                    "response": "VNINDEX=1252.40 (+1.00%), total_val=21500.50",
                    "exit_code": 0,
                    "evidence_records": [idx_ev],
                }
            if agent_id == fgn_agent:
                call_counts["foreign"] += 1
                if fail_foreign_once["flag"]:
                    return {"response": "⚠ Warning: temporary upstream hiccup", "exit_code": 0}
                return {
                    "response": "FPT +40.25, VCB -20.00, VNM +20.10",
                    "exit_code": 0,
                    "evidence_records": [fgn_ev],
                }
            if agent_id == nws_agent:
                call_counts["news"] += 1
                # Verify external send tools stay absent/blocked in draft test & gated runs.
                self.assertEqual(body.get("toolsets"), [])
                self.assertTrue(body.get("_deny_all_tools"))
                return {"response": "news_source_unconfigured", "exit_code": 0}
            return {"response": json.dumps(claimed), "exit_code": 0}

        trusted = TrustedRequestContext(
            subject="usr_nghiem",
            tenant_id="t_1",
            organization_id="org_1",
            control_execution_org="org_1",
        )
        grants = {
            "branch_index": {
                "catalog_id": "xno-financial-statements",
                "step_id": "branch_index",
                "grant": "mcp_wf_" + ("a" * 64),
                "allowed_tools": ["vn-index-levels-by-date"],
                "max_rows": 500,
                "expires_at": "2099-01-01T00:00:00Z",
            },
            "branch_foreign": {
                "catalog_id": "xno-financial-statements",
                "step_id": "branch_foreign",
                "grant": "mcp_wf_" + ("b" * 64),
                "allowed_tools": ["vn-latest-foreign-trading"],
                "max_rows": 500,
                "expires_at": "2099-01-01T00:00:00Z",
            },
        }

        with patch.object(self.service.agents, "chat", side_effect=_mock_chat):
            # 1) Full draft test run succeeds with zero external sends and deterministic 14-indicator check.
            started_test = await self.service.team_runs.start_test_run(
                team_id,
                {
                    "prompt": "Run draft briefing for 2026-04-17",
                    "execution_context": {
                        "organization_id": "org_1",
                        "workflow_id": team_id,
                        "workflow_version": 1,
                        "agent_snapshot_id": "snap_nghiem_1",
                        "target_session_date": "2026-04-17",
                        "step_mcp_grants": grants,
                    },
                },
                trusted_context=trusted,
            )
            test_run_id = str(started_test["test_run_id"])
            for _ in range(80):
                test_snap = self.service.team_runs.get_test_run(team_id, test_run_id)
                if test_snap["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(test_snap["status"], "completed", test_snap)
            self.assertEqual(external_send_attempts, 0)
            persisted = test_snap["briefing_validation"]
            self.assertEqual(persisted["status"], "blocked")
            self.assertEqual(persisted["indicator_count"], 14, persisted)
            self.assertEqual(
                [e["code"] for e in persisted["blocking_reasons"]], ["news_source_unconfigured"]
            )
            bundle = normalize_market_evidence(
                [idx_ev, fgn_ev],
                target_session_date="2026-04-17",
                authorized_tools=("vn-index-levels-by-date", "vn-latest-foreign-trading"),
            )
            report = validate_market_briefing(
                json.loads(test_snap["result"]["output_markdown"]),
                bundle,
            )
            self.assertEqual(report.status, "verified")
            self.assertEqual(report.indicator_count, 14)

            # 2) Official run fails on branch_foreign, then step retry runs ONLY branch_foreign + synthesize,
            # preserving completed valid sibling branches (branch_index, branch_news) without re-invoking them!
            call_counts = {"index": 0, "foreign": 0, "news": 0, "synth": 0}
            fail_foreign_once["flag"] = True
            started_run = await self.service.team_runs.start_run(
                team_id,
                {
                    "task": "Official morning run",
                    "execution_context": {
                        "organization_id": "org_1",
                        "workflow_id": team_id,
                        "workflow_version": 1,
                        "agent_snapshot_id": "snap_nghiem_1",
                        "target_session_date": "2026-04-17",
                        "result_review": "required",
                        "step_mcp_grants": grants,
                    },
                },
                trusted_context=trusted,
                _trusted_internal=True,
            )
            run_id = str(started_run["id"])
            for _ in range(80):
                rec1 = self.service.team_runs.get_run(team_id, run_id)
                # The terminal record can precede event persistence and worker cleanup.
                if (
                    rec1["status"] in {"completed", "failed", "cancelled"}
                    and run_id not in self.service.team_runs._active
                ):
                    break
                await asyncio.sleep(0.05)
            self.assertNotIn(run_id, self.service.team_runs._active)
            self.assertEqual(rec1["status"], "failed")
            self.assertEqual(call_counts, {"index": 1, "foreign": 1, "news": 1, "synth": 0})

            # Retry ONLY failed branch_foreign with preserve_valid_siblings=True.
            fail_foreign_once["flag"] = False
            call_counts = {"index": 0, "foreign": 0, "news": 0, "synth": 0}
            retried = await self.service.team_runs.retry_run(
                team_id,
                run_id,
                {
                    "step_ids": ["branch_foreign"],
                    "preserve_valid_siblings": True,
                    "execution_context": {
                        "attempt": 2,
                        "target_session_date": "2026-04-17",
                        "step_mcp_grants": {"branch_foreign": grants["branch_foreign"]},
                    },
                },
                trusted_context=trusted,
            )
            retry_id = str(retried["id"])
            for _ in range(80):
                rec2 = self.service.team_runs.get_run(team_id, retry_id)
                # The terminal record can precede event persistence and worker cleanup.
                if (
                    rec2["status"] in {"completed", "failed", "cancelled"}
                    and retry_id not in self.service.team_runs._active
                ):
                    break
                await asyncio.sleep(0.05)
            # A partial retry must not bypass validation or open a review ticket.
            self.assertNotIn(retry_id, self.service.team_runs._active)
            self.assertEqual(rec2["status"], "failed", rec2)
            self.assertEqual(rec2["briefing_validation"]["status"], "blocked")
            self.assertEqual(external_send_attempts, 0)
            # Only branch_foreign + synthesize executed; valid siblings preserved!
            self.assertEqual(call_counts, {"index": 0, "foreign": 1, "news": 0, "synth": 1})
            steps2 = {s["id"]: s for s in rec2["steps"]}
            self.assertEqual(steps2["branch_index"]["reused_from_attempt"], 1)
            self.assertEqual(steps2["branch_news"]["reused_from_attempt"], 1)
            # Prior attempt 1 record stays immutable as failed.
            self.assertEqual(self.service.team_runs.get_run(team_id, run_id)["status"], "failed")

            # Verify emitted timeline events include reused outcome + session_date + root_run_id.
            feed = self.service.team_runs.execution_events.list_events(
                run_id=retry_id, include_test=True
            )
            events = feed["events"]
            self.assertTrue(
                any(
                    e.get("step_id") == "branch_index" and e.get("outcome") == "reused"
                    for e in events
                )
            )
            self.assertTrue(
                any(
                    e.get("root_run_id") == run_id and e.get("session_date") == "2026-04-17"
                    for e in events
                )
            )
