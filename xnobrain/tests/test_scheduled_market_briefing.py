"""Unit tests for scheduled market briefing pre-fire authorization, dedupe, and queue revocation (BA-01)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

if importlib.util.find_spec("hermes_constants") is None:
    _hc = types.ModuleType("hermes_constants")
    _hc.get_hermes_home = lambda: Path(tempfile.gettempdir())  # type: ignore[attr-defined]
    _hc.set_hermes_home_override = lambda _path: None  # type: ignore[attr-defined]
    _hc.reset_hermes_home_override = lambda _token=None: None  # type: ignore[attr-defined]
    sys.modules["hermes_constants"] = _hc

from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.repositories import FileRepository
from xnobrain.services.platform import PlatformService
from xnobrain.services.scheduled_workflow_execution import (
    ScheduledWorkflowExecutionService,
    ScheduleFireDecision,
)


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}


class ScheduledMarketBriefingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        root = base / "root"
        profiles = base / "profiles"
        root.mkdir(parents=True)
        profiles.mkdir(parents=True)
        (root / "config.yaml").write_text(
            yaml.safe_dump({"model": {"provider": "custom:xnobrain", "default": "auto"}}),
            encoding="utf-8",
        )
        data_dir = base / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        self.repository = FileRepository(data_dir, profiles)
        self.service = PlatformService(
            self.repository,
            AgentManager(
                root_profile=root,
                profiles_root=profiles,
                legacy_agents_root=base / "legacy",
            ),
            GlobalConfigManager(root_profile=root),
            _FakeRouter(),
            runtime=SimpleNamespace(),
        )
        worker_id = str(self.service.create_agent({"display_name": "Index Analyst"})["id"])
        self.team = self.service.create_team(
            {
                "name": "Scheduled Market Briefing",
                "orchestrator_id": worker_id,
                "coordinator_prompt": "",
                "result_review": "required",
                "members": [
                    {"agent_id": worker_id, "role": "Index Analyst", "allowed_tools": []},
                ],
                "workflow": [
                    {
                        "id": "branch_index",
                        "agent_id": worker_id,
                        "role": "Index Analyst",
                        "task": "Fetch VNINDEX",
                        "allowed_tools": [],
                    }
                ],
            }
        )
        self.binding = {
            "organization_id": "org_1",
            "org_id": "org_1",
            "trusted_control_org": "org_1",
            "team_id": "team_researcher",
            "workflow_id": "wfl_market_sched",
            "workflow_version": 1,
            "workflow_version_id": "wfv_1",
            "workflow_name": "Daily Morning Briefing",
            "runtime_team_id": str(self.team["id"]),
            "delegator_user_id": "usr_nghiem",
            "result_review": "required",
            "org_result_review_required": True,
            "auto_complete_allowed": False,
        }

    def tearDown(self) -> None:
        self.temporary.cleanup()

    async def test_trading_day_0730_injects_session_date_and_grants_and_dedupes(self) -> None:
        captured_calls: list[dict] = []

        async def _fake_start_run(team_id, body, run_id=None, **_kwargs):
            captured_calls.append({"team_id": team_id, "run_id": run_id, "body": dict(body)})
            return {"id": run_id, "team_id": team_id, "status": "completed"}

        def _verifier(*, schedule_task_id, binding):
            del schedule_task_id, binding
            return ScheduleFireDecision(
                allowed=True,
                org_result_review_required=True,
                target_session_date="2026-04-29",
                step_mcp_grants={
                    "branch_index": {
                        "catalog_id": "xno-financial-statements",
                        "step_id": "branch_index",
                        "grant": "mcp_wf_" + ("c" * 64),
                        "allowed_tools": ["vn-index-levels-by-date"],
                        "max_rows": 500,
                    }
                },
            )

        svc = ScheduledWorkflowExecutionService(self.service, schedule_fire_verifier=_verifier)
        with patch.object(self.service.team_runs, "start_run", side_effect=_fake_start_run):
            ev1 = svc.fire_schedule(
                schedule_task_id="kt_0730",
                occurrence_task_id="occ_1",
                recurrence="interval",
                scheduled_for="2026-05-04T00:30:00Z",  # 07:30 Asia/Ho_Chi_Minh after holidays
                board="__workflow_schedules__",
                workflow_binding=self.binding,
            )
            # Wait for scheduled async dispatch task
            for _ in range(40):
                if captured_calls:
                    break
                await asyncio.sleep(0.02)

            # Duplicate occurrence event for the same slot MUST dedupe to zero extra runs.
            ev2 = svc.fire_schedule(
                schedule_task_id="kt_0730",
                occurrence_task_id="occ_1",
                recurrence="interval",
                scheduled_for="2026-05-04T00:30:00Z",
                board="__workflow_schedules__",
                workflow_binding=self.binding,
            )
            await asyncio.sleep(0.05)

        self.assertEqual(ev1["event_id"], ev2["event_id"])
        self.assertEqual(len(captured_calls), 1)
        exec_ctx = captured_calls[0]["body"]["execution_context"]
        self.assertEqual(exec_ctx["target_session_date"], "2026-04-29")
        self.assertIn("branch_index", exec_ctx["step_mcp_grants"])

    async def test_holiday_and_revoked_queue_pre_fire_deny_zero_runs(self) -> None:
        captured_calls: list[dict] = []

        async def _fake_start_run(team_id, body, run_id=None, **_kwargs):
            captured_calls.append({"team_id": team_id, "run_id": run_id, "body": body})
            return {"id": run_id, "team_id": team_id, "status": "completed"}

        deny_state = {"code": "non_trading_day"}

        def _verifier(*, schedule_task_id, binding):
            del schedule_task_id, binding
            return ScheduleFireDecision(allowed=False, deny_code=deny_state["code"])

        svc = ScheduledWorkflowExecutionService(self.service, schedule_fire_verifier=_verifier)
        with patch.object(self.service.team_runs, "start_run", side_effect=_fake_start_run):
            svc.fire_schedule(
                schedule_task_id="kt_0730",
                occurrence_task_id="occ_holiday",
                recurrence="interval",
                scheduled_for="2026-04-30T00:30:00Z",
                board="__workflow_schedules__",
                workflow_binding=self.binding,
            )
            await asyncio.sleep(0.08)

        self.assertEqual(len(captured_calls), 0)

        # Queued re-authorization checks revoke/archive before dequeued run starts.
        deny_state["code"] = "workflow_archived"
        queued_decision = await svc.authorize_queued_run(
            schedule_task_id="kt_0730",
            binding=self.binding,
            scheduled_for="2026-05-04T00:30:00Z",
            run_id="wfsched_q1",
        )
        self.assertFalse(queued_decision.allowed)
        self.assertEqual(queued_decision.deny_code, "workflow_archived")


if __name__ == "__main__":
    unittest.main()
