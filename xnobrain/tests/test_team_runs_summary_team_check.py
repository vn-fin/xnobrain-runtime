"""Focused regression tests for TeamRunService.get_execution_summary team scoping."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from xnobrain.services.base import ServiceError
from xnobrain.services.team_runs import TeamRunService


class _FakeRepository:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir


class _FakePlatform:
    def __init__(self, team_ids: set[str]) -> None:
        self._team_ids = team_ids

    def get_team(self, team_id: str) -> dict[str, Any]:
        if team_id not in self._team_ids:
            raise ServiceError("team not found", status=404, code="team_not_found")
        return {"id": team_id, "name": team_id}


class TeamRunSummaryTeamCheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.platform = _FakePlatform({"rt_team_1", "rt_team_2"})
        self.service = TeamRunService(
            repository=_FakeRepository(Path(self._tmp.name)),
            agents=None,
            platform=self.platform,
        )
        self.events = self.service.execution_events
        self.trusted_ctx = SimpleNamespace(
            subject="u_mai",
            control_execution_org="org_1",
        )
        self.events.register_run(
            run_id="run_child_2",
            team_id="rt_team_1",
            context={
                "organization_id": "org_1",
                "team_id": "org_team_sales",
                "workflow_id": "wf_1",
                "workflow_version": 1,
                "parent_run_id": "run_root_1",
                "attempt": 2,
                "attempt_id": "att_2",
                "run_kind": "retry",
            },
            workflow_steps=[],
        )

    async def test_delivery_and_reconciliation_require_same_frozen_team(self):
        for team in ("rt_team_2", "rt_team_1"):
            args = (team, "run_child_2", {})
            with self.assertRaises(ServiceError) as delivery:
                await self.service.execute_approved_delivery(
                    *args, trusted_context=self.trusted_ctx
                )
            if team == "rt_team_1":
                self.assertEqual(delivery.exception.code, "delivery_executor_unavailable")
                continue
            self.assertEqual(delivery.exception.code, "run_not_found")
            with self.assertRaises(ServiceError) as reconcile:
                self.service.reconcile_delivery(*args, trusted_context=self.trusted_ctx)
            self.assertEqual(reconcile.exception.code, "run_not_found")

    def test_get_execution_summary_requires_matching_runtime_team(self) -> None:
        summary = self.service.get_execution_summary(
            "rt_team_1",
            "run_child_2",
            trusted_context=self.trusted_ctx,
        )
        self.assertEqual(summary["run_id"], "run_child_2")
        self.assertEqual(summary["runtime_team_id"], "rt_team_1")

        with self.assertRaises(ServiceError) as ctx:
            self.service.get_execution_summary(
                "rt_team_2",
                "run_child_2",
                trusted_context=self.trusted_ctx,
            )
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(ctx.exception.code, "run_not_found")


if __name__ == "__main__":
    unittest.main()
