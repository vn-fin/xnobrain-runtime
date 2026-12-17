"""Focused recovery tests for Contract 03 re-review #7 and #8."""

from __future__ import annotations

import asyncio
import http.server
import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import yaml

if importlib.util.find_spec("hermes_constants") is None:
    _hermes_constants_stub = types.ModuleType("hermes_constants")
    _hermes_constants_stub.get_hermes_home = lambda: Path(tempfile.gettempdir())  # type: ignore[attr-defined]
    _hermes_constants_stub.set_hermes_home_override = lambda _path: None  # type: ignore[attr-defined]
    _hermes_constants_stub.reset_hermes_home_override = lambda _token=None: None  # type: ignore[attr-defined]
    sys.modules["hermes_constants"] = _hermes_constants_stub

from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.integrations.kanban_schedules import (
    put_task_schedule as real_put_task_schedule,
)
from xnobrain.integrations.kanban_schedules import (
    release_due_schedules,
    task_schedule,
)
from xnobrain.integrations.kanban_workflow_schedules import (
    get_workflow_schedule_binding,
    is_workflow_schedule_task,
)
from xnobrain.integrations.project_document_access import ControlProjectDocumentClient
from xnobrain.integrations.workflow_r3_adapter import WorkflowR3DocumentAdapter
from xnobrain.models.project_documents import ExecutionTrigger, ProjectDocumentContext
from xnobrain.repositories import FileRepository
from xnobrain.services.conversation_runs import ConversationRunService
from xnobrain.services.platform import PlatformService
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.services.team_runs import TeamRunService
from xnobrain.trusted_context import TrustedRequestContext


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}


class _TerminalizeRecorderServer:
    """Loopback Control stub returning scripted HTTP statuses for /executions/terminalize."""

    def __init__(self, scripted_statuses: list[int]) -> None:
        self.scripted_statuses = list(scripted_statuses)
        self.requests: list[dict[str, object]] = []
        self._lock = threading.Lock()
        recorder = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                with recorder._lock:
                    recorder.requests.append({"path": self.path, "payload": payload})
                    status = (
                        recorder.scripted_statuses.pop(0) if recorder.scripted_statuses else 200
                    )
                if status == 200:
                    body = json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "terminalized": True,
                                "binding_id": payload.get("binding_id"),
                                "run_id": payload.get("run_id"),
                                "attempt": payload.get("attempt"),
                            },
                        }
                    ).encode("utf-8")
                else:
                    body = json.dumps({"status": "error"}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _TerminalizeRecorderServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class DurableChildBindingAndTerminalizeRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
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
        self.agents = AgentManager(
            root_profile=self.root_profile,
            profiles_root=self.profiles_root,
            legacy_agents_root=root / "legacy-agents",
        )
        self.agent_id = "agent-one"
        (self.profiles_root / self.agent_id).mkdir(parents=True, exist_ok=True)
        (self.profiles_root / self.agent_id / "config.yaml").write_text(
            yaml.safe_dump({"model": {"default": "mock-model"}}),
            encoding="utf-8",
        )
        self.team = {
            "id": "team_wf_r3",
            "name": "R3 Recovery Team",
            "orchestrator_id": self.agent_id,
            "enabled": True,
            "members": [{"agent_id": self.agent_id, "role": "Lead", "enabled": True}],
            "workflow": [{"id": "step_1", "agent_id": self.agent_id, "task": "Draft"}],
        }
        self.repository.put_team(self.team)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_team_and_admission(
        self, r3_adapter: Any
    ) -> tuple[TeamRunService, RunAdmissionService]:
        conv_runs = ConversationRunService(self.repository, self.agents)
        platform = SimpleNamespace(
            conversation_runs=conv_runs,
            repository=self.repository,
            agents=self.agents,
            get_team=lambda tid: self.repository.get_team(tid),
            runtime_updates=SimpleNamespace(require_dispatch=lambda: None),
        )
        client = Mock()
        offer = {"id": "adm_r3_1", "state": "offered", "nonce": "n1"}
        client.register = AsyncMock(return_value=offer)
        client.observe = AsyncMock(return_value=offer)
        client.claim = AsyncMock(return_value={**offer, "state": "starting"})
        client.receipt = AsyncMock(return_value={})
        capacity = RunAdmissionService(platform, client)
        platform.run_admission = capacity
        teams = TeamRunService(
            self.repository,
            self.agents,
            platform,
            r3_adapter=r3_adapter,
        )
        teams._require_execution_budgets = AsyncMock()
        platform.team_runs = teams
        return teams, capacity

    def _execution_context(self, *, binding_id: str = "bind_parent_sched_1") -> dict[str, object]:
        return {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_sales",
            "actor_id": None,
            "actor_kind": "schedule",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_daily",
            "workflow_version": 3,
            "workflow_name": "Daily briefing",
            "project_id": "prj_alpha",
            "binding_id": binding_id,
            "delegation_id": binding_id,
            "document_access_context": {
                "organization_id": "org_acme",
                "project_id": "prj_alpha",
                "binding_id": binding_id,
                "delegation_id": binding_id,
            },
            "result_review": "required",
            "org_result_review_required": True,
            "run_kind": "schedule",
            "trigger": "schedule",
            "attempt": 1,
        }

    async def test_acknowledged_child_binding_persists_for_queued_restart_and_interrupted_recovery(
        self,
    ) -> None:
        child_binding_id = "bind_child_occ_99"
        r3_adapter = WorkflowR3DocumentAdapter()
        r3_adapter.activate_execution = AsyncMock(
            side_effect=lambda ctx, **_kw: ctx.model_copy(
                update={"binding_id": child_binding_id, "delegation_id": child_binding_id}
            )
        )
        r3_adapter.terminalize_execution = AsyncMock()

        teams, capacity = self._build_team_and_admission(r3_adapter)
        exec_ctx = self._execution_context(binding_id="bind_parent_sched_1")
        run_id = "tr_child_bind_restart"
        record = {
            "id": run_id,
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "pending",
            "mode": "async",
            "revision": 0,
            "created_at": "2026-12-14T00:00:00Z",
            "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "pending"}],
        }
        capacity.enqueue_team(
            record,
            self.team,
            self.team["workflow"],
            execution_context=exec_ctx,
        )
        capacity.store.update(run_id, "running", {"id": "adm_r3_1", "state": "running"})
        teams.execution_events.register_run(
            run_id=run_id,
            team_id=self.team["id"],
            context=exec_ctx,
            workflow_steps=self.team["workflow"],
        )
        teams._run_contexts[run_id] = dict(exec_ctx)

        class SimulatedCrash(BaseException):
            pass

        async def _simulate_crash_after_start(_record, _team, _workflow):
            raise SimulatedCrash("simulated_hard_crash")

        teams._execute_workflow = _simulate_crash_after_start  # type: ignore[method-assign]
        with self.assertRaises(SimulatedCrash):
            await teams._drive(record, self.team, self.team["workflow"])

        # Child binding must be durably persisted in run state, team run record, and admission row.
        persisted_state = teams.execution_events.get_run_state(run_id)
        assert persisted_state is not None
        self.assertEqual(persisted_state["binding_id"], child_binding_id)
        self.assertEqual(persisted_state["delegation_id"], child_binding_id)
        self.assertEqual(persisted_state["document_access_context"]["binding_id"], child_binding_id)
        persisted_record = self.repository.get_team_run(self.team["id"], run_id)
        self.assertEqual(persisted_record.get("binding_id"), child_binding_id)
        pending_row = capacity.store.pending()[0]
        self.assertEqual(
            pending_row["payload"]["execution_context"]["binding_id"], child_binding_id
        )

        # Simulate process restart: clear all in-memory state and run existing queue recovery.
        teams._run_contexts.clear()
        teams._active.clear()
        r3_adapter.terminalize_execution.reset_mock()

        await capacity._tick_team(pending_row, teams=teams)

        r3_adapter.terminalize_execution.assert_awaited_once()
        (term_ctx,), kwargs = r3_adapter.terminalize_execution.await_args
        self.assertEqual(term_ctx.binding_id, child_binding_id)
        self.assertEqual(kwargs["status"], "failed")

    async def test_finalize_after_restart_uses_persisted_child_binding_for_cancellation(
        self,
    ) -> None:
        child_binding_id = "bind_child_cancel_42"
        r3_adapter = WorkflowR3DocumentAdapter()
        r3_adapter.terminalize_execution = AsyncMock()
        teams, _capacity = self._build_team_and_admission(r3_adapter)

        run_id = "tr_child_bind_cancel"
        exec_ctx = self._execution_context(binding_id="bind_parent_cancel_1")
        record = {
            "id": run_id,
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "running",
            "mode": "async",
            "revision": 1,
            "created_at": "2026-12-14T00:00:00Z",
            "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "running"}],
        }
        self.repository.put_team_run(record)
        teams.execution_events.register_run(
            run_id=run_id,
            team_id=self.team["id"],
            context=exec_ctx,
            workflow_steps=self.team["workflow"],
        )
        teams._persist_acknowledged_binding(record, dict(exec_ctx), child_binding_id)

        # Simulate restart before cancellation finalization.
        teams._run_contexts.clear()
        await teams._finalize(record, "cancelled", error="cancelled")

        r3_adapter.terminalize_execution.assert_awaited_once()
        (term_ctx,), kwargs = r3_adapter.terminalize_execution.await_args
        self.assertEqual(term_ctx.binding_id, child_binding_id)
        self.assertEqual(kwargs["status"], "cancelled")

    async def test_terminalize_http_error_retries_durably_and_idempotently_across_restart(
        self,
    ) -> None:
        ctx = ProjectDocumentContext(
            organization_id="org_acme",
            project_id="prj_alpha",
            actor_user_id=None,
            delegator_user_id="u_mai",
            agent_id=self.agent_id,
            trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
            run_id="tr_retry_restart_1",
            step_id="finalize",
            attempt=1,
            session_id="sess_1",
            binding_id="bind_child_retry_7",
            delegation_id="bind_child_retry_7",
        )
        now = [1000.0]
        with _TerminalizeRecorderServer([503, 502, 200]) as server:
            client1 = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_secret_1",
                data_dir=self.data_dir,
                terminalize_retry_delay_seconds=60.0,
                clock=lambda: now[0],
            )
            ok = await client1.terminalize_execution(ctx, status="failed")
            self.assertFalse(ok)
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(server.requests[0]["payload"]["binding_id"], "bind_child_retry_7")
            self.assertEqual(len(client1.pending_terminalizations()), 1)

            # Simulate restart by cancelling background task and constructing a fresh client.
            if client1._terminalize_retry_task is not None:
                client1._terminalize_retry_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await client1._terminalize_retry_task

            now[0] += 10.0
            client2 = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_secret_1",
                data_dir=self.data_dir,
                terminalize_retry_delay_seconds=60.0,
                clock=lambda: now[0],
            )
            # First replay hits 502 -> stays durably queued.
            self.assertEqual(await client2.flush_pending_terminalizations(), 0)
            self.assertEqual(len(client2.pending_terminalizations()), 1)
            self.assertEqual(client2.pending_terminalizations()[0]["attempts"], 2)

            # Advance clock past backoff so idle startup replay drains immediately.
            now[0] += 30.0
            replay = client2.resume_terminalizations()
            self.assertIsNotNone(replay)
            await asyncio.wait_for(replay, timeout=2.0)
            self.assertEqual(client2.pending_terminalizations(), [])
            self.assertEqual(len(server.requests), 3)

            # Subsequent replay is idempotent (no duplicate HTTP calls).
            self.assertEqual(await client2.flush_pending_terminalizations(), 0)
            self.assertEqual(len(server.requests), 3)

    async def test_terminalize_background_retry_drains_after_transient_http_500(self) -> None:
        ctx = ProjectDocumentContext(
            organization_id="org_acme",
            project_id="prj_alpha",
            actor_user_id="u_mai",
            delegator_user_id="u_mai",
            agent_id=self.agent_id,
            trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
            run_id="tr_bg_retry_1",
            step_id="finalize",
            attempt=1,
            session_id="sess_bg",
            binding_id="bind_child_bg_1",
            delegation_id="bind_child_bg_1",
        )
        with _TerminalizeRecorderServer([500, 200]) as server:
            client = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_secret_1",
                data_dir=self.data_dir,
                terminalize_retry_delay_seconds=0.05,
            )
            ok = await client.terminalize_execution(ctx, status="completed")
            self.assertFalse(ok)
            self.assertIsNotNone(client._terminalize_retry_task)
            assert client._terminalize_retry_task is not None
            await asyncio.wait_for(client._terminalize_retry_task, timeout=2.0)
            self.assertEqual(client.pending_terminalizations(), [])
            self.assertEqual(len(server.requests), 2)
            self.assertEqual(server.requests[1]["payload"]["binding_id"], "bind_child_bg_1")


class _StrictKanbanModule:
    """In-memory Kanban module enforcing Hermes' schedule_task status rules."""

    def __init__(self) -> None:
        self._seq = 0
        self.status_history: list[str] = []

    @contextmanager
    def write_txn(self, db_conn: sqlite3.Connection, allow_nested: bool = False):
        del allow_nested
        yield db_conn
        db_conn.commit()

    def get_task(self, db_conn: sqlite3.Connection, tid: str):
        row = db_conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        return SimpleNamespace(**dict(row)) if row is not None else None

    def schedule_task(self, db_conn: sqlite3.Connection, tid: str, *, reason: str = "") -> bool:
        del reason
        with self.write_txn(db_conn):
            changed = db_conn.execute(
                "UPDATE tasks SET status = 'scheduled' "
                "WHERE id = ? AND status IN ('todo', 'ready', 'running', 'blocked')",
                (tid,),
            )
            if changed.rowcount == 1:
                self.status_history.append("scheduled")
                return True
            return False

    def unblock_task(self, db_conn: sqlite3.Connection, tid: str) -> bool:
        db_conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        self.status_history.append("ready")
        return True


def _make_kanban_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks ("
        "id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, created_by TEXT, "
        "priority INTEGER, status TEXT, workspace_kind TEXT, workspace_path TEXT, "
        "skills TEXT, model_override TEXT, provider_override TEXT, goal_mode INTEGER, "
        "current_run_id INTEGER, created_at INTEGER, updated_at INTEGER, "
        "started_at INTEGER, completed_at INTEGER, result TEXT, last_failure_error TEXT, "
        "block_kind TEXT, worker_pid INTEGER, last_heartbeat_at INTEGER)"
    )
    conn.execute(
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, "
        "kind TEXT, payload TEXT, created_at INTEGER)"
    )
    conn.commit()
    return conn


class FrozenScheduleAtomicPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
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
        self.service = PlatformService(
            self.repository,
            self.agents,
            self.config,
            _FakeRouter(),
            runtime=SimpleNamespace(),
        )
        self.worker_id = self.service.create_agent({"display_name": "Worker"})["id"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _schedule_body(self, *, recurrence: str) -> dict[str, object]:
        future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        schedule: dict[str, object] = {
            "recurrence": recurrence,
            "scheduled_at": future_iso,
            "timezone": "Etc/UTC",
        }
        if recurrence == "interval":
            schedule["interval_minutes"] = 60
        return {
            "title": "Frozen workflow schedule",
            "description": "Run daily briefing",
            "status": "scheduled",
            "assignee": self.worker_id,
            "schedule": schedule,
            "execution_context": {
                "org_id": "org_acme",
                "team_id": "team_sales",
                "workflow_id": "wf_daily",
                "workflow_version": 3,
                "workflow_name": "Daily briefing",
                "runtime_team_id": "frozen-team-v3",
                "delegator_user_id": "u_mai",
                "result_review": "required",
                "org_result_review_required": True,
                "auto_complete_allowed": False,
                "approved_digest": "sha256:abc123",
            },
        }

    def _patch_kanban_runtime(self, conn: sqlite3.Connection, fake_kb: _StrictKanbanModule):
        @contextmanager
        def _fake_connection(_board: str):
            yield conn

        def _fake_create_task(db_conn: sqlite3.Connection, **kwargs: object) -> str:
            fake_kb._seq += 1
            tid = f"task_{fake_kb._seq}"
            initial = "triage" if kwargs.get("triage") else "ready"
            fake_kb.status_history.append(initial)
            db_conn.execute(
                "INSERT INTO tasks (id, title, body, assignee, created_by, priority, status, "
                "workspace_kind, goal_mode, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1700000000, 1700000000)",
                (
                    tid,
                    str(kwargs.get("title") or ""),
                    str(kwargs.get("body") or ""),
                    kwargs.get("assignee"),
                    str(kwargs.get("created_by") or "user"),
                    int(kwargs.get("priority") or 1),
                    initial,
                    str(kwargs.get("workspace_kind") or "scratch"),
                    0,
                ),
            )
            db_conn.commit()
            return tid

        return (
            patch("xnobrain.integrations.kanban._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_tasks._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workflow_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban.board_slug", side_effect=lambda s: str(s)),
            patch("xnobrain.integrations.kanban.connection", side_effect=_fake_connection),
            patch("xnobrain.integrations.kanban.create_task", side_effect=_fake_create_task),
            patch("xnobrain.integrations.kanban.task_dependencies", return_value=[]),
            patch("xnobrain.integrations.kanban.task_children", return_value=[]),
            patch("xnobrain.integrations.kanban.task_comments", return_value=[]),
            patch("xnobrain.integrations.kanban.task_attachments", return_value=[]),
            patch("xnobrain.integrations.kanban.task_runs", return_value=[]),
            patch("xnobrain.integrations.kanban_delegation.binding", return_value=None),
        )

    def test_one_shot_and_interval_frozen_schedules_bind_before_schedule_activation(self) -> None:
        trusted = TrustedRequestContext(subject="u_mai", control_execution_org="org_acme")
        for board, recurrence in (("default", "once"), ("workflows", "interval")):
            with self.subTest(board=board, recurrence=recurrence):
                conn = _make_kanban_conn()
                fake_kb = _StrictKanbanModule()
                observed: dict[str, object] = {}

                def _checked_put_schedule(
                    db_conn, task_id, *, observed=observed, board=board, **kwargs
                ):
                    # At the exact instant put_task_schedule is invoked, the workflow binding
                    # MUST already be durably stored and no enabled schedule row may exist yet.
                    observed["binding_present_before_enable"] = (
                        get_workflow_schedule_binding(db_conn, task_id) is not None
                    )
                    observed["is_workflow_before_enable"] = is_workflow_schedule_task(
                        db_conn, task_id, board=board
                    )
                    observed["schedule_before_enable"] = task_schedule(db_conn, task_id)
                    return real_put_task_schedule(db_conn, task_id, **kwargs)

                patches = self._patch_kanban_runtime(conn, fake_kb)
                with (
                    patches[0],
                    patches[1],
                    patches[2],
                    patches[3],
                    patches[4],
                    patches[5],
                    patches[6],
                    patches[7],
                    patches[8],
                    patches[9],
                    patches[10],
                    patches[11],
                    patches[12],
                    patches[13],
                    patch(
                        "xnobrain.integrations.kanban.put_task_schedule",
                        side_effect=_checked_put_schedule,
                    ),
                ):
                    created = self.service.kanban.create_task(
                        board,
                        self._schedule_body(recurrence=recurrence),
                        trusted_context=trusted,
                    )

                self.assertTrue(observed.get("binding_present_before_enable"))
                self.assertTrue(observed.get("is_workflow_before_enable"))
                self.assertIsNone(observed.get("schedule_before_enable"))
                # Task must never have entered 'ready' during creation.
                self.assertNotIn("ready", fake_kb.status_history)
                self.assertEqual(created["status"], "scheduled")
                self.assertTrue(created["schedule"]["enabled"])
                self.assertEqual(created["schedule"]["recurrence"], recurrence)

    def test_failed_binding_persistence_never_enables_one_shot_schedule(self) -> None:
        trusted = TrustedRequestContext(subject="u_mai", control_execution_org="org_acme")
        conn = _make_kanban_conn()
        fake_kb = _StrictKanbanModule()
        patches = self._patch_kanban_runtime(conn, fake_kb)
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patches[4],
            patches[5],
            patches[6],
            patches[7],
            patches[8],
            patches[9],
            patches[10],
            patches[11],
            patches[12],
            patches[13],
            patch(
                "xnobrain.integrations.kanban_workflow_schedules.put_workflow_schedule_binding",
                side_effect=RuntimeError("simulated_binding_write_failure"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated_binding_write_failure"):
                self.service.kanban.create_task(
                    "default",
                    self._schedule_body(recurrence="once"),
                    trusted_context=trusted,
                )

            # Task stayed in triage (never ready, never scheduled) and no schedule row was enabled.
            row = conn.execute("SELECT id, status FROM tasks").fetchone()
            assert row is not None
            self.assertEqual(row["status"], "triage")
            self.assertIsNone(task_schedule(conn, row["id"]))
            self.assertNotIn("ready", fake_kb.status_history)

            # Even if due schedule release ticks immediately, nothing fires or unblocks.
            released = release_due_schedules(
                conn,
                board="default",
                now=int(datetime.now(UTC).timestamp()) + 86400,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(released, [])


if __name__ == "__main__":
    unittest.main()
