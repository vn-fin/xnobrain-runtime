"""Focused production-path tests for queued scheduled retry cancel, pruned-root lineage lookup, and terminal recovery."""

from __future__ import annotations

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
from xnobrain.repositories import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.conversation_runs import ConversationRunService
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.services.team_runs import TeamRunService, should_terminalize_team_binding
from xnobrain.trusted_context import TrustedRequestContext


class _RecordingControlServer:
    """Loopback Control HTTP server recording terminalization requests."""

    def __init__(self) -> None:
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
                body = json.dumps({"success": True, "data": {"ok": True}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _RecordingControlServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class CrossServiceRetryAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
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
            "id": "team_frozen_1",
            "name": "Frozen Team 1",
            "orchestrator_id": self.agent_id,
            "enabled": True,
            "members": [{"agent_id": self.agent_id, "role": "Lead", "enabled": True}],
            "workflow": [
                {
                    "id": "step_1",
                    "agent_id": self.agent_id,
                    "role": "Lead",
                    "task": "Run step",
                    "goal": "Run step",
                    "needs": [],
                    "allowed_tools": [],
                }
            ],
        }
        self.other_team = {
            "id": "team_frozen_2",
            "name": "Frozen Team 2",
            "orchestrator_id": self.agent_id,
            "enabled": True,
            "members": [{"agent_id": self.agent_id, "role": "Lead", "enabled": True}],
            "workflow": [
                {
                    "id": "step_1",
                    "agent_id": self.agent_id,
                    "role": "Lead",
                    "task": "Run step",
                    "goal": "Run step",
                    "needs": [],
                    "allowed_tools": [],
                }
            ],
        }
        self.repository.put_team(self.team)
        self.repository.put_team(self.other_team)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_stack(self, *, r3_adapter: WorkflowR3DocumentAdapter | None = None):
        conv_runs = ConversationRunService(self.repository, self.agents)
        platform = SimpleNamespace(
            conversation_runs=conv_runs,
            repository=self.repository,
            agents=self.agents,
            get_team=lambda tid: self.repository.get_team(tid),
            _build_team_workflow=lambda team, _body=None: list(team.get("workflow") or []),
            runtime_updates=SimpleNamespace(require_dispatch=lambda: None),
        )
        client = Mock()
        offer = {"id": "adm_1", "state": "offered", "nonce": "n1"}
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
        return platform, teams, capacity, client, adapter

    @staticmethod
    def _trusted(org_id: str = "org_acme") -> TrustedRequestContext:
        return TrustedRequestContext(
            subject="u_mai",
            tenant_id="personal-u_mai",
            organization_id="",
            control_execution_org=org_id,
        )

    async def test_queued_scheduled_retry_cancel_emits_terminal_event_and_terminalizes_exact_retry_without_revoking_template(
        self,
    ) -> None:
        with _RecordingControlServer() as server:
            policy_client = ControlProjectDocumentClient(
                base_url=server.base_url,
                workspace_id="ws_1",
                service_token="tok_internal",
                data_dir=self.data_dir,
            )
            adapter = WorkflowR3DocumentAdapter(policy_client=policy_client)
            _platform, teams, capacity, _client, _adapter = self._build_stack(r3_adapter=adapter)

            # 1) First-attempt queued scheduled occurrence carrying parent schedule template binding.
            template_ctx = {
                "org_id": "org_acme",
                "organization_id": "org_acme",
                "team_id": "team_ops",
                "runtime_team_id": self.team["id"],
                "actor_id": None,
                "actor_kind": "schedule",
                "delegator_user_id": "u_mai",
                "workflow_id": "wf_daily",
                "workflow_version": 1,
                "schedule_id": "sched_task_1",
                "execution_kind": "workflow_run_schedule",
                "project_id": "proj_1",
                "binding_id": "bind_template_parent",
                "delegation_id": "bind_template_parent",
                "run_kind": "schedule",
                "trigger": "schedule",
                "attempt": 1,
                "document_access_context": {
                    "organization_id": "org_acme",
                    "project_id": "proj_1",
                    "execution_kind": "workflow_run_schedule",
                    "binding_id": "bind_template_parent",
                    "delegation_id": "bind_template_parent",
                    "schedule_task_id": "sched_task_1",
                },
            }
            template_record = {
                "id": "wfsched_occ_1",
                "team_id": self.team["id"],
                "orchestrator_id": self.agent_id,
                "status": "pending",
                "mode": "async",
                "revision": 0,
                "created_at": "2026-12-14T00:00:00Z",
                "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "pending"}],
            }
            self.assertFalse(should_terminalize_team_binding(template_record, template_ctx))
            teams._init_run_tracking(
                template_record, self.team, self.team["workflow"], template_ctx
            )
            capacity.enqueue_team(
                template_record,
                self.team,
                self.team["workflow"],
                execution_context=template_ctx,
            )

            # Cancel queued parent-template occurrence: emits run.canceled but NEVER terminalizes template.
            cancelled_occ = await teams.cancel_run(self.team["id"], "wfsched_occ_1")
            self.assertEqual(cancelled_occ["status"], "cancelled")
            occ_state = teams.execution_events.get_run_state("wfsched_occ_1")
            self.assertIsNotNone(occ_state)
            self.assertEqual(occ_state["status"], "canceled")
            occ_events = teams.execution_events.list_events(
                org_id="org_acme", run_id="wfsched_occ_1"
            )["events"]
            self.assertTrue(any(ev["event_type"] == "run.canceled" for ev in occ_events))
            self.assertEqual(server.requests, [])

            # 2) Queued scheduled RETRY carrying fresh Control-activated binding.
            retry_ctx = {
                "org_id": "org_acme",
                "organization_id": "org_acme",
                "team_id": "team_ops",
                "runtime_team_id": self.team["id"],
                "actor_id": None,
                "actor_kind": "schedule",
                "delegator_user_id": "u_mai",
                "workflow_id": "wf_daily",
                "workflow_version": 1,
                "schedule_id": "sched_task_1",
                "execution_kind": "workflow_run_schedule",
                "project_id": "proj_1",
                "parent_run_id": "wfsched_occ_1",
                "binding_id": "bind_retry_fresh_2",
                "delegation_id": "bind_retry_fresh_2",
                "run_kind": "retry",
                "trigger": "retry",
                "attempt": 2,
                "document_access_context": {
                    "organization_id": "org_acme",
                    "project_id": "proj_1",
                    "execution_kind": "workflow_run_schedule",
                    "binding_id": "bind_retry_fresh_2",
                    "delegation_id": "bind_retry_fresh_2",
                    "schedule_task_id": "sched_task_1",
                    "attempt": 2,
                },
            }
            retry_record = {
                "id": "tr_sched_retry_2",
                "team_id": self.team["id"],
                "orchestrator_id": self.agent_id,
                "parent_run_id": "wfsched_occ_1",
                "attempt": 2,
                "status": "pending",
                "mode": "async",
                "revision": 0,
                "created_at": "2026-12-14T00:01:00Z",
                "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "pending"}],
            }
            self.assertTrue(should_terminalize_team_binding(retry_record, retry_ctx))
            teams._init_run_tracking(retry_record, self.team, self.team["workflow"], retry_ctx)
            capacity.enqueue_team(
                retry_record,
                self.team,
                self.team["workflow"],
                execution_context=retry_ctx,
            )

            with patch.dict(
                os.environ,
                {
                    "RUNTIME_CONTROL_URL": server.base_url,
                    "RUNTIME_WORKSPACE_ID": "ws_1",
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "tok_internal",
                },
            ):
                cancelled_retry = await teams.cancel_run(self.team["id"], "tr_sched_retry_2")
            self.assertEqual(cancelled_retry["status"], "cancelled")
            retry_state = teams.execution_events.get_run_state("tr_sched_retry_2")
            self.assertIsNotNone(retry_state)
            self.assertEqual(retry_state["status"], "canceled")
            retry_events = teams.execution_events.list_events(
                org_id="org_acme", run_id="tr_sched_retry_2"
            )["events"]
            self.assertTrue(any(ev["event_type"] == "run.canceled" for ev in retry_events))

            # Exact fresh retry binding terminalized; parent template binding untouched.
            self.assertEqual(len(server.requests), 1)
            term_req = server.requests[0]
            self.assertIn("/executions/terminalize", str(term_req["path"]))
            payload = term_req["payload"]
            assert isinstance(payload, dict)
            self.assertEqual(payload["binding_id"], "bind_retry_fresh_2")
            self.assertEqual(payload["run_id"], "tr_sched_retry_2")
            self.assertEqual(payload["attempt"], 2)
            self.assertEqual(payload["status"], "cancelled")
            self.assertNotEqual(payload["binding_id"], "bind_template_parent")

    async def test_execution_summary_returns_frozen_team_scoped_latest_durable_lineage_including_pruned_root(
        self,
    ) -> None:
        _platform, teams, _capacity, _client, _adapter = self._build_stack()
        trusted = self._trusted("org_acme")

        # Seed attempt 1 (scheduled root) and attempt 2 (failed retry).
        root_ctx = {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_ops",
            "runtime_team_id": self.team["id"],
            "actor_id": None,
            "actor_kind": "schedule",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_daily",
            "workflow_version": 2,
            "workflow_name": "Daily Report",
            "schedule_id": "sched_task_1",
            "execution_kind": "workflow_run_schedule",
            "project_id": "proj_1",
            "run_kind": "schedule",
            "trigger": "schedule",
            "attempt": 1,
        }
        root_rec = {
            "id": "wfsched_root_1",
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "failed",
            "task": "Run daily report",
            "revision": 2,
            "created_at": "2026-12-14T00:00:00Z",
            "ended_at": "2026-12-14T00:01:00Z",
            "steps": [],
        }
        self.repository.put_team_run(root_rec)
        teams.execution_events.register_run(
            run_id="wfsched_root_1",
            team_id=self.team["id"],
            context=root_ctx,
            workflow_steps=self.team["workflow"],
            status="failed",
        )
        teams.execution_events.emit_event(
            run_id="wfsched_root_1",
            source="team_run",
            event_type="run.failed",
            status="failed",
            error_code="worker_failed",
        )

        att2_ctx = {
            **root_ctx,
            "parent_run_id": "wfsched_root_1",
            "run_kind": "retry",
            "trigger": "retry",
            "attempt": 2,
        }
        att2_rec = {
            "id": "tr_retry_2",
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "parent_run_id": "wfsched_root_1",
            "attempt": 2,
            "status": "failed",
            "task": "Run daily report",
            "revision": 2,
            "created_at": "2026-12-14T00:02:00Z",
            "ended_at": "2026-12-14T00:03:00Z",
            "steps": [],
        }
        self.repository.put_team_run(att2_rec)
        teams.execution_events.register_run(
            run_id="tr_retry_2",
            team_id=self.team["id"],
            context=att2_ctx,
            workflow_steps=self.team["workflow"],
            status="failed",
        )
        teams.execution_events.emit_event(
            run_id="tr_retry_2",
            source="team_run",
            event_type="run.failed",
            status="failed",
            error_code="worker_failed",
        )

        # Prune root from FileRepository so GET /teams/{team}/runs/wfsched_root_1 would 404.
        self.assertTrue(self.repository.delete_team_run(self.team["id"], "wfsched_root_1"))

        summary = teams.get_execution_summary(
            self.team["id"], "wfsched_root_1", trusted_context=trusted
        )
        self.assertEqual(summary["root_run_id"], "wfsched_root_1")
        self.assertEqual(summary["latest_run_id"], "tr_retry_2")
        self.assertEqual(summary["latest_attempt"], 2)
        self.assertEqual(summary["latest_status"], "failed")
        self.assertFalse(summary["has_active_attempt"])
        self.assertEqual(summary["execution_kind"], "workflow_run_schedule")
        self.assertEqual(summary["schedule_id"], "sched_task_1")
        self.assertEqual(summary["project_id"], "proj_1")
        self.assertEqual(summary["task"], "Run daily report")

        # Frozen-team and organization scoping must still reject foreign teams/orgs.
        with self.assertRaises(ServiceError) as team_exc:
            teams.get_execution_summary(
                self.other_team["id"], "wfsched_root_1", trusted_context=trusted
            )
        self.assertEqual(team_exc.exception.status, 404)

        with self.assertRaises(ServiceError) as org_exc:
            teams.get_execution_summary(
                self.team["id"], "wfsched_root_1", trusted_context=self._trusted("org_other")
            )
        self.assertEqual(org_exc.exception.status, 403)

        # Even if root run_state file is also pruned, lineage children still resolve for this team.
        (teams.execution_repository.runs_dir / "wfsched_root_1.json").unlink()
        summary_pruned_state = teams.get_execution_summary(
            self.team["id"], "wfsched_root_1", trusted_context=trusted
        )
        self.assertEqual(summary_pruned_state["root_run_id"], "wfsched_root_1")
        self.assertEqual(summary_pruned_state["latest_run_id"], "tr_retry_2")
        self.assertEqual(summary_pruned_state["latest_attempt"], 2)
        self.assertEqual(summary_pruned_state["latest_status"], "failed")
        self.assertEqual(summary_pruned_state["schedule_id"], "sched_task_1")

    async def test_run_admission_terminal_recovery_repairs_stale_running_execution_state_idempotently(
        self,
    ) -> None:
        _platform, teams, capacity, client, _adapter = self._build_stack()
        trusted = self._trusted("org_acme")

        exec_ctx = {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_ops",
            "runtime_team_id": self.team["id"],
            "actor_id": "u_mai",
            "actor_kind": "user",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_daily",
            "workflow_version": 1,
            "workflow_name": "Daily Report",
            "run_kind": "manual",
            "trigger": "manual",
            "attempt": 1,
        }
        record = {
            "id": "tr_crash_1",
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "running",
            "mode": "async",
            "task": "Generate report",
            "revision": 1,
            "created_at": "2026-12-14T00:00:00Z",
            "started_at": "2026-12-14T00:00:05Z",
            "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "running"}],
        }
        teams._init_run_tracking(record, self.team, self.team["workflow"], exec_ctx)
        teams._emit_run_event(record, event_type="run.started", status="running")
        capacity.enqueue_team(
            record,
            self.team,
            self.team["workflow"],
            execution_context=exec_ctx,
        )
        capacity.store.update("tr_crash_1", "running", {"id": "adm_crash_1", "state": "running"})

        # Simulate crash right after _finalize persisted terminal record but BEFORE _emit_run_event.
        await teams._finalize(record, "failed", error="worker_failed")

        # Durable execution state is still stale "running", blocking retry_run.
        stale_state = teams.execution_events.get_run_state("tr_crash_1")
        self.assertIsNotNone(stale_state)
        self.assertEqual(stale_state["status"], "running")
        with self.assertRaises(ServiceError) as blocked:
            await teams.retry_run(
                self.team["id"],
                "tr_crash_1",
                {"task": "Retry report", "execution_context": {**exec_ctx, "attempt": 2}},
                trusted_context=trusted,
            )
        self.assertEqual(blocked.exception.status, 409)
        self.assertEqual(blocked.exception.code, "workflow_run_already_retried")

        # Run run_admission terminal recovery tick.
        pending_rows = [row for row in capacity.store.pending() if row["id"] == "tr_crash_1"]
        self.assertEqual(len(pending_rows), 1)
        row = pending_rows[0]
        await capacity._tick_team(row)

        # Row removed, receipt sent, durable state repaired to "failed", run.failed emitted once.
        self.assertFalse(any(r["id"] == "tr_crash_1" for r in capacity.store.pending()))
        client.receipt.assert_awaited()
        repaired_state = teams.execution_events.get_run_state("tr_crash_1")
        self.assertIsNotNone(repaired_state)
        self.assertEqual(repaired_state["status"], "failed")
        events_after_first = teams.execution_events.list_events(
            org_id="org_acme", run_id="tr_crash_1"
        )["events"]
        failed_events = [ev for ev in events_after_first if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed_events), 1)
        self.assertEqual(failed_events[0]["error"]["code"], "worker_failed")

        # Idempotent replay check: calling repair again must not emit duplicate events.
        capacity._repair_team_terminal_execution_state(teams, row, record, exec_ctx)
        events_after_second = teams.execution_events.list_events(
            org_id="org_acme", run_id="tr_crash_1"
        )["events"]
        self.assertEqual(len(events_after_second), len(events_after_first))

        # Now retry_run succeeds and creates attempt 2!
        teams._drive = AsyncMock()
        retried = await teams.retry_run(
            self.team["id"],
            "tr_crash_1",
            {"task": "Retry report", "execution_context": {**exec_ctx, "attempt": 2}},
            trusted_context=trusted,
        )
        self.assertEqual(retried["parent_run_id"], "tr_crash_1")
        self.assertEqual(retried["attempt"], 2)

    async def test_completed_crash_recovery_restores_persisted_dynamic_blocked_actions(self):
        """Finding 1: dynamic _blocked_actions persisted before completion survive crash recovery."""
        await self._recover_review_completion()

    async def test_recovery_after_delivery_blocked_emits_missing_review_event_once(self):
        await self._recover_review_completion(partial=True)

    async def test_recovery_ungated_declared_actions_complete_without_review(self):
        await self._recover_review_completion(ungated=True)

    async def _recover_review_completion(self, *, partial=False, ungated=False):
        _platform, teams, capacity, _client, _adapter = self._build_stack()

        exec_ctx = {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_ops",
            "runtime_team_id": self.team["id"],
            "actor_id": "u_mai",
            "actor_kind": "user",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_review",
            "workflow_version": 1,
            "workflow_name": "Reviewable Report",
            "run_kind": "manual",
            "trigger": "manual",
            "attempt": 1,
            "result_review": "inherit" if ungated else "required",
            "org_result_review_required": False,
        }
        record = {
            "id": "tr_review_crash_1",
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "running",
            "mode": "async",
            "task": "Send report to Slack",
            "revision": 1,
            "created_at": "2026-12-14T00:00:00Z",
            "started_at": "2026-12-14T00:00:05Z",
            "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "running"}],
        }
        prepared_ctx = teams._prepare_execution_context(
            self.team,
            {"execution_context": exec_ctx},
            self.team["workflow"],
            is_test_run=False,
            trusted_context=self._trusted("org_acme"),
        )
        teams._init_run_tracking(record, self.team, self.team["workflow"], prepared_ctx)
        teams._emit_run_event(record, event_type="run.started", status="running")
        capacity.enqueue_team(
            record,
            self.team,
            self.team["workflow"],
            execution_context=prepared_ctx,
        )
        capacity.store.update(
            "tr_review_crash_1", "running", {"id": "adm_rev_1", "state": "running"}
        )

        # Simulate dynamic blocked action captured during workflow execution (not in queued context).
        prepared_ctx["_blocked_actions"] = [
            {
                "action_id": "step_1:send_slack:0",
                "tool_name": "send_slack",
                "step_id": "step_1",
                "payload": {"channel": "#ops", "text": "Daily digest"},
            }
        ]
        if ungated:
            prepared_ctx["external_actions"] = prepared_ctx.pop("_blocked_actions")
        summary = "Prepared daily digest for #ops"
        record["orchestrator_summary"] = summary

        # Persist review intent before completion, persist completed record, then simulate crash
        # before _finalize_r2_outcome runs (in-memory _run_contexts is wiped).
        teams._persist_completion_review_intent(record, output_text=summary, is_test_run=False)
        await teams._finalize(record, "completed")
        if partial:
            teams._emit_run_event(
                record,
                event_type="delivery.blocked",
                status="awaiting_review",
                delivery_status="blocked",
                content_digest=teams.execution_events.get_run_state(record["id"])[
                    "completion_review_intent"
                ]["content_digest"],
            )
        teams._run_contexts.clear()

        pending_rows = [row for row in capacity.store.pending() if row["id"] == "tr_review_crash_1"]
        self.assertEqual(len(pending_rows), 1)
        await capacity._tick_team(pending_rows[0])
        if partial:
            capacity._repair_team_terminal_execution_state(
                teams, pending_rows[0], record, prepared_ctx
            )

        recovered = teams.execution_events.get_run_state("tr_review_crash_1")
        self.assertIsNotNone(recovered)
        if ungated:
            self.assertFalse(recovered["completion_review_intent"]["has_blocked_actions"])
            self.assertEqual(recovered["status"], "completed")
            self.assertEqual(recovered["delivery_status"], "not_required")
            return
        self.assertEqual(recovered["status"], "awaiting_review")
        self.assertEqual(recovered["delivery_status"], "blocked")
        self.assertEqual(len(recovered["pending_actions"]), 1)
        self.assertEqual(recovered["pending_actions"][0]["action_id"], "step_1:send_slack:0")

        events = teams.execution_events.list_events(org_id="org_acme", run_id="tr_review_crash_1")[
            "events"
        ]
        event_types = [ev["event_type"] for ev in events]
        self.assertEqual(event_types.count("delivery.blocked"), 1)
        self.assertEqual(event_types.count("run.awaiting_review"), 1)
        self.assertEqual(recovered["last_event_type"], "run.awaiting_review")
        self.assertNotIn("run.completed", event_types)

    async def test_completed_crash_recovery_fails_closed_when_review_intent_or_policy_missing(self):
        """Finding 1: missing review intent or missing policy on completed crash fails closed."""
        _platform, teams, capacity, _client, _adapter = self._build_stack()

        # Case A: review required, record completed without persisted completion_review_intent.
        exec_ctx = {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_ops",
            "runtime_team_id": self.team["id"],
            "actor_id": "u_mai",
            "actor_kind": "user",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_review",
            "workflow_version": 1,
            "run_kind": "manual",
            "trigger": "manual",
            "attempt": 1,
            "result_review": "required",
            "org_result_review_required": False,
        }
        record_a = {
            "id": "tr_missing_intent_1",
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "running",
            "mode": "async",
            "task": "Send report",
            "revision": 1,
            "created_at": "2026-12-14T00:00:00Z",
            "started_at": "2026-12-14T00:00:05Z",
            "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "running"}],
        }
        teams._init_run_tracking(record_a, self.team, self.team["workflow"], exec_ctx)
        teams._emit_run_event(record_a, event_type="run.started", status="running")
        capacity.enqueue_team(
            record_a,
            self.team,
            self.team["workflow"],
            execution_context=exec_ctx,
        )
        capacity.store.update(
            "tr_missing_intent_1", "running", {"id": "adm_mi_1", "state": "running"}
        )
        record_a["orchestrator_summary"] = "Done"
        await teams._finalize(record_a, "completed")
        teams._run_contexts.clear()

        row_a = next(row for row in capacity.store.pending() if row["id"] == "tr_missing_intent_1")
        await capacity._tick_team(row_a)

        state_a = teams.execution_events.get_run_state("tr_missing_intent_1")
        self.assertIsNotNone(state_a)
        self.assertEqual(state_a["status"], "failed")
        self.assertEqual(state_a["error_code"], "review_intent_missing")
        events_a = teams.execution_events.list_events(
            org_id="org_acme", run_id="tr_missing_intent_1"
        )["events"]
        self.assertNotIn("run.completed", [ev["event_type"] for ev in events_a])
        self.assertTrue(
            any(
                ev["event_type"] == "run.failed" and ev["error"]["code"] == "review_intent_missing"
                for ev in events_a
            )
        )

        # Case B: missing review policy fields in persisted state/payload fails closed.
        record_b = {
            "id": "tr_missing_policy_1",
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "running",
            "mode": "async",
            "task": "Send report",
            "revision": 1,
            "created_at": "2026-12-14T00:00:00Z",
            "started_at": "2026-12-14T00:00:05Z",
            "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "running"}],
        }
        minimal_ctx = {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_ops",
            "runtime_team_id": self.team["id"],
            "workflow_id": "wf_review",
            "attempt": 1,
        }
        teams._init_run_tracking(record_b, self.team, self.team["workflow"], minimal_ctx)
        raw_state_b = teams.execution_repository.get_run_state("tr_missing_policy_1")
        raw_state_b.pop("result_review", None)
        raw_state_b.pop("org_result_review_required", None)
        teams.execution_repository.put_run_state("tr_missing_policy_1", raw_state_b)
        capacity.enqueue_team(
            record_b,
            self.team,
            self.team["workflow"],
            execution_context=minimal_ctx,
        )
        capacity.store.update(
            "tr_missing_policy_1", "running", {"id": "adm_mp_1", "state": "running"}
        )
        await teams._finalize(record_b, "completed")
        teams._run_contexts.clear()

        row_b = next(row for row in capacity.store.pending() if row["id"] == "tr_missing_policy_1")
        await capacity._tick_team(row_b)

        state_b = teams.execution_events.get_run_state("tr_missing_policy_1")
        self.assertIsNotNone(state_b)
        self.assertEqual(state_b["status"], "failed")
        self.assertEqual(state_b["error_code"], "review_policy_missing")
        events_b = teams.execution_events.list_events(
            org_id="org_acme", run_id="tr_missing_policy_1"
        )["events"]
        self.assertNotIn("run.completed", [ev["event_type"] for ev in events_b])

    async def test_repair_never_overwrites_post_delivery_or_settled_states(self):
        """Finding 2: repair is restricted to unfinished execution states only."""
        _platform, teams, capacity, _client, _adapter = self._build_stack()

        protected_statuses = (
            "delivered",
            "rejected",
            "revision_requested",
            "blocked",
            "unconfirmed",
        )
        for idx, protected_status in enumerate(protected_statuses):
            run_id = f"tr_protected_{idx}_{protected_status}"
            exec_ctx = {
                "org_id": "org_acme",
                "organization_id": "org_acme",
                "team_id": "team_ops",
                "runtime_team_id": self.team["id"],
                "actor_id": "u_mai",
                "actor_kind": "user",
                "delegator_user_id": "u_mai",
                "workflow_id": "wf_daily",
                "workflow_version": 1,
                "run_kind": "manual",
                "trigger": "manual",
                "attempt": 1,
                "result_review": "required",
                "org_result_review_required": False,
            }
            record = {
                "id": run_id,
                "team_id": self.team["id"],
                "orchestrator_id": self.agent_id,
                "status": "running",
                "mode": "async",
                "task": "Deliver report",
                "revision": 1,
                "created_at": "2026-12-14T00:00:00Z",
                "started_at": "2026-12-14T00:00:05Z",
                "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "running"}],
            }
            teams._init_run_tracking(record, self.team, self.team["workflow"], exec_ctx)
            capacity.enqueue_team(
                record,
                self.team,
                self.team["workflow"],
                execution_context=exec_ctx,
            )
            capacity.store.update(run_id, "running", {"id": f"adm_p_{idx}", "state": "running"})
            await teams._finalize(record, "completed")
            # Advance durable R2 state to the post-delivery / review outcome status.
            state = teams.execution_repository.get_run_state(run_id)
            state["status"] = protected_status
            state["delivery_status"] = (
                protected_status
                if protected_status in {"delivered", "blocked", "unconfirmed"}
                else "blocked"
            )
            teams.execution_repository.put_run_state(run_id, state)
            events_before = teams.execution_events.list_events(org_id="org_acme", run_id=run_id)[
                "events"
            ]

            row = next(r for r in capacity.store.pending() if r["id"] == run_id)
            await capacity._tick_team(row)

            state_after = teams.execution_events.get_run_state(run_id)
            self.assertEqual(state_after["status"], protected_status)
            events_after = teams.execution_events.list_events(org_id="org_acme", run_id=run_id)[
                "events"
            ]
            self.assertEqual(len(events_after), len(events_before))

    async def test_crash_between_event_append_and_state_persist_after_capacity_updates_is_idempotent(
        self,
    ):
        """Finding 3: unified revision scheme prevents duplicate terminal events after capacity updates."""
        _platform, teams, capacity, _client, _adapter = self._build_stack()

        exec_ctx = {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_ops",
            "runtime_team_id": self.team["id"],
            "actor_id": "u_mai",
            "actor_kind": "user",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_daily",
            "workflow_version": 1,
            "run_kind": "manual",
            "trigger": "manual",
            "attempt": 1,
        }
        record = {
            "id": "tr_rev_crash_1",
            "team_id": self.team["id"],
            "orchestrator_id": self.agent_id,
            "status": "pending",
            "mode": "async",
            "task": "Queued report",
            "revision": 1,
            "created_at": "2026-12-14T00:00:00Z",
            "steps": [{"id": "step_1", "agent_id": self.agent_id, "status": "pending"}],
        }
        teams._init_run_tracking(record, self.team, self.team["workflow"], exec_ctx)
        record = capacity.enqueue_team(
            record,
            self.team,
            self.team["workflow"],
            execution_context=exec_ctx,
        )

        # Simulate multiple capacity-waiting persists that advance record["revision"]
        # beyond durable execution state["revision"] (which stays at 1).
        for reason in ("capacity_busy", "capacity_recovering"):
            record["capacity"]["reason_code"] = reason
            await teams._persist(record)
        self.assertGreater(record["revision"], 2)
        self.assertEqual(teams.execution_events.get_run_state("tr_rev_crash_1")["revision"], 1)

        row = next(r for r in capacity.store.pending() if r["id"] == "tr_rev_crash_1")

        # Simulate crash RIGHT BETWEEN repository.append_event and repository.put_run_state.
        original_put_run_state = teams.execution_repository.put_run_state

        def crash_on_state_persist(_run_id, _state):
            raise RuntimeError("simulated_crash_after_append_event")

        teams.execution_repository.put_run_state = crash_on_state_persist
        try:
            with self.assertRaises(RuntimeError):
                await capacity._finalize_team_run(
                    teams,
                    row,
                    record,
                    "failed",
                    error_code="workflow_schedule_denied",
                )
        finally:
            teams.execution_repository.put_run_state = original_put_run_state

        # Terminal event is already in events.jsonl, while durable state is still stale "pending".
        stale_state = teams.execution_events.get_run_state("tr_rev_crash_1")
        self.assertEqual(stale_state["status"], "pending")
        events_before_recovery = teams.execution_events.list_events(
            org_id="org_acme", run_id="tr_rev_crash_1"
        )["events"]
        failed_before = [ev for ev in events_before_recovery if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed_before), 1)
        self.assertEqual(failed_before[0]["source_revision"], record["revision"])

        # Restart recovery runs _tick_team -> _repair_team_terminal_execution_state.
        await capacity._tick_team(row)

        # Durable state is repaired to "failed" with ZERO duplicate run.failed events.
        repaired_state = teams.execution_events.get_run_state("tr_rev_crash_1")
        self.assertEqual(repaired_state["status"], "failed")
        self.assertEqual(repaired_state["revision"], record["revision"])
        events_after_recovery = teams.execution_events.list_events(
            org_id="org_acme", run_id="tr_rev_crash_1"
        )["events"]
        failed_after = [ev for ev in events_after_recovery if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed_after), 1)
        self.assertEqual(failed_after[0]["event_id"], failed_before[0]["event_id"])


if __name__ == "__main__":
    unittest.main()
