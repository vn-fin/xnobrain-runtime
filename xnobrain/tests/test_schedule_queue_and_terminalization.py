"""Scheduled admission, crash recovery and fair replay of binding revocations."""

from __future__ import annotations

import asyncio
import http.server
import importlib.util
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import yaml

if importlib.util.find_spec("hermes_constants") is None:
    _hermes_constants_stub = types.ModuleType("hermes_constants")
    _hermes_constants_stub.get_hermes_home = lambda: Path(tempfile.gettempdir())  # type: ignore[attr-defined]
    _hermes_constants_stub.set_hermes_home_override = lambda _path: None  # type: ignore[attr-defined]
    _hermes_constants_stub.reset_hermes_home_override = lambda _token=None: None  # type: ignore[attr-defined]
    sys.modules["hermes_constants"] = _hermes_constants_stub

from xnobrain.integrations import AgentManager
from xnobrain.integrations.project_document_access import ControlProjectDocumentClient
from xnobrain.integrations.workflow_r3_adapter import WorkflowR3DocumentAdapter
from xnobrain.models.project_documents import ExecutionTrigger, ProjectDocumentContext
from xnobrain.repositories import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.conversation_runs import ConversationRunService
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.services.scheduled_workflow_execution import (
    ScheduledWorkflowExecutionService,
    ScheduleFireDecision,
)
from xnobrain.services.team_runs import TeamRunService


class _DynamicControlServer:
    """Loopback Control stub dispatching POST requests to a caller-provided handler."""

    def __init__(self, handler_fn) -> None:
        self._handler_fn = handler_fn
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
                    status, body_obj = recorder._handler_fn(self.path, payload)
                body = json.dumps(body_obj).encode("utf-8")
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

    def __enter__(self) -> _DynamicControlServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class ScheduleQueueAndTerminalizationTests(unittest.IsolatedAsyncioTestCase):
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
            "id": "team_sched_rev",
            "name": "Scheduled Review Team",
            "orchestrator_id": self.agent_id,
            "enabled": True,
            "members": [{"agent_id": self.agent_id, "role": "Lead", "enabled": True}],
            "workflow": [{"id": "step_1", "agent_id": self.agent_id, "task": "Run step"}],
        }
        self.repository.put_team(self.team)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_stack(
        self,
        *,
        r3_adapter: WorkflowR3DocumentAdapter | None = None,
        schedule_fire_verifier=None,
        attach_scheduled_workflows: bool = True,
    ):
        conv_runs = ConversationRunService(self.repository, self.agents)
        platform = SimpleNamespace(
            conversation_runs=conv_runs,
            repository=self.repository,
            agents=self.agents,
            get_team=lambda tid: self.repository.get_team(tid),
            runtime_updates=SimpleNamespace(require_dispatch=lambda: None),
        )
        client = Mock()
        offer = {"id": "adm_rev_1", "state": "offered", "nonce": "n1"}
        client.register = AsyncMock(return_value=offer)
        client.observe = AsyncMock(return_value=offer)
        client.claim = AsyncMock(return_value={**offer, "state": "starting"})
        client.receipt = AsyncMock(return_value={})
        capacity = RunAdmissionService(platform, client)
        platform.run_admission = capacity
        adapter = r3_adapter if r3_adapter is not None else WorkflowR3DocumentAdapter()
        teams = TeamRunService(
            self.repository,
            self.agents,
            platform,
            r3_adapter=adapter,
        )
        teams._require_execution_budgets = AsyncMock()
        platform.team_runs = teams
        if attach_scheduled_workflows:
            platform.scheduled_workflows = ScheduledWorkflowExecutionService(
                platform,
                schedule_fire_verifier=schedule_fire_verifier,
            )
        return platform, teams, capacity, client, adapter

    def _scheduled_context(
        self,
        *,
        project_id: str | None = None,
        binding_id: str | None = None,
        result_review: str = "inherit",
        org_result_review_required: bool = False,
    ) -> dict[str, object]:
        ctx: dict[str, object] = {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_ops",
            "runtime_team_id": self.team["id"],
            "actor_id": None,
            "actor_kind": "schedule",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_daily",
            "workflow_version": 3,
            "workflow_version_id": "wfv_3",
            "workflow_name": "Daily briefing",
            "schedule_id": "sched_task_1",
            "schedule_task_id": "sched_task_1",
            "result_review": result_review,
            "org_result_review_required": org_result_review_required,
            "run_kind": "schedule",
            "trigger": "schedule",
            "attempt": 1,
        }
        if project_id:
            ctx["project_id"] = project_id
            if binding_id:
                ctx["binding_id"] = binding_id
                ctx["delegation_id"] = binding_id
                ctx["document_access_context"] = {
                    "organization_id": "org_acme",
                    "project_id": project_id,
                    "binding_id": binding_id,
                    "delegation_id": binding_id,
                }
        return ctx

    def _enqueue_team_run(
        self,
        capacity: RunAdmissionService,
        teams: TeamRunService,
        run_id: str,
        exec_ctx: dict[str, object],
    ) -> dict[str, object]:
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
        teams.execution_events.register_run(
            run_id=run_id,
            team_id=self.team["id"],
            context=exec_ctx,
            workflow_steps=self.team["workflow"],
        )
        return capacity.enqueue_team(
            record,
            self.team,
            self.team["workflow"],
            execution_context=exec_ctx,
        )

    async def test_queued_non_project_scheduled_workflow_denies_and_terminalizes_on_dequeue(
        self,
    ) -> None:
        calls: list[dict[str, object]] = []

        async def verifier(*, schedule_task_id: str, binding: dict[str, object]):
            calls.append({"schedule_task_id": schedule_task_id, "binding": dict(binding)})
            return ScheduleFireDecision(
                allowed=False,
                deny_code="org_result_review_policy_tightened",
                transient=False,
            )

        _platform, teams, capacity, client, _adapter = self._build_stack(
            schedule_fire_verifier=verifier
        )
        teams._drive = AsyncMock()
        exec_ctx = self._scheduled_context(project_id=None)
        self._enqueue_team_run(capacity, teams, "tr_sched_nonproj_deny", exec_ctx)
        teams._run_contexts.clear()

        row = capacity.store.pending()[0]
        await capacity._tick_team(row, teams=teams)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["schedule_task_id"], "sched_task_1")
        self.assertEqual(calls[0]["binding"]["project_id"], "")
        client.claim.assert_not_awaited()
        teams._drive.assert_not_awaited()

        final = self.repository.get_team_run(self.team["id"], "tr_sched_nonproj_deny")
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"], "org_result_review_policy_tightened")

        feed = teams.execution_events.list_events(run_id="tr_sched_nonproj_deny")
        failed = [ev for ev in feed["events"] if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["error"]["code"], "org_result_review_policy_tightened")

    async def test_queued_scheduled_workflow_retains_queue_on_transient_outage_then_runs(
        self,
    ) -> None:
        decisions = [
            ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_unavailable",
                transient=True,
            ),
            ScheduleFireDecision(
                allowed=True,
                org_result_review_required=True,
            ),
        ]

        async def verifier(*, schedule_task_id: str, binding: dict[str, object]):
            del schedule_task_id, binding
            return decisions.pop(0)

        _platform, teams, capacity, client, _adapter = self._build_stack(
            schedule_fire_verifier=verifier
        )
        started = asyncio.Event()

        async def fake_drive(record, team, workflow):
            del record, team, workflow
            started.set()

        teams._drive = fake_drive  # type: ignore[method-assign]
        exec_ctx = self._scheduled_context(
            project_id=None,
            result_review="none",
            org_result_review_required=False,
        )
        self._enqueue_team_run(capacity, teams, "tr_sched_transient", exec_ctx)
        teams._run_contexts.clear()

        # First tick: transient outage retains queued row and never claims or executes.
        row = capacity.store.pending()[0]
        await capacity._tick_team(row, teams=teams)

        client.claim.assert_not_awaited()
        self.assertFalse(started.is_set())
        waiting = self.repository.get_team_run(self.team["id"], "tr_sched_transient")
        self.assertEqual(waiting["status"], "pending")
        self.assertEqual(
            waiting["capacity"]["reason_code"], "workflow_schedule_verification_unavailable"
        )
        self.assertEqual(len(capacity.store.pending()), 1)

        # Second tick: Control recovers and signals tightened org_result_review_required=True.
        row = capacity.store.pending()[0]
        await capacity._tick_team(row, teams=teams)
        await asyncio.wait_for(started.wait(), timeout=2.0)

        client.claim.assert_awaited_once()
        restored = teams._run_contexts["tr_sched_transient"]
        self.assertTrue(restored["org_result_review_required"])
        self.assertTrue(restored["_require_result_review"])

    async def test_queued_scheduled_workflow_uses_managed_control_http_when_no_service_attached(
        self,
    ) -> None:
        def handler(path: str, payload: dict[str, object]):
            if path.endswith("/schedules/authorize-fire"):
                return 200, {
                    "data": {
                        "allowed": False,
                        "deny_code": "workflow_schedule_rebind_pending",
                        "workflow_id": payload.get("workflow_id", ""),
                    }
                }
            return 404, {"error": "not_found"}

        with _DynamicControlServer(handler) as server:
            with patch.dict(
                os.environ,
                {
                    "RUNTIME_CONTROL_URL": server.base_url,
                    "RUNTIME_WORKSPACE_ID": "ws_live_1",
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "tok_live_1",
                },
            ):
                _platform, teams, capacity, client, _adapter = self._build_stack(
                    attach_scheduled_workflows=False
                )
                exec_ctx = self._scheduled_context(project_id=None)
                self._enqueue_team_run(capacity, teams, "tr_sched_http_deny", exec_ctx)
                teams._run_contexts.clear()

                row = capacity.store.pending()[0]
                await capacity._tick_team(row, teams=teams)

        client.claim.assert_not_awaited()
        self.assertEqual(len(server.requests), 1)
        self.assertIn("/schedules/authorize-fire", str(server.requests[0]["path"]))
        final = self.repository.get_team_run(self.team["id"], "tr_sched_http_deny")
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"], "workflow_schedule_rebind_pending")

    async def test_durable_terminalization_intent_persisted_before_terminal_record(self) -> None:
        def handler(_path: str, _payload: dict[str, object]):
            return 200, {"status": "ok"}

        with _DynamicControlServer(handler) as server:
            doc_client = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_1",
                data_dir=self.data_dir,
                terminalize_retry_delay_seconds=60.0,
            )
            adapter = WorkflowR3DocumentAdapter(policy_client=doc_client)
            _platform, teams, _capacity, _client, _ = self._build_stack(r3_adapter=adapter)

            run_id = "tr_crash_after_persist"
            exec_ctx = self._scheduled_context(
                project_id="prj_alpha",
                binding_id="bind_parent_sched_1",
            )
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
            teams._persist_acknowledged_binding(record, dict(exec_ctx), "bind_child_durable_1")

            class SimulatedPostPersistCrash(BaseException):
                pass

            original_put = self.repository.put_team_run
            journal_seen_before_persist: list[dict[str, object]] = []

            def crash_right_after_terminal_persist(rec):
                if rec.get("status") == "completed":
                    journal_seen_before_persist.extend(doc_client.pending_terminalizations())
                    original_put(rec)
                    raise SimulatedPostPersistCrash("crash_before_http_terminalize")
                return original_put(rec)

            self.repository.put_team_run = crash_right_after_terminal_persist  # type: ignore[method-assign]
            with self.assertRaises(SimulatedPostPersistCrash):
                await teams._finalize(record, "completed")

            # Durable journal intent MUST already exist before terminal record hit disk.
            self.assertEqual(len(journal_seen_before_persist), 1)
            self.assertEqual(journal_seen_before_persist[0]["binding_id"], "bind_child_durable_1")
            self.assertEqual(journal_seen_before_persist[0]["status"], "completed")
            # No HTTP POST happened before the crash.
            self.assertEqual(len(server.requests), 0)

            # Fresh process after restart replays the durable journal on startup.
            restarted_client = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_1",
                data_dir=self.data_dir,
                terminalize_retry_delay_seconds=60.0,
            )
            task = restarted_client.resume_terminalizations()
            self.assertIsNotNone(task)
            assert task is not None
            await asyncio.wait_for(task, timeout=2.0)

            self.assertEqual(restarted_client.pending_terminalizations(), [])
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(server.requests[0]["payload"]["binding_id"], "bind_child_durable_1")

    async def test_terminal_queue_recovery_repairs_active_binding_after_crash(self) -> None:
        adapter = WorkflowR3DocumentAdapter()
        adapter.terminalize_execution = AsyncMock()
        _platform, teams, capacity, client, _ = self._build_stack(r3_adapter=adapter)

        run_id = "tr_terminal_queue_repair"
        exec_ctx = self._scheduled_context(
            project_id="prj_alpha",
            binding_id="bind_parent_sched_1",
        )
        record = self._enqueue_team_run(capacity, teams, run_id, exec_ctx)
        capacity.store.update(run_id, "running", {"id": "adm_rev_1", "state": "running"})
        teams._persist_acknowledged_binding(record, dict(exec_ctx), "bind_child_repair_1")

        # Simulate terminal record persisted on disk before terminalize journal/HTTP ran.
        record["status"] = "completed"
        self.repository.put_team_run(record)
        teams._run_contexts.clear()
        teams._active.clear()

        row = capacity.store.pending()[0]
        await capacity._tick_team(row, teams=teams)

        adapter.terminalize_execution.assert_awaited_once()
        (term_ctx,), kwargs = adapter.terminalize_execution.await_args
        self.assertEqual(term_ctx.binding_id, "bind_child_repair_1")
        self.assertEqual(kwargs["status"], "completed")
        client.receipt.assert_awaited_once()
        self.assertEqual(capacity.store.pending(), [])

    async def test_preactivation_cancellation_never_terminalizes_parent_schedule_template(
        self,
    ) -> None:
        async def deny_verifier(*, schedule_task_id: str, binding: dict[str, object]):
            del schedule_task_id, binding
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_rebind_pending",
                transient=False,
            )

        adapter = WorkflowR3DocumentAdapter()
        adapter.terminalize_execution = AsyncMock()
        adapter.record_pending_terminalization = Mock()
        adapter.activate_execution = AsyncMock(
            side_effect=ServiceError("activation failed", status=403, code="delegation_revoked")
        )
        _platform, teams, capacity, _client, _ = self._build_stack(
            r3_adapter=adapter,
            schedule_fire_verifier=deny_verifier,
        )

        # 1. Pre-activation cancel_run while queued in RunAdmissionService.
        ctx1 = self._scheduled_context(
            project_id="prj_alpha",
            binding_id="bind_parent_template_1",
        )
        self._enqueue_team_run(capacity, teams, "tr_preact_cancel", ctx1)
        await teams.cancel_run(self.team["id"], "tr_preact_cancel")
        # Also run terminal queue recovery on the cancelled row.
        row1 = capacity.store.pending()[0]
        await capacity._tick_team(row1, teams=teams)

        # 2. Pre-activation permanent schedule reauth denial on dequeue.
        ctx2 = self._scheduled_context(
            project_id="prj_alpha",
            binding_id="bind_parent_template_1",
        )
        self._enqueue_team_run(capacity, teams, "tr_preact_deny", ctx2)
        row2 = capacity.store.pending()[0]
        await capacity._tick_team(row2, teams=teams)
        row2_after = capacity.store.pending()[0]
        await capacity._tick_team(row2_after, teams=teams)

        # 3. Pre-activation failure inside _drive when activate_execution fails.
        ctx3 = self._scheduled_context(
            project_id="prj_alpha",
            binding_id="bind_parent_template_1",
        )
        rec3 = self._enqueue_team_run(capacity, teams, "tr_preact_activate_fail", ctx3)
        teams._run_contexts["tr_preact_activate_fail"] = dict(ctx3)
        await teams._drive(rec3, self.team, self.team["workflow"])

        adapter.terminalize_execution.assert_not_awaited()
        adapter.record_pending_terminalization.assert_not_called()

    async def test_first_50_auth_outages_never_starve_later_entries_and_preserve_retries(
        self,
    ) -> None:
        auth_outage_active = True

        def handler(_path: str, payload: dict[str, object]):
            run_id = str(payload.get("run_id") or "")
            idx = int(run_id.rsplit("_", 1)[-1])
            if idx < 50:
                if auth_outage_active:
                    return (401 if idx % 2 == 0 else 403), {"error": "auth_outage"}
                return 200, {"status": "ok"}
            return 200, {"status": "ok"}

        with _DynamicControlServer(handler) as server:
            client = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_1",
                data_dir=self.data_dir,
                terminalize_retry_delay_seconds=60.0,
            )
            for idx in range(55):
                ctx = ProjectDocumentContext(
                    organization_id="org_acme",
                    project_id="prj_alpha",
                    actor_user_id="u_mai",
                    delegator_user_id="u_mai",
                    agent_id=self.agent_id,
                    trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
                    run_id=f"run_{idx:03d}",
                    step_id="finalize",
                    attempt=1,
                    session_id=f"sess_{idx:03d}",
                    binding_id=f"bind_{idx:03d}",
                    delegation_id=f"bind_{idx:03d}",
                )
                client.record_pending_terminalization(ctx, status="completed")

            self.assertEqual(len(client.pending_terminalizations()), 55)

            # Flush #1 tries the first 50 (all 401/403) and preserves them for retry.
            flushed_1 = await client.flush_pending_terminalizations(max_items=50)
            self.assertEqual(flushed_1, 0)
            self.assertEqual(len(client.pending_terminalizations()), 55)

            # Flush #2 MUST NOT starve entries 50..54 (lower attempts go first!).
            flushed_2 = await client.flush_pending_terminalizations(max_items=50)
            self.assertEqual(flushed_2, 5)
            remaining = client.pending_terminalizations()
            self.assertEqual(len(remaining), 50)
            remaining_ids = {item["run_id"] for item in remaining}
            self.assertFalse(any(f"run_{i:03d}" in remaining_ids for i in range(50, 55)))

            # Once auth recovers, all 50 preserved auth-outage entries drain cleanly.
            auth_outage_active = False
            flushed_3 = await client.flush_pending_terminalizations(max_items=50)
            self.assertEqual(flushed_3, 50)
            self.assertEqual(client.pending_terminalizations(), [])

    async def test_first_50_permanent_non_auth_4xx_dropped_without_starving_later_entries(
        self,
    ) -> None:
        def handler(_path: str, payload: dict[str, object]):
            run_id = str(payload.get("run_id") or "")
            idx = int(run_id.rsplit("_", 1)[-1])
            if idx < 50:
                return (405 if idx % 2 == 0 else 422), {"error": "permanent_client_error"}
            return 200, {"status": "ok"}

        with _DynamicControlServer(handler) as server:
            client = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_1",
                data_dir=self.data_dir,
                terminalize_retry_delay_seconds=60.0,
            )
            for idx in range(55):
                ctx = ProjectDocumentContext(
                    organization_id="org_acme",
                    project_id="prj_alpha",
                    actor_user_id="u_mai",
                    delegator_user_id="u_mai",
                    agent_id=self.agent_id,
                    trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
                    run_id=f"run_{idx:03d}",
                    step_id="finalize",
                    attempt=1,
                    session_id=f"sess_{idx:03d}",
                    binding_id=f"bind_{idx:03d}",
                    delegation_id=f"bind_{idx:03d}",
                )
                client.record_pending_terminalization(ctx, status="completed")

            flushed_1 = await client.flush_pending_terminalizations(max_items=50)
            self.assertEqual(flushed_1, 50)
            self.assertEqual(len(client.pending_terminalizations()), 5)

            flushed_2 = await client.flush_pending_terminalizations(max_items=50)
            self.assertEqual(flushed_2, 5)
            self.assertEqual(client.pending_terminalizations(), [])


if __name__ == "__main__":
    unittest.main()
