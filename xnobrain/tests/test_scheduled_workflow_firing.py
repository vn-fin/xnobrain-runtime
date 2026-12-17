"""Focused tests for cross-service scheduled workflow firing via the frozen workflow engine."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

if importlib.util.find_spec("hermes_constants") is None:
    _hermes_constants_stub = types.ModuleType("hermes_constants")
    _hermes_constants_stub.get_hermes_home = lambda: Path(tempfile.gettempdir())  # type: ignore[attr-defined]
    _hermes_constants_stub.set_hermes_home_override = lambda _path: None  # type: ignore[attr-defined]
    _hermes_constants_stub.reset_hermes_home_override = lambda _token=None: None  # type: ignore[attr-defined]
    sys.modules["hermes_constants"] = _hermes_constants_stub

from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.integrations.kanban_schedules import (
    put_task_schedule,
    release_due_schedules,
)
from xnobrain.integrations.kanban_workflow_schedules import (
    deterministic_schedule_run_id,
    get_workflow_schedule_binding,
    get_workflow_schedule_occurrence,
    put_workflow_schedule_binding,
)
from xnobrain.models.workflow_execution import RUN_EVENT_SCHEMA_VERSION
from xnobrain.repositories import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.platform import PlatformService
from xnobrain.trusted_context import TrustedRequestContext


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}


class _SqliteKanbanModule:
    """Minimal in-memory SQLite fake for Hermes Kanban primitives."""

    def __init__(self):
        self.unblocked: list[str] = []

    @contextmanager
    def write_txn(self, db_conn, allow_nested=False):
        del allow_nested
        yield db_conn
        db_conn.commit()

    def get_task(self, db_conn, tid):
        row = db_conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        if row is None:
            return None
        return SimpleNamespace(**dict(row))

    def unblock_task(self, db_conn, tid):
        self.unblocked.append(str(tid))
        db_conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        return True


def _make_kanban_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, "
        "created_by TEXT, priority INTEGER, status TEXT)"
    )
    conn.execute(
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, "
        "kind TEXT, payload TEXT, created_at INTEGER)"
    )
    conn.commit()
    return conn


def _insert_scheduled_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    title: str = "Daily briefing",
    body: str = "Chạy quy trình theo lịch: Daily briefing (v3)\n[team:frozen-team-v3]",
    assignee: str = "worker-a",
) -> None:
    conn.execute(
        "INSERT INTO tasks (id, title, body, assignee, created_by, priority, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (task_id, title, body, assignee, "user", 1, "scheduled"),
    )
    conn.commit()


class ScheduledWorkflowFiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(
            os.environ,
            {
                "RUNTIME_CONTROL_URL": "",
                "RUNTIME_WORKSPACE_ID": "",
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "",
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.data_dir = root / "data"
        self.root_profile = root / "hermes-home"
        self.profiles_root = self.root_profile / "profiles"
        for path in (self.data_dir, self.root_profile, self.profiles_root):
            path.mkdir(parents=True, exist_ok=True)
        (self.root_profile / "config.yaml").write_text(
            yaml.safe_dump({"model": {"default": "mock-model"}}),
            encoding="utf-8",
        )
        self.repository = FileRepository(self.data_dir, self.profiles_root)
        self.config = GlobalConfigManager(root_profile=self.root_profile)
        self.agents = AgentManager(
            root_profile=self.root_profile,
            profiles_root=self.profiles_root,
            legacy_agents_root=root / "legacy-agents",
        )
        self.router = _FakeRouter()
        self.service = PlatformService(
            self.repository,
            self.agents,
            self.config,
            self.router,
            runtime=SimpleNamespace(),
        )
        # Create two worker profiles and a frozen multi-step workflow team.
        self.worker_a_id = self.service.create_agent({"display_name": "Worker A"})["id"]
        self.worker_b_id = self.service.create_agent({"display_name": "Worker B"})["id"]
        self.frozen_team_id = "frozen-team-v3"
        self.repository.put_team(
            {
                "id": self.frozen_team_id,
                "name": "Daily briefing",
                "orchestrator_id": self.worker_a_id,
                "enabled": True,
                "result_review": "required",
                "members": [
                    {"agent_id": self.worker_a_id, "role": "Researcher", "enabled": True},
                    {"agent_id": self.worker_b_id, "role": "Publisher", "enabled": True},
                ],
                "workflow": [
                    {
                        "id": "step_1",
                        "agent_id": self.worker_a_id,
                        "role": "Researcher",
                        "task": "Gather metrics",
                        "needs": [],
                    },
                    {
                        "id": "step_2",
                        "agent_id": self.worker_b_id,
                        "role": "Publisher",
                        "task": "Prepare external newsletter",
                        "needs": ["step_1"],
                        "toolsets": ["send_email"],
                    },
                ],
            }
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _valid_binding(self, *, result_review: str = "required") -> dict[str, object]:
        return {
            "organization_id": "org_acme",
            "org_id": "org_acme",
            "team_id": "team_sales",
            "workflow_id": "wf_daily_brief",
            "workflow_version": 3,
            "workflow_version_id": "wv_3",
            "workflow_name": "Daily briefing",
            "runtime_team_id": self.frozen_team_id,
            "delegator_user_id": "u_mai",
            "result_review": result_review,
            "org_result_review_required": True,
            "auto_complete_allowed": False,
            "approved_digest": "sha256:abc123",
            "trusted_control_org": "org_acme",
            "trusted_subject": "u_mai",
            "execution_context": {
                "org_id": "org_acme",
                "team_id": "team_sales",
                "delegator_user_id": "u_mai",
                "workflow_id": "wf_daily_brief",
                "workflow_version": 3,
                "workflow_version_id": "wv_3",
                "workflow_name": "Daily briefing",
                "runtime_team_id": self.frozen_team_id,
                "result_review": result_review,
                "org_result_review_required": True,
                "auto_complete_allowed": False,
                "approved_digest": "sha256:abc123",
                "external_actions": [
                    {
                        "action_id": "act_send_1",
                        "tool_name": "send_email",
                        "destination_digest": "sha256:dest_1",
                        "destination_summary": "team@acme.test",
                        "step_id": "step_2",
                    }
                ],
            },
        }

    async def test_interval_schedule_runs_frozen_workflow_once_with_no_single_agent_fallback(
        self,
    ) -> None:
        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-wf-1")
        fake_kb = _SqliteKanbanModule()
        single_agent_creates: list[dict[str, object]] = []
        inference_calls: list[dict[str, object]] = []
        external_sends: list[dict[str, object]] = []

        async def mock_chat_stage(record, room_turn, agent_id, request):
            del record, room_turn
            inference_calls.append(
                {
                    "agent_id": agent_id,
                    "toolsets": request.get("toolsets"),
                }
            )
            # Ensure external send toolsets are NEVER passed when review is required.
            if request.get("toolsets") and "send_email" in request["toolsets"]:
                external_sends.append({"agent_id": agent_id, "request": request})
            return {"response": f"mock output from {agent_id}", "exit_code": 0, "failed": False}

        def fail_if_single_agent_created(*args, **kwargs):
            single_agent_creates.append({"args": args, "kwargs": kwargs})
            raise AssertionError("Single-agent Kanban occurrence must never be created")

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch(
                "xnobrain.integrations.kanban_schedules.create_task",
                side_effect=fail_if_single_agent_created,
            ),
            patch.object(self.service.team_runs, "_chat_stage", side_effect=mock_chat_stage),
        ):
            put_workflow_schedule_binding(conn, "sched-wf-1", self._valid_binding())
            put_task_schedule(
                conn,
                "sched-wf-1",
                recurrence="interval",
                next_run_at=1_700_000_000,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )

            released = release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_010,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(len(released), 1)
            await self.service.scheduled_workflows.drain()

            # Re-firing the exact same (schedule_task_id, scheduled_for) must execute exactly once.
            self.service.on_kanban_schedule_fired(
                schedule_task_id="sched-wf-1",
                occurrence_task_id=released[0],
                recurrence="interval",
                scheduled_for=1_700_000_000,
                board="workflows",
                run_id=deterministic_schedule_run_id("sched-wf-1", 1_700_000_000),
                workflow_binding=get_workflow_schedule_binding(conn, "sched-wf-1"),
                task_title="Daily briefing",
            )
            await self.service.scheduled_workflows.drain()

            # Verify zero single-agent fallback or unblocking occurred.
            self.assertEqual(single_agent_creates, [])
            self.assertEqual(fake_kb.unblocked, [])
            self.assertEqual(external_sends, [])
            ready_rows = conn.execute("SELECT id FROM tasks WHERE status = 'ready'").fetchall()
            self.assertEqual(ready_rows, [])

            # Both frozen workflow steps executed via mock inference (plus coordinator/synthesis).
            agents_invoked = {call["agent_id"] for call in inference_calls}
            self.assertIn(self.worker_a_id, agents_invoked)
            self.assertIn(self.worker_b_id, agents_invoked)

            expected_run_id = deterministic_schedule_run_id("sched-wf-1", 1_700_000_000)
            occ = get_workflow_schedule_occurrence(conn, "sched-wf-1", 1_700_000_000)
            self.assertIsNotNone(occ)
            self.assertEqual(occ["run_id"], expected_run_id)

        conn.close()

        feed = self.service.team_runs.execution_events.list_events(run_id=expected_run_id)
        events = feed["events"]
        self.assertEqual(feed["schema_version"], RUN_EVENT_SCHEMA_VERSION)
        self.assertGreaterEqual(len(events), 4)

        sched_events = [ev for ev in events if ev["event_type"] == "schedule.fired"]
        self.assertEqual(len(sched_events), 1)
        sched_ev = sched_events[0]
        self.assertEqual(sched_ev["organization_id"], "org_acme")
        self.assertEqual(sched_ev["team_id"], "team_sales")
        self.assertEqual(sched_ev["run_kind"], "schedule")
        self.assertEqual(sched_ev["workflow_id"], "wf_daily_brief")
        self.assertEqual(sched_ev["workflow_version"], 3)
        self.assertEqual(sched_ev["workflow_name"], "Daily briefing")
        self.assertEqual(
            sched_ev["actor"],
            {"kind": "schedule", "user_id": None, "delegator_user_id": "u_mai"},
        )
        self.assertTrue(sched_ev["delivery_gate"]["required"])

        # Every event on this run shares root run_id, trusted identity, and monotonic revision.
        revisions = [(ev["attempt_no"], ev["source_revision"]) for ev in events]
        self.assertEqual(revisions, sorted(revisions))
        for ev in events:
            self.assertEqual(ev["run_id"], expected_run_id)
            self.assertEqual(ev["organization_id"], "org_acme")
            self.assertEqual(ev["actor"]["kind"], "schedule")
            self.assertIsNone(ev["actor"]["user_id"])
            self.assertEqual(ev["actor"]["delegator_user_id"], "u_mai")
            self.assertTrue(ev["delivery_gate"]["required"])

        # Pre-delivery gate blocked external sends and moved run to awaiting_review.
        event_types = [ev["event_type"] for ev in events]
        self.assertIn("delivery.blocked", event_types)
        self.assertIn("run.awaiting_review", event_types)
        awaiting = [ev for ev in events if ev["event_type"] == "run.awaiting_review"][-1]
        self.assertEqual(awaiting["status"], "awaiting_review")
        self.assertEqual(awaiting["delivery_gate"]["status"], "blocked")

    async def test_once_schedule_does_not_unblock_for_single_agent_worker(self) -> None:
        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-once-1")
        fake_kb = _SqliteKanbanModule()

        async def mock_chat_stage(record, room_turn, agent_id, request):
            del record, room_turn, request
            return {"response": f"once output from {agent_id}", "exit_code": 0, "failed": False}

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch.object(self.service.team_runs, "_chat_stage", side_effect=mock_chat_stage),
        ):
            put_workflow_schedule_binding(conn, "sched-once-1", self._valid_binding())
            put_task_schedule(
                conn,
                "sched-once-1",
                recurrence="once",
                next_run_at=1_700_000_000,
                interval_seconds=None,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )

            released = release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_010,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(len(released), 1)
            await self.service.scheduled_workflows.drain()

            # Must NOT unblock the task into ready for single-agent dispatch_once.
            self.assertEqual(fake_kb.unblocked, [])
            row = conn.execute("SELECT status FROM tasks WHERE id = 'sched-once-1'").fetchone()
            self.assertEqual(row["status"], "scheduled")
            sched = conn.execute(
                "SELECT enabled, next_run_at, occurrence_count "
                "FROM xnobrain_task_schedules WHERE task_id = 'sched-once-1'"
            ).fetchone()
            self.assertEqual(sched["enabled"], 0)
            self.assertIsNone(sched["next_run_at"])
            self.assertEqual(sched["occurrence_count"], 1)
        conn.close()

    async def test_missing_binding_fails_closed_with_no_anonymous_event_or_fallback(self) -> None:
        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-unbound-1")
        fake_kb = _SqliteKanbanModule()
        callback_calls: list[dict[str, object]] = []

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch(
                "xnobrain.integrations.kanban_schedules.create_task",
                side_effect=AssertionError("must never fall back to single-agent create_task"),
            ),
        ):
            put_task_schedule(
                conn,
                "sched-unbound-1",
                recurrence="interval",
                next_run_at=1_700_000_000,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            released = release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_010,
                on_schedule_fired=lambda **kw: callback_calls.append(kw),
            )
            self.assertEqual(released, [])
            self.assertEqual(callback_calls, [])
            self.assertEqual(fake_kb.unblocked, [])

            failed_events = conn.execute(
                "SELECT kind, payload FROM task_events "
                "WHERE task_id = 'sched-unbound-1' AND kind = 'schedule_failed'"
            ).fetchall()
            self.assertEqual(len(failed_events), 1)
            payload = json.loads(failed_events[0]["payload"])
            self.assertEqual(payload["error_code"], "workflow_schedule_binding_missing")
        conn.close()

        # Direct call to on_kanban_schedule_fired on workflows board without binding fails closed.
        with self.assertRaises(ServiceError) as ctx:
            self.service.on_kanban_schedule_fired(
                schedule_task_id="sched-unbound-1",
                occurrence_task_id="occ-1",
                recurrence="interval",
                scheduled_for=1_700_000_000,
                board="workflows",
                workflow_binding=None,
            )
        self.assertEqual(ctx.exception.code, "workflow_schedule_binding_missing")
        self.assertEqual(self.service.team_runs.execution_events.list_events()["events"], [])

    def test_create_task_binding_validation_requires_trusted_control_and_frozen_team(self) -> None:
        valid_body = {
            "title": "Daily briefing",
            "description": "Scheduled workflow",
            "status": "scheduled",
            "execution_context": {
                "org_id": "org_acme",
                "team_id": "team_sales",
                "delegator_user_id": "u_mai",
                "workflow_id": "wf_daily_brief",
                "workflow_version": 3,
                "workflow_version_id": "wv_3",
                "workflow_name": "Daily briefing",
                "runtime_team_id": self.frozen_team_id,
                "result_review": "required",
                "org_result_review_required": True,
            },
        }
        # Untrusted request (no control_execution_org) -> 403.
        with self.assertRaises(ServiceError) as untrusted_exc:
            self.service.scheduled_workflows.extract_create_task_binding(
                "workflows",
                valid_body,
                trusted_context=TrustedRequestContext(subject="u_mai"),
            )
        self.assertEqual(untrusted_exc.exception.status, 403)
        self.assertEqual(untrusted_exc.exception.code, "untrusted_execution_context")

        # Missing runtime_team_id -> 422 fail closed.
        missing_team_body = {
            **valid_body,
            "execution_context": {
                k: v for k, v in valid_body["execution_context"].items() if k != "runtime_team_id"
            },
        }
        with self.assertRaises(ServiceError) as missing_team_exc:
            self.service.scheduled_workflows.extract_create_task_binding(
                "workflows",
                missing_team_body,
                trusted_context=TrustedRequestContext(
                    subject="u_mai", control_execution_org="org_acme"
                ),
            )
        self.assertEqual(missing_team_exc.exception.status, 422)
        self.assertEqual(missing_team_exc.exception.code, "workflow_schedule_runtime_team_missing")

        # Valid signed Control context -> normalized binding ready for persistence.
        binding = self.service.scheduled_workflows.extract_create_task_binding(
            "workflows",
            valid_body,
            trusted_context=TrustedRequestContext(
                subject="u_mai", control_execution_org="org_acme"
            ),
        )
        self.assertIsNotNone(binding)
        self.assertEqual(binding["organization_id"], "org_acme")
        self.assertEqual(binding["delegator_user_id"], "u_mai")
        self.assertEqual(binding["runtime_team_id"], self.frozen_team_id)
        self.assertEqual(binding["result_review"], "required")
        self.assertTrue(binding["org_result_review_required"])

    async def test_missing_frozen_team_emits_run_failed_without_single_agent_fallback(
        self,
    ) -> None:
        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-missing-team")
        fake_kb = _SqliteKanbanModule()
        binding = self._valid_binding()
        binding["runtime_team_id"] = "frozen-team-deleted"
        binding["execution_context"] = {
            **binding["execution_context"],
            "runtime_team_id": "frozen-team-deleted",
        }

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch(
                "xnobrain.integrations.kanban_schedules.create_task",
                side_effect=AssertionError("must never fall back to single-agent create_task"),
            ),
        ):
            put_workflow_schedule_binding(conn, "sched-missing-team", binding)
            put_task_schedule(
                conn,
                "sched-missing-team",
                recurrence="interval",
                next_run_at=1_700_000_200,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            released = release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_210,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(len(released), 1)
            await self.service.scheduled_workflows.drain()
            self.assertEqual(fake_kb.unblocked, [])
        conn.close()

        expected_run_id = deterministic_schedule_run_id("sched-missing-team", 1_700_000_200)
        feed = self.service.team_runs.execution_events.list_events(run_id=expected_run_id)
        failed = [ev for ev in feed["events"] if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["status"], "failed")
        self.assertEqual(failed[0]["organization_id"], "org_acme")
        self.assertEqual(failed[0]["actor"]["delegator_user_id"], "u_mai")

    async def test_cross_thread_dispatcher_firing_runs_on_host_event_loop(self) -> None:
        self.service.event_loop = asyncio.get_running_loop()
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, "
            "created_by TEXT, priority INTEGER, status TEXT)"
        )
        conn.execute(
            "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, "
            "kind TEXT, payload TEXT, created_at INTEGER)"
        )
        _insert_scheduled_task(conn, "sched-thread-1")
        fake_kb = _SqliteKanbanModule()
        inference_agents: list[str] = []

        async def mock_chat_stage(record, room_turn, agent_id, request):
            del record, room_turn, request
            inference_agents.append(str(agent_id))
            return {"response": f"threaded mock from {agent_id}", "exit_code": 0, "failed": False}

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch.object(self.service.team_runs, "_chat_stage", side_effect=mock_chat_stage),
        ):
            put_workflow_schedule_binding(conn, "sched-thread-1", self._valid_binding())
            put_task_schedule(
                conn,
                "sched-thread-1",
                recurrence="interval",
                next_run_at=1_700_000_500,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            released = await asyncio.to_thread(
                release_due_schedules,
                conn,
                board="workflows",
                now=1_700_000_510,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(len(released), 1)
            expected_run_id = deterministic_schedule_run_id("sched-thread-1", 1_700_000_500)
            active = self.service.team_runs._active.get(expected_run_id)
            if active is not None and active.task is not None:
                await active.task
        conn.close()

        self.assertIn(self.worker_a_id, inference_agents)
        self.assertIn(self.worker_b_id, inference_agents)
        feed = self.service.team_runs.execution_events.list_events(run_id=expected_run_id)
        self.assertIn("run.awaiting_review", [ev["event_type"] for ev in feed["events"]])

    async def test_crash_after_claim_and_advance_before_enqueue_recovers_with_stable_ids(
        self,
    ) -> None:
        from xnobrain.integrations.kanban_workflow_schedules import (
            deterministic_schedule_occurrence_id,
            list_pending_workflow_schedule_occurrences,
        )
        from xnobrain.services.scheduled_workflow_execution import (
            ScheduledWorkflowExecutionService,
        )

        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-crash-1")
        fake_kb = _SqliteKanbanModule()
        inference_calls: list[str] = []
        external_sends: list[str] = []

        @contextmanager
        def _reuse_conn(_board: str):
            yield conn

        async def mock_chat_stage(record, room_turn, agent_id, request):
            del record, room_turn
            inference_calls.append(str(agent_id))
            if request.get("toolsets") and "send_email" in request["toolsets"]:
                external_sends.append(str(agent_id))
            return {
                "response": f"recovered output from {agent_id}",
                "exit_code": 0,
                "failed": False,
            }

        def crash_before_enqueue(**_kwargs):
            raise RuntimeError("simulated_crash_before_enqueue")

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch(
                "xnobrain.services.scheduled_workflow_execution.kanban_connection",
                side_effect=_reuse_conn,
            ),
            patch.object(self.service.team_runs, "_chat_stage", side_effect=mock_chat_stage),
        ):
            put_workflow_schedule_binding(conn, "sched-crash-1", self._valid_binding())
            put_task_schedule(
                conn,
                "sched-crash-1",
                recurrence="interval",
                next_run_at=1_700_000_000,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )

            # Tick 1 crashes right after claim + schedule advancement, before enqueue.
            with self.assertRaises(RuntimeError):
                release_due_schedules(
                    conn,
                    board="workflows",
                    now=1_700_000_010,
                    on_schedule_fired=crash_before_enqueue,
                )

            sched_row = conn.execute(
                "SELECT next_run_at, occurrence_count FROM xnobrain_task_schedules WHERE task_id = ?",
                ("sched-crash-1",),
            ).fetchone()
            self.assertEqual(sched_row["next_run_at"], 1_700_003_600)
            self.assertEqual(sched_row["occurrence_count"], 1)

            pending = list_pending_workflow_schedule_occurrences(conn)
            expected_occ_id = deterministic_schedule_occurrence_id("sched-crash-1", 1_700_000_000)
            expected_run_id = deterministic_schedule_run_id("sched-crash-1", 1_700_000_000)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["occurrence_id"], expected_occ_id)
            self.assertEqual(pending[0]["run_id"], expected_run_id)
            self.assertEqual(pending[0]["status"], "claimed")

            # Simulate restart with fresh ScheduledWorkflowExecutionService (empty _dispatched).
            self.service.scheduled_workflows = ScheduledWorkflowExecutionService(self.service)
            recovered = release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_020,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(recovered, [expected_occ_id])
            await self.service.scheduled_workflows.drain()

            occ = get_workflow_schedule_occurrence(conn, "sched-crash-1", 1_700_000_000)
            self.assertIsNotNone(occ)
            self.assertEqual(occ["status"], "dispatched")
            self.assertEqual(occ["occurrence_id"], expected_occ_id)
            self.assertEqual(occ["run_id"], expected_run_id)
            self.assertEqual(list_pending_workflow_schedule_occurrences(conn), [])
            self.assertEqual(external_sends, [])
            calls_after_recovery = len(inference_calls)
            self.assertGreaterEqual(calls_after_recovery, 2)

            # Subsequent tick must not re-fire or double-run.
            again = release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_030,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(again, [])
            await self.service.scheduled_workflows.drain()
            self.assertEqual(len(inference_calls), calls_after_recovery)

        conn.close()
        feed = self.service.team_runs.execution_events.list_events(run_id=expected_run_id)
        sched_events = [ev for ev in feed["events"] if ev["event_type"] == "schedule.fired"]
        self.assertEqual(len(sched_events), 1)
        self.assertIn("run.awaiting_review", [ev["event_type"] for ev in feed["events"]])

    async def test_crash_after_enqueue_before_status_update_does_not_double_run(self) -> None:
        from xnobrain.integrations.kanban_workflow_schedules import (
            update_workflow_schedule_occurrence,
        )
        from xnobrain.services.scheduled_workflow_execution import (
            ScheduledWorkflowExecutionService,
        )

        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-crash-2")
        fake_kb = _SqliteKanbanModule()
        start_run_calls = 0
        original_start_run = self.service.team_runs.start_run

        @contextmanager
        def _reuse_conn(_board: str):
            yield conn

        async def counting_start_run(*args, **kwargs):
            nonlocal start_run_calls
            start_run_calls += 1
            return await original_start_run(*args, **kwargs)

        async def mock_chat_stage(record, room_turn, agent_id, request):
            del record, room_turn, request
            return {"response": f"output from {agent_id}", "exit_code": 0, "failed": False}

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch(
                "xnobrain.services.scheduled_workflow_execution.kanban_connection",
                side_effect=_reuse_conn,
            ),
            patch.object(self.service.team_runs, "start_run", side_effect=counting_start_run),
            patch.object(self.service.team_runs, "_chat_stage", side_effect=mock_chat_stage),
        ):
            put_workflow_schedule_binding(conn, "sched-crash-2", self._valid_binding())
            put_task_schedule(
                conn,
                "sched-crash-2",
                recurrence="interval",
                next_run_at=1_700_000_000,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )

            released = release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_010,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(len(released), 1)
            await self.service.scheduled_workflows.drain()
            self.assertEqual(start_run_calls, 1)

            # Roll occurrence status back to 'claimed' to simulate crash after start_run
            # persisted the run but before occurrence status updated to 'dispatched'.
            update_workflow_schedule_occurrence(
                conn, "sched-crash-2", 1_700_000_000, status="claimed"
            )
            self.service.scheduled_workflows = ScheduledWorkflowExecutionService(self.service)

            release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_020,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            await self.service.scheduled_workflows.drain()

            # Must mark occurrence dispatched without invoking start_run a second time.
            self.assertEqual(start_run_calls, 1)
            occ = get_workflow_schedule_occurrence(conn, "sched-crash-2", 1_700_000_000)
            self.assertIsNotNone(occ)
            self.assertEqual(occ["status"], "dispatched")
        conn.close()

    async def test_kanban_archive_invalidates_claimed_occurrences_and_recovery_skips_archived_while_preserving_oneshot(
        self,
    ) -> None:
        import os

        from xnobrain.integrations.kanban_schedules import recover_claimed_workflow_schedules
        from xnobrain.integrations.kanban_workflow_schedules import (
            claim_workflow_schedule_occurrence,
            list_pending_workflow_schedule_occurrences,
        )
        from xnobrain.services.kanban import KanbanService

        del os
        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-arch-1")
        _insert_scheduled_task(conn, "sched-arch-2")
        _insert_scheduled_task(conn, "sched-once-1")

        class _ArchivableKanbanModule(_SqliteKanbanModule):
            def archive_task(self, db_conn, tid):
                cur = db_conn.execute(
                    "UPDATE tasks SET status = 'archived' WHERE id = ? AND status <> 'archived'",
                    (tid,),
                )
                db_conn.commit()
                return cur.rowcount == 1

            def list_comments(self, db_conn, tid):
                del db_conn, tid
                return []

            def list_dependencies(self, db_conn, tid):
                del db_conn, tid
                return []

            def list_runs(self, db_conn, tid):
                del db_conn, tid
                return []

        fake_kb = _ArchivableKanbanModule()
        fired_ids: list[str] = []

        @contextmanager
        def _reuse_conn(_board="workflows", **_kwargs):
            yield conn

        def record_fire(**kwargs):
            fired_ids.append(str(kwargs["schedule_task_id"]))

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch("xnobrain.services.kanban.kb_adapter.connection", side_effect=_reuse_conn),
            patch("xnobrain.services.kanban.kb_adapter.task_comments", return_value=[]),
            patch("xnobrain.services.kanban.delegated_tasks.binding", return_value=None),
            patch.object(KanbanService, "_board", return_value="workflows"),
            patch.object(KanbanService, "_ready", return_value=fake_kb),
            patch.object(
                KanbanService, "_task_dto", return_value={"id": "ok", "status": "archived"}
            ),
        ):
            for tid in ("sched-arch-1", "sched-arch-2", "sched-once-1"):
                put_workflow_schedule_binding(conn, tid, self._valid_binding())

            # 1) Active interval schedule with an outstanding claimed occurrence archived via KanbanService.archive_task.
            put_task_schedule(
                conn,
                "sched-arch-1",
                recurrence="interval",
                next_run_at=1_700_000_000,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            claim_workflow_schedule_occurrence(
                conn,
                "sched-arch-1",
                1_700_000_000,
                occurrence_id="wfocc_arch1",
                run_id="wfsched_arch1",
            )
            self.service.kanban.archive_task("workflows", "sched-arch-1")
            occ_arch1 = get_workflow_schedule_occurrence(conn, "sched-arch-1", 1_700_000_000)
            self.assertIsNotNone(occ_arch1)
            self.assertEqual(occ_arch1["status"], "cancelled")
            self.assertEqual(occ_arch1["error_code"], "workflow_schedule_archived")

            # 2) Task archived directly in DB (or crashed before invalidation) while occurrence is still 'claimed'.
            put_task_schedule(
                conn,
                "sched-arch-2",
                recurrence="interval",
                next_run_at=1_700_000_000,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            claim_workflow_schedule_occurrence(
                conn,
                "sched-arch-2",
                1_700_000_000,
                occurrence_id="wfocc_arch2",
                run_id="wfsched_arch2",
            )
            fake_kb.archive_task(conn, "sched-arch-2")

            # 3) Valid one-shot schedule that was claimed (setting enabled=0, next_run_at=NULL) before crash.
            put_task_schedule(
                conn,
                "sched-once-1",
                recurrence="once",
                next_run_at=1_700_000_000,
                interval_seconds=None,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            conn.execute(
                "UPDATE xnobrain_task_schedules SET enabled = 0, next_run_at = NULL WHERE task_id = ?",
                ("sched-once-1",),
            )
            conn.commit()
            claim_workflow_schedule_occurrence(
                conn,
                "sched-once-1",
                1_700_000_000,
                occurrence_id="wfocc_once1",
                run_id="wfsched_once1",
            )

            recovered = recover_claimed_workflow_schedules(
                conn,
                board="workflows",
                on_schedule_fired=record_fire,
            )
            # Only the valid one-shot occurrence is recovered; archived tasks are skipped and cancelled.
            self.assertEqual(recovered, ["wfocc_once1"])
            self.assertEqual(fired_ids, ["sched-once-1"])
            occ_arch2 = get_workflow_schedule_occurrence(conn, "sched-arch-2", 1_700_000_000)
            self.assertIsNotNone(occ_arch2)
            self.assertEqual(occ_arch2["status"], "cancelled")
            self.assertEqual(occ_arch2["error_code"], "workflow_schedule_archived")
            # Remaining pending list only has the recovered one-shot (callback did not mark dispatched).
            pending_ids = [
                item["schedule_task_id"]
                for item in list_pending_workflow_schedule_occurrences(conn)
            ]
            self.assertEqual(pending_ids, ["sched-once-1"])
        conn.close()

    async def test_prefire_authorization_fails_closed_on_superseded_and_tightened_policy_and_defers_transient(
        self,
    ) -> None:
        import os

        from xnobrain.services.scheduled_workflow_execution import (
            ScheduledWorkflowExecutionService,
            ScheduleFireDecision,
        )

        conn = _make_kanban_db()
        _insert_scheduled_task(conn, "sched-superseded")
        _insert_scheduled_task(conn, "sched-tightened")
        _insert_scheduled_task(conn, "sched-transient")
        _insert_scheduled_task(conn, "sched-misconfig")
        fake_kb = _SqliteKanbanModule()
        start_run_calls = 0

        @contextmanager
        def _reuse_conn(_board="workflows"):
            yield conn

        original_start_run = self.service.team_runs.start_run

        async def counting_start_run(*args, **kwargs):
            nonlocal start_run_calls
            start_run_calls += 1
            return await original_start_run(*args, **kwargs)

        async def mock_chat_stage(record, room_turn, agent_id, request):
            del record, room_turn, request
            return {"response": f"output from {agent_id}", "exit_code": 0, "failed": False}

        decisions: dict[str, ScheduleFireDecision] = {
            "sched-superseded": ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_rebind_pending",
                transient=False,
            ),
            "sched-tightened": ScheduleFireDecision(
                allowed=False,
                deny_code="org_result_review_policy_tightened",
                transient=False,
            ),
            "sched-transient": ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_unavailable",
                transient=True,
            ),
        }

        async def fake_verifier(*, schedule_task_id: str, binding: dict[str, object]):
            del binding
            return decisions[schedule_task_id]

        self.service.scheduled_workflows = ScheduledWorkflowExecutionService(
            self.service,
            schedule_fire_verifier=fake_verifier,
        )

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch(
                "xnobrain.services.scheduled_workflow_execution.kanban_connection",
                side_effect=_reuse_conn,
            ),
            patch.object(self.service.team_runs, "start_run", side_effect=counting_start_run),
            patch.object(self.service.team_runs, "_chat_stage", side_effect=mock_chat_stage),
        ):
            for tid in ("sched-superseded", "sched-tightened", "sched-transient"):
                binding = self._valid_binding(result_review="inherit")
                binding["org_result_review_required"] = False
                put_workflow_schedule_binding(conn, tid, binding)
                put_task_schedule(
                    conn,
                    tid,
                    recurrence="interval",
                    next_run_at=1_700_000_000,
                    interval_seconds=3600,
                    timezone_name="Asia/Ho_Chi_Minh",
                    allow_elapsed=True,
                )

            release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_010,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            await self.service.scheduled_workflows.drain()

            # None of the 3 denied/unavailable schedules may start a workflow run.
            self.assertEqual(start_run_calls, 0)

            occ_sup = get_workflow_schedule_occurrence(conn, "sched-superseded", 1_700_000_000)
            self.assertEqual(occ_sup["status"], "failed")
            self.assertEqual(occ_sup["error_code"], "workflow_schedule_rebind_pending")

            occ_tight = get_workflow_schedule_occurrence(conn, "sched-tightened", 1_700_000_000)
            self.assertEqual(occ_tight["status"], "failed")
            self.assertEqual(occ_tight["error_code"], "org_result_review_policy_tightened")

            # Transient verification outage stays 'claimed' so recovery retries once Control returns.
            occ_trans = get_workflow_schedule_occurrence(conn, "sched-transient", 1_700_000_000)
            self.assertEqual(occ_trans["status"], "claimed")

            # Once Control recovers and allows it, recovery fires the deferred occurrence exactly once.
            decisions["sched-transient"] = ScheduleFireDecision(allowed=True)
            release_due_schedules(
                conn,
                board="workflows",
                now=1_700_000_020,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            await self.service.scheduled_workflows.drain()
            self.assertEqual(start_run_calls, 1)
            occ_trans_after = get_workflow_schedule_occurrence(
                conn, "sched-transient", 1_700_000_000
            )
            self.assertEqual(occ_trans_after["status"], "dispatched")

            # Managed env with missing RUNTIME_CONTROL_URL fails closed without starting a run.
            self.service.scheduled_workflows = ScheduledWorkflowExecutionService(self.service)
            put_workflow_schedule_binding(conn, "sched-misconfig", self._valid_binding())
            put_task_schedule(
                conn,
                "sched-misconfig",
                recurrence="once",
                next_run_at=1_700_000_000,
                interval_seconds=None,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            with patch.dict(
                os.environ,
                {
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-managed",
                    "RUNTIME_WORKSPACE_ID": "ws-1",
                    "RUNTIME_CONTROL_URL": "",
                },
                clear=False,
            ):
                release_due_schedules(
                    conn,
                    board="workflows",
                    now=1_700_000_030,
                    on_schedule_fired=self.service.on_kanban_schedule_fired,
                )
                await self.service.scheduled_workflows.drain()
            self.assertEqual(start_run_calls, 1)
            occ_mis = get_workflow_schedule_occurrence(conn, "sched-misconfig", 1_700_000_000)
            self.assertEqual(occ_mis["status"], "failed")
            self.assertEqual(occ_mis["error_code"], "workflow_schedule_verification_unavailable")
        conn.close()

    async def test_schedule_uses_source_pair_and_reloads_rotation(self) -> None:
        from xnobrain.services.scheduled_workflow_execution import ControlWorkflowScheduleVerifier

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "identity.json"
            env = {
                "RUNTIME_CONTROL_URL": "http://control-api:3000",
                "RUNTIME_WORKLOAD_IDENTITY_FILE": str(path),
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "shared",
            }
            verifier = ControlWorkflowScheduleVerifier()
            with patch.dict(os.environ, env, clear=True), patch("httpx.AsyncClient.post") as post:
                post.return_value = SimpleNamespace(status_code=403)
                for token in ("first", "rotated"):
                    path.write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "workspace_id": "source-id",
                                "workload_id": "wid",
                                "user_id": "user",
                                "tenant_id": "tenant",
                                "token": token,
                            }
                        )
                    )
                    path.chmod(0o600)
                    await verifier.authorize_fire(
                        schedule_task_id="schedule",
                        binding=self._valid_binding(),
                        scheduled_for="2026-12-18T16:30:00+07:00",
                        run_id="run",
                    )
                    headers = post.call_args.kwargs["headers"]
                    self.assertEqual(headers["Authorization"], f"Bearer {token}")
                    self.assertEqual(headers["X-XNOBrain-Workspace-ID"], "source-id")
                self.assertEqual(post.await_count, 2)

    async def test_managed_env_missing_workspace_id_blocks_prefire_fail_closed(self) -> None:
        from xnobrain.services.scheduled_workflow_execution import ControlWorkflowScheduleVerifier

        with patch.dict(
            os.environ,
            {
                "RUNTIME_CONTROL_URL": "http://control-api:3000",
                "RUNTIME_WORKSPACE_ID": "",
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-managed",
                "RUNTIME_WORKLOAD_IDENTITY_FILE": "/missing-test-identity.json",
            },
            clear=False,
        ):
            verifier = ControlWorkflowScheduleVerifier()
            self.assertTrue(verifier.is_managed_env())
            decision = await verifier.authorize_fire(
                schedule_task_id="sched-no-ws",
                binding=self._valid_binding(),
                scheduled_for="2026-12-18T16:30:00+07:00",
                run_id="wfsched_no_ws",
            )
            self.assertFalse(decision.allowed)
            self.assertFalse(decision.transient)
            self.assertEqual(decision.deny_code, "workflow_schedule_verification_unavailable")

    async def test_recovery_fairness_101_occurrences_and_concurrent_cancel_cas(self) -> None:
        from xnobrain.integrations.kanban_schedules import recover_claimed_workflow_schedules
        from xnobrain.integrations.kanban_workflow_schedules import (
            claim_workflow_schedule_occurrence,
            invalidate_claimed_workflow_schedule_occurrences,
            update_workflow_schedule_occurrence,
        )

        conn = _make_kanban_db()
        kb = _SqliteKanbanModule()
        binding = self._valid_binding()
        for idx in range(101):
            tid = f"sched-fair-{idx:03d}"
            _insert_scheduled_task(conn, tid)
            put_workflow_schedule_binding(conn, tid, binding)
            claim_workflow_schedule_occurrence(
                conn,
                tid,
                1_700_000_000 + idx,
                occurrence_id=f"wfocc_fair_{idx:03d}",
                run_id=f"wfsched_fair_{idx:03d}",
            )
        # Ensure all 101 start with the exact same updated_at so ordering is deterministic.
        conn.execute("UPDATE xnobrain_workflow_schedule_occurrences SET updated_at = 1000")
        conn.commit()

        seen_sweep_1: list[str] = []
        seen_sweep_2: list[str] = []
        cancelled_target = "sched-fair-005"

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=kb),
        ):
            # Sweep 1 processes first 100 (all fail transiently -> remain claimed with newer updated_at).
            def on_fire_1(**kwargs):
                seen_sweep_1.append(str(kwargs["schedule_task_id"]))
                if kwargs["schedule_task_id"] == "sched-fair-004":
                    # Concurrently cancel sched-fair-005 before its CAS runs.
                    invalidate_claimed_workflow_schedule_occurrences(conn, cancelled_target)

            recover_claimed_workflow_schedules(
                conn,
                board="workflows",
                on_schedule_fired=on_fire_1,
                limit=100,
            )
            self.assertNotIn(cancelled_target, seen_sweep_1)
            self.assertNotIn("sched-fair-100", seen_sweep_1)
            occ_cancelled = get_workflow_schedule_occurrence(conn, cancelled_target, 1_700_000_005)
            self.assertEqual(occ_cancelled["status"], "cancelled")

            # Late callback must never overwrite cancelled status.
            updated_late = update_workflow_schedule_occurrence(
                conn, cancelled_target, 1_700_000_005, status="dispatched"
            )
            self.assertFalse(updated_late)
            self.assertEqual(
                get_workflow_schedule_occurrence(conn, cancelled_target, 1_700_000_005)["status"],
                "cancelled",
            )

            # Sweep 2 MUST pick up sched-fair-100 first (oldest updated_at = 1000)!
            def on_fire_2(**kwargs):
                seen_sweep_2.append(str(kwargs["schedule_task_id"]))

            recover_claimed_workflow_schedules(
                conn,
                board="workflows",
                on_schedule_fired=on_fire_2,
                limit=10,
            )
            self.assertIn("sched-fair-100", seen_sweep_2)
            self.assertEqual(seen_sweep_2[0], "sched-fair-100")
        conn.close()

    async def test_sqlite_busy_after_start_and_lookup_error_reconcile_without_double_run(
        self,
    ) -> None:
        from xnobrain.integrations.kanban_workflow_schedules import (
            claim_workflow_schedule_occurrence,
            deterministic_schedule_occurrence_id,
            deterministic_schedule_run_id,
        )
        from xnobrain.repositories.base import StoreError

        conn = _make_kanban_db()
        kb = _SqliteKanbanModule()
        _insert_scheduled_task(conn, "sched-busy-1")
        binding = self._valid_binding()
        put_workflow_schedule_binding(conn, "sched-busy-1", binding)
        sched_epoch = 1_700_000_500
        occ_id = deterministic_schedule_occurrence_id("sched-busy-1", sched_epoch)
        run_id = deterministic_schedule_run_id("sched-busy-1", sched_epoch)
        claim_workflow_schedule_occurrence(
            conn, "sched-busy-1", sched_epoch, occurrence_id=occ_id, run_id=run_id
        )

        start_calls = 0
        orig_start = self.service.team_runs.start_run

        async def fake_start_run(team_id, body, **kwargs):
            nonlocal start_calls
            start_calls += 1
            return await orig_start(team_id, body, **kwargs)

        async def fake_chat(_agent_id, _req):
            return {"response": "ok"}

        @contextmanager
        def fake_kanban_conn(_board):
            yield conn

        self.service.agents.chat = fake_chat  # type: ignore[method-assign]
        self.service.team_runs.start_run = fake_start_run  # type: ignore[method-assign]

        # 1. Fail status write (SQLite busy) right after start_run succeeds.
        orig_update = self.service.scheduled_workflows._record_occurrence_status
        fail_status_write = True

        def flaky_record_status(board, tid, epoch, *, status, error_code=None):
            if fail_status_write and status == "dispatched":
                return False
            return orig_update(board, tid, epoch, status=status, error_code=error_code)

        self.service.scheduled_workflows._record_occurrence_status = flaky_record_status  # type: ignore[method-assign]

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=kb),
            patch(
                "xnobrain.services.scheduled_workflow_execution.kanban_connection",
                fake_kanban_conn,
            ),
        ):
            self.service.on_kanban_schedule_fired(
                schedule_task_id="sched-busy-1",
                occurrence_task_id=occ_id,
                recurrence="once",
                scheduled_for=sched_epoch,
                board="workflows",
                run_id=run_id,
                workflow_binding=binding,
                task_title="Daily briefing",
            )
            await self.service.scheduled_workflows.drain()

            # start_run ran once; occurrence stayed claimed (NOT failed!); no false run.failed event!
            self.assertEqual(start_calls, 1)
            self.assertEqual(
                get_workflow_schedule_occurrence(conn, "sched-busy-1", sched_epoch)["status"],
                "claimed",
            )
            failed_events = [
                ev
                for ev in self.service.team_runs.execution_events.list_events(run_id=run_id)[
                    "events"
                ]
                if ev["event_type"] == "run.failed"
            ]
            self.assertEqual(failed_events, [])

            # 2. If durable store lookup fails transiently, defer without starting a second run.
            with patch.object(
                self.repository,
                "get_team_run",
                side_effect=StoreError("disk busy", status=503, code="store_busy"),
            ):
                self.service.on_kanban_schedule_fired(
                    schedule_task_id="sched-busy-1",
                    occurrence_task_id=occ_id,
                    recurrence="once",
                    scheduled_for=sched_epoch,
                    board="workflows",
                    run_id=run_id,
                    workflow_binding=binding,
                    task_title="Daily briefing",
                )
                await self.service.scheduled_workflows.drain()
            self.assertEqual(start_calls, 1)
            self.assertEqual(
                get_workflow_schedule_occurrence(conn, "sched-busy-1", sched_epoch)["status"],
                "claimed",
            )

            # 3. Once SQLite recovers, next sweep reconciles existing run to dispatched with NO second start_run!
            fail_status_write = False
            self.service.on_kanban_schedule_fired(
                schedule_task_id="sched-busy-1",
                occurrence_task_id=occ_id,
                recurrence="once",
                scheduled_for=sched_epoch,
                board="workflows",
                run_id=run_id,
                workflow_binding=binding,
                task_title="Daily briefing",
            )
            await self.service.scheduled_workflows.drain()
            self.assertEqual(start_calls, 1)
            self.assertEqual(
                get_workflow_schedule_occurrence(conn, "sched-busy-1", sched_epoch)["status"],
                "dispatched",
            )
        conn.close()

    async def test_concurrent_callbacks_and_bounded_completed_cache_protect_in_flight(
        self,
    ) -> None:
        from xnobrain.services.scheduled_workflow_execution import ScheduledWorkflowExecutionService

        now = [1000.0]
        svc = ScheduledWorkflowExecutionService(
            self.service,
            completed_cache_max_entries=16,
            completed_cache_ttl_seconds=3600.0,
            clock=lambda: now[0],
        )
        self.service.scheduled_workflows = svc
        binding = self._valid_binding()

        gate = asyncio.Event()
        start_calls: list[str] = []

        async def slow_start_run(team_id, body, **kwargs):
            rid = str(kwargs["run_id"])
            start_calls.append(rid)
            if rid == "wfsched_inflight_1":
                await gate.wait()
            rec = {"id": rid, "team_id": team_id, "status": "completed"}
            self.repository.put_team_run(rec)
            return rec

        self.service.team_runs.start_run = slow_start_run  # type: ignore[method-assign]

        # 1. Two concurrent callbacks for the same occurrence produce exactly ONE logical run.
        svc.fire_schedule(
            schedule_task_id="sched-conc",
            occurrence_task_id="wfocc_conc_1",
            recurrence="once",
            scheduled_for=1_700_001_000,
            board="workflows",
            run_id="wfsched_inflight_1",
            workflow_binding=binding,
            task_title="Inflight",
        )
        svc.fire_schedule(
            schedule_task_id="sched-conc",
            occurrence_task_id="wfocc_conc_1",
            recurrence="once",
            scheduled_for=1_700_001_000,
            board="workflows",
            run_id="wfsched_inflight_1",
            workflow_binding=binding,
            task_title="Inflight",
        )
        self.assertEqual(len(svc._in_flight), 1)

        # 2. Flood 50 completed occurrences (exceeding max_entries=16): cache stays bounded AND in-flight stays protected!
        for idx in range(50):
            svc.fire_schedule(
                schedule_task_id=f"sched-flood-{idx}",
                occurrence_task_id=f"wfocc_flood_{idx}",
                recurrence="once",
                scheduled_for=1_700_002_000 + idx,
                board="workflows",
                run_id=f"wfsched_flood_{idx}",
                workflow_binding=binding,
                task_title=f"Flood {idx}",
            )
            await asyncio.sleep(0)

        self.assertLessEqual(len(svc._dispatched), 16)
        self.assertEqual(len(svc._in_flight), 1)

        # Replay of an evicted completed occurrence reconciles via durable store without starting twice.
        before_replay = start_calls.count("wfsched_flood_0")
        svc.fire_schedule(
            schedule_task_id="sched-flood-0",
            occurrence_task_id="wfocc_flood_0",
            recurrence="once",
            scheduled_for=1_700_002_000,
            board="workflows",
            run_id="wfsched_flood_0",
            workflow_binding=binding,
            task_title="Flood 0",
        )
        await asyncio.sleep(0)
        self.assertEqual(start_calls.count("wfsched_flood_0"), before_replay)

        gate.set()
        await svc.drain()
        self.assertEqual(start_calls.count("wfsched_inflight_1"), 1)
        self.assertEqual(len(svc._in_flight), 0)
        self.assertLessEqual(len(svc._dispatched), 16)


class ScheduleResponseContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_scoped_success_authorizes_execution(self) -> None:
        import httpx

        from xnobrain.services.scheduled_workflow_execution import ControlWorkflowScheduleVerifier

        verifier = ControlWorkflowScheduleVerifier(
            base_url="http://control.test", workspace_id="ws", service_token="test"
        )
        binding = {
            "organization_id": "org",
            "workflow_id": "wf",
            "workflow_version": 2,
            "runtime_team_id": "team",
            "delegator_user_id": "user",
        }
        data = {
            "allowed": True,
            "workflow_id": "wf",
            "workflow_version": 2,
            "schedule_task_id": "task",
            "org_result_review_required": False,
        }
        valid = {"success": True, "data": data}
        with patch.object(httpx.AsyncClient, "post") as post:
            for when, run in (("", "run"), ("2026-12-11T08:00:00Z", "")):
                decision = await verifier.authorize_fire(
                    schedule_task_id="task", binding=binding, scheduled_for=when, run_id=run
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.deny_code, "workflow_schedule_binding_invalid")
            post.assert_not_called()
        cases = [
            (200, valid, True),
            (302, valid, False),
            (200, data, False),
            (200, {"data": data}, False),
            (200, {**valid, "success": "false"}, False),
            (200, {**valid, "ok": False}, False),
            (200, {**valid, "data": {**data, "workflow_id": "other"}}, False),
        ]
        for field in data:
            incomplete = data.copy()
            del incomplete[field]
            cases.append((200, {**valid, "data": incomplete}, False))
        for status, body, expected in cases:
            with (
                self.subTest(status=status, body=body),
                patch.object(
                    httpx.AsyncClient, "post", return_value=httpx.Response(status, json=body)
                ),
            ):
                result = await verifier.authorize_fire(
                    schedule_task_id="task",
                    binding=binding,
                    scheduled_for="2026-12-11T08:00:00Z",
                    run_id="run",
                )
                self.assertIs(result.allowed, expected)


if __name__ == "__main__":
    unittest.main()
