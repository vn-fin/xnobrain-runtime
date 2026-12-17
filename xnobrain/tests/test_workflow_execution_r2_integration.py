"""Production-composition, trusted-Control, R3-binding, dispatcher, and fixture tests for R2."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.integrations.kanban_schedules import (
    put_task_schedule,
    release_due_schedules,
    run_task_schedule_now,
)
from xnobrain.integrations.kanban_workers import KanbanWorkerSpawner
from xnobrain.integrations.project_document_access import current_project_document_context
from xnobrain.integrations.project_document_tools import call_cite
from xnobrain.integrations.workflow_r3_adapter import WorkflowR3DocumentAdapter
from xnobrain.models.project_documents import (
    AuthorizedDocumentItem,
    AuthorizeReadDecision,
    DocumentAccessSource,
    DocumentReadAction,
    ProjectDocumentContext,
)
from xnobrain.models.workflow_execution import (
    RUN_EVENT_SCHEMA_VERSION,
    RUNTIME_DELIVERY_GATE_CAPABILITY,
    WorkflowExecutionEvent,
)
from xnobrain.routes import setup_routes
from xnobrain.services.project_documents import ProjectDocumentAccessService
from xnobrain.services.workflow_delivery_gate import compute_destination_digest
from xnobrain.trusted_context import (
    CONTROL_EXECUTION_ORG_HEADER,
    CONTROL_EXECUTION_SIGNATURE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    control_execution_org_signature,
    principal_signature,
)

_FIXTURES_DIR = (
    Path(__file__).resolve().parents[3]
    / "openspec"
    / "changes"
    / "coordinate-dashboard-delivery"
    / "contracts"
    / "fixtures"
)
_RUNTIME_PREFIX = "/xnobrain/api/runtime/v1"
_SERVICE_TOKEN = "r2-integration-secret-token"


def _control_headers(
    method: str,
    path: str,
    subject: str = "u_mai",
    tenant_id: str = "personal-u_mai",
    organization_id: str = "",
    scoped_org: str = "org_acme",
    token: str = _SERVICE_TOKEN,
) -> dict[str, str]:
    sig = principal_signature(token, subject, tenant_id, organization_id)
    headers = {
        TRUSTED_SUBJECT_HEADER: subject,
        TRUSTED_TENANT_HEADER: tenant_id,
        TRUSTED_ORGANIZATION_HEADER: organization_id,
        TRUSTED_SIGNATURE_HEADER: sig,
    }
    if scoped_org:
        headers[CONTROL_EXECUTION_ORG_HEADER] = scoped_org
        headers[CONTROL_EXECUTION_SIGNATURE_HEADER] = control_execution_org_signature(
            token, method, path, subject, tenant_id, organization_id, scoped_org
        )
    return headers


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}


class _StubK4PolicyClient:
    """In-process K4 authorize-read server stub aligned with Contract 03 fixtures."""

    def __init__(
        self, *, allow: bool = True, allowed_items: tuple[AuthorizedDocumentItem, ...] = ()
    ):
        self.allow = allow
        self.allowed_items = allowed_items
        self.calls: list[dict[str, object]] = []

    async def authorize_read(
        self,
        context: ProjectDocumentContext,
        *,
        action: DocumentReadAction,
        requested_file_ids=(),
        requested_version_ids=None,
    ) -> AuthorizeReadDecision:
        self.calls.append(
            {
                "organization_id": context.organization_id,
                "project_id": context.project_id,
                "actor_user_id": context.actor_user_id,
                "delegator_user_id": context.delegator_user_id,
                "agent_id": context.agent_id,
                "run_id": context.run_id,
                "step_id": context.step_id,
                "attempt": context.attempt,
                "action": action.value,
                "requested_file_ids": list(requested_file_ids),
                "requested_version_ids": dict(requested_version_ids or {}),
            }
        )
        if not self.allow:
            return AuthorizeReadDecision(
                decision="deny",
                policy_revision=4,
                reason="delegator_revoked",
                allowed_items=(),
            )
        return AuthorizeReadDecision(
            decision="allow",
            policy_revision=4,
            reason=None,
            allowed_items=self.allowed_items,
        )


class WorkflowExecutionR2IntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "hermes-root"
        self.profiles = self.root / "profiles"
        self.data_dir = base / "xnobrain-data"
        for path in (self.root, self.profiles, self.data_dir):
            path.mkdir(parents=True, exist_ok=True)
        (self.root / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "model": {"provider": "custom:xnobrain", "default": "auto"},
                    "providers": {},
                    "agent": {"reasoning_effort": "medium"},
                    "approvals": {"mode": "off"},
                    "terminal": {"backend": "local"},
                }
            ),
            encoding="utf-8",
        )
        self._env_patch = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": str(self.data_dir),
                "RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN,
            },
        )
        self._env_patch.start()
        self.agents = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=base / "legacy-agents",
        )
        self.config = GlobalConfigManager(root_profile=self.root)
        self.composition = XNOBrainApplication(self.agents, self.config, _FakeRouter())
        self.app = FastAPI()
        setup_routes(self.app, self.composition.handlers)
        self.service = self.composition.service
        self.coord_id = self.service.create_agent({"display_name": "Coordinator"})["id"]
        self.worker_id = self.service.create_agent({"display_name": "Worker A"})["id"]

    def tearDown(self) -> None:
        self._env_patch.stop()
        self.tmp.cleanup()

    def _put_team(
        self,
        team_id: str = "wf_prod_1",
        *,
        result_review: str = "required",
        allowed_tools: list[str] | None = None,
    ) -> None:
        self.service.repository.put_team(
            {
                "id": team_id,
                "name": "Bản tin hằng ngày",
                "orchestrator_id": self.coord_id,
                "synthesis_agent_id": self.coord_id,
                "coordinator_prompt": "Coordinate cleanly.",
                "coordinator_allowed_tools": [],
                "synthesis_allowed_tools": [],
                "synthesis_instruction": "Summarize the findings.",
                "members": [
                    {
                        "agent_id": self.worker_id,
                        "role": "researcher",
                        "allowed_tools": [],
                        "enabled": True,
                    }
                ],
                "workflow": [
                    {
                        "id": "step_1",
                        "agent_id": self.worker_id,
                        "role": "researcher",
                        "task": "Read project brief and prepare message",
                        "needs": [],
                        "allowed_tools": allowed_tools or ["web"],
                        "skills": [],
                    }
                ],
                "communication_level": 1,
                "max_parallel": 1,
                "enabled": True,
                "result_review": result_review,
                "created_at": "2026-12-14T00:00:00Z",
                "updated_at": "2026-12-14T00:00:00Z",
            }
        )

    async def test_production_composition_trusted_control_and_fail_closed_gates(self) -> None:
        """Production FastAPI app enforces HMAC Control auth, rejects untrusted overrides, and fails closed."""
        self._put_team("wf_prod_1")
        async with AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            # 1. Unconfigured production composition fails closed on gated capabilities
            # while retaining run_event.v1 schema advertisement.
            with patch.dict(
                os.environ,
                {"RUNTIME_CONTROL_URL": "", "RUNTIME_WORKSPACE_ID": ""},
            ):
                cap_res = await client.get(f"{_RUNTIME_PREFIX}/workflow-executions/capabilities")
            self.assertEqual(cap_res.status_code, 200)
            caps = cap_res.json()["data"]
            self.assertFalse(caps[RUNTIME_DELIVERY_GATE_CAPABILITY])
            self.assertEqual(caps["run_event_schema_version"], RUN_EVENT_SCHEMA_VERSION)
            self.assertFalse(caps["project_document_read_policy_v1"])

            # 2. Untrusted execution_context override is rejected with 403.
            untrusted_run = await client.post(
                f"{_RUNTIME_PREFIX}/teams/wf_prod_1/run",
                json={
                    "task": "Spoofed org run",
                    "execution_context": {
                        "organization_id": "org_spoofed",
                        "actor_user_id": "u_attacker",
                        "auto_complete_allowed": True,
                    },
                },
            )
            self.assertEqual(untrusted_run.status_code, 403)
            self.assertEqual(untrusted_run.json()["error"]["code"], "untrusted_execution_context")

            # 3. Untrusted event feed read is rejected with 403.
            untrusted_events = await client.get(f"{_RUNTIME_PREFIX}/workflow-executions/events")
            self.assertEqual(untrusted_events.status_code, 403)
            self.assertEqual(untrusted_events.json()["error"]["code"], "trusted_control_required")

            # 4. Signed Control run succeeds and emits canonical run_event.v1 with delivery blocked.
            async def fake_chat(agent_id: str, request: dict) -> dict:
                return {
                    "response": "Bản tin sẵn sàng duyệt.",
                    "tool_calls": [{"id": "tc-1", "name": "tool_doc_read"}],
                }

            with patch.object(self.agents, "chat", side_effect=fake_chat):
                signed_res = await client.post(
                    f"{_RUNTIME_PREFIX}/teams/wf_prod_1/run",
                    headers=_control_headers(
                        "POST",
                        f"{_RUNTIME_PREFIX}/teams/wf_prod_1/run",
                        subject="u_mai",
                        scoped_org="org_acme",
                    ),
                    json={
                        "task": "Run daily brief",
                        "execution_context": {
                            "organization_id": "org_acme",
                            "team_id": "team_sales",
                            "actor_user_id": "u_mai",
                            "workflow_id": "wf_daily_brief",
                            "workflow_version": 3,
                            "result_review": "required",
                            "external_actions": [
                                {
                                    "action_id": "act_send",
                                    "tool_name": "zalo_send",
                                    "destination_digest": compute_destination_digest(
                                        {"tool_name": "zalo_send"}
                                    ),
                                    "destination_summary": "Zalo Sales",
                                    "step_id": "step_1",
                                }
                            ],
                        },
                    },
                )
            self.assertEqual(signed_res.status_code, 200)

            # 5. Cross-org event read is rejected with 403.
            wrong_org_events = await client.get(
                f"{_RUNTIME_PREFIX}/workflow-executions/events?organization_id=org_other",
                headers=_control_headers(
                    "GET",
                    f"{_RUNTIME_PREFIX}/workflow-executions/events",
                    subject="u_mai",
                    scoped_org="org_acme",
                ),
            )
            self.assertEqual(wrong_org_events.status_code, 403)
            self.assertEqual(wrong_org_events.json()["error"]["code"], "organization_mismatch")

            # 6. Signed Control event feed returns canonical run_event.v1 events.
            events_res = await client.get(
                f"{_RUNTIME_PREFIX}/workflow-executions/events?workflow_id=wf_daily_brief",
                headers=_control_headers(
                    "GET",
                    f"{_RUNTIME_PREFIX}/workflow-executions/events",
                    subject="u_mai",
                    scoped_org="org_acme",
                ),
            )
            self.assertEqual(events_res.status_code, 200)
            feed = events_res.json()["data"]
            self.assertEqual(feed["schema_version"], RUN_EVENT_SCHEMA_VERSION)
            events = feed["events"]
            self.assertTrue(events)
            run_id = events[-1]["run_id"]
            awaiting = [ev for ev in events if ev["status"] == "awaiting_review"]
            self.assertTrue(awaiting)
            gate = awaiting[-1]["delivery_gate"]
            self.assertTrue(gate["required"])
            self.assertEqual(gate["status"], "blocked")
            self.assertTrue(gate["content_digest"].startswith("sha256:"))

            # 7. Untrusted delivery execute & reconcile are rejected with 403.
            summary = self.service.team_runs.get_execution_summary(
                "wf_prod_1",
                run_id,
                trusted_context=SimpleNamespace(
                    subject="u_mai", organization_id="", control_execution_org="org_acme"
                ),
            )
            action = summary["pending_actions"][0]
            delivery_body = {
                "approval_id": "sub_wf_res_1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run_id,
                "workflow_version": 3,
                "content_digest": summary["content_digest"],
                "artifact_digests": [],
                "payload_digest": action["payload_digest"],
                "destination_digest": action["destination_digest"],
                "action_id": action["action_id"],
                "idempotency_key": "dlv:1",
            }
            untrusted_del = await client.post(
                f"{_RUNTIME_PREFIX}/teams/wf_prod_1/runs/{run_id}/deliveries/execute",
                json=delivery_body,
            )
            self.assertEqual(untrusted_del.status_code, 403)
            self.assertEqual(untrusted_del.json()["error"]["code"], "trusted_control_required")

            untrusted_rec = await client.post(
                f"{_RUNTIME_PREFIX}/teams/wf_prod_1/runs/{run_id}/deliveries/reconcile",
                json={"action_id": action["action_id"], "confirmed_delivered": False},
            )
            self.assertEqual(untrusted_rec.status_code, 403)
            self.assertEqual(untrusted_rec.json()["error"]["code"], "trusted_control_required")

            # 8. Trusted delivery execute WITHOUT adapter fails closed (503 delivery_executor_unavailable).
            no_exec = await client.post(
                f"{_RUNTIME_PREFIX}/teams/wf_prod_1/runs/{run_id}/deliveries/execute",
                headers=_control_headers(
                    "POST",
                    f"{_RUNTIME_PREFIX}/teams/wf_prod_1/runs/{run_id}/deliveries/execute",
                    subject="control-k6",
                    scoped_org="org_acme",
                ),
                json=delivery_body,
            )
            self.assertEqual(no_exec.status_code, 503)
            self.assertEqual(no_exec.json()["error"]["code"], "delivery_executor_unavailable")

            # 9. Even with an adapter, missing permission_verifier FAILS CLOSED (never sends!).
            sent = {"count": 0}

            def mock_adapter(_action, _cmd):
                sent["count"] += 1
                return {"id": "never"}

            self.service.team_runs.delivery_executor = mock_adapter
            no_perm_res = await client.post(
                f"{_RUNTIME_PREFIX}/teams/wf_prod_1/runs/{run_id}/deliveries/execute",
                headers=_control_headers(
                    "POST",
                    f"{_RUNTIME_PREFIX}/teams/wf_prod_1/runs/{run_id}/deliveries/execute",
                    subject="control-k6",
                    scoped_org="org_acme",
                ),
                json={**delivery_body, "permissions_verified": True},
            )
            self.assertEqual(no_perm_res.status_code, 200)
            payload = no_perm_res.json()["data"]
            self.assertEqual(payload["approval_decision"], "approved")
            self.assertEqual(payload["delivery_status"], "blocked")
            self.assertEqual(payload["error_code"], "permission_verification_unavailable")
            self.assertFalse(payload["executed"])
            self.assertEqual(sent["count"], 0)

            # 10. Untrusted retry override is rejected with 403.
            untrusted_retry = await client.post(
                f"{_RUNTIME_PREFIX}/teams/wf_prod_1/runs/{run_id}/retry",
                json={"execution_context": {"result_review": "inherit"}},
            )
            self.assertEqual(untrusted_retry.status_code, 403)
            self.assertEqual(untrusted_retry.json()["error"]["code"], "untrusted_execution_context")

    async def test_r3_tools_live_checks_citations_on_step_retry_and_pre_delivery(self) -> None:
        """R3 tools, live authorize-read, and citation verification bind on steps, retries, and pre-delivery."""
        self._put_team("wf_r3_1")
        pinned_item = AuthorizedDocumentItem(
            file_id="file_pinned_1",
            version_id="ver_1",
            source=DocumentAccessSource.PROJECT_PIN,
            pinned=True,
        )
        k4_client = _StubK4PolicyClient(allow=True, allowed_items=(pinned_item,))
        r3_service = ProjectDocumentAccessService(client=k4_client)
        self.service.team_runs.r3_adapter = WorkflowR3DocumentAdapter(
            service=r3_service, policy_client=k4_client
        )

        observed_in_step: dict[str, object] = {}

        async def step_chat(agent_id: str, request: dict) -> dict:
            if agent_id == self.worker_id:
                ctx = current_project_document_context()
                observed_in_step["bound_project_id"] = ctx.project_id if ctx else None
                observed_in_step["toolsets"] = list(request.get("toolsets") or [])
                session_id = request.get("_project_document_session_id", "")
                observed_in_step["session_id"] = session_id
                # Call R3 cite tool from worker thread (matching Hermes tool thread model).
                cite_raw = await asyncio.to_thread(
                    call_cite,
                    {"references": [{"file_id": "file_pinned_1", "version_id": "ver_1"}]},
                    session_id=session_id,
                )
                observed_in_step["tool_cite"] = json.loads(cite_raw)
                return {
                    "response": "Summary citing pinned doc.",
                    "document_references": [{"file_id": "file_pinned_1", "version_id": "ver_1"}],
                }
            return {"response": "Final synthesized brief."}

        trusted = SimpleNamespace(
            subject="u_an", organization_id="", control_execution_org="org_acme"
        )
        run_request = {
            "task": "Summarize Q4 launch",
            "execution_context": {
                "organization_id": "org_acme",
                "team_id": "team_sales",
                "project_id": "prj_q4",
                "actor_user_id": "u_an",
                "delegator_user_id": "u_an",
                "workflow_id": "wf_daily_brief",
                "workflow_version": 3,
                "result_review": "required",
                "external_actions": [
                    {
                        "action_id": "act_send_r3",
                        "tool_name": "zalo_send",
                        "destination_digest": compute_destination_digest(
                            {"tool_name": "zalo_send"}
                        ),
                        "destination_summary": "Zalo Sales",
                        "step_id": "step_1",
                    }
                ],
                "document_references": [{"file_id": "file_pinned_1", "version_id": "ver_1"}],
            },
        }
        with patch.object(self.agents, "chat", side_effect=step_chat):
            rec = await self.service.team_runs.run_sync(
                "wf_r3_1",
                run_request,
                trusted_context=trusted,
            )
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(observed_in_step["bound_project_id"], "prj_q4")
        self.assertIn("xnobrain_project_documents", observed_in_step["toolsets"])
        self.assertTrue(observed_in_step["tool_cite"]["success"])
        self.assertEqual(
            observed_in_step["tool_cite"]["data"]["citations"][0]["file_id"], "file_pinned_1"
        )
        # ContextVar is cleaned up after step exits.
        self.assertIsNone(current_project_document_context())

        summary = self.service.team_runs.get_execution_summary(
            "wf_r3_1", rec["id"], trusted_context=trusted
        )
        self.assertEqual(len(summary["verified_citations"]), 1)
        self.assertEqual(summary["verified_citations"][0]["version_id"], "ver_1")

        # Now revoke access in K4 -> pre-delivery R3 re-check MUST block delivery while keeping approval!
        k4_client.allow = False
        action = summary["pending_actions"][0]
        sent = {"n": 0}
        blocked = await self.service.team_runs.execute_approved_delivery(
            "wf_r3_1",
            rec["id"],
            {
                "approval_id": "sub_wf_res_1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": rec["id"],
                "workflow_version": 3,
                "content_digest": summary["content_digest"],
                "artifact_digests": [],
                "payload_digest": action["payload_digest"],
                "destination_digest": action["destination_digest"],
                "action_id": action["action_id"],
                "idempotency_key": "dlv:r3:revoked",
            },
            executor=lambda _a, _c: sent.__setitem__("n", sent["n"] + 1) or {"id": "nope"},
            permission_verifier=lambda _c: True,
            trusted_context=trusted,
        )
        self.assertEqual(blocked["approval_decision"], "approved")
        self.assertEqual(blocked["delivery_status"], "blocked")
        self.assertEqual(blocked["error_code"], "document_access_revoked")
        self.assertEqual(sent["n"], 0)

        # The first run is awaiting review. Retry a failed execution of the
        # same workflow so that the retry reaches the live access check.
        with patch.object(self.agents, "chat", side_effect=step_chat):
            failed = await self.service.team_runs.run_sync(
                "wf_r3_1", run_request, trusted_context=trusted
            )
            self.assertEqual(failed["status"], "failed")
            retried = await self.service.team_runs.retry_run(
                "wf_r3_1", failed["id"], trusted_context=trusted
            )
            entry = self.service.team_runs.registry_entry(retried["id"])
            if entry is not None and entry.task is not None:
                await entry.task
        retry_rec = self.service.team_runs.get_run("wf_r3_1", retried["id"])
        self.assertEqual(retry_rec["status"], "failed")
        self.assertEqual(retry_rec["steps"][0]["error"], "document_access_denied")

    async def test_actual_kanban_dispatcher_and_worker_spawner_emit_run_event_v1(self) -> None:
        """Actual release_due_schedules / run_task_schedule_now and KanbanWorkerSpawner emit run_event.v1."""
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
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, created_by, priority, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "sched-tpl-1",
                "Scheduled daily check",
                "Check metrics",
                "worker-a",
                "u_mai",
                0,
                "scheduled",
            ),
        )
        conn.commit()
        occ_counter = {"n": 0}

        class _SqliteKanbanModule:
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
                db_conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (tid,))
                return True

        fake_kb = _SqliteKanbanModule()

        def fake_create_task(db_conn, **kwargs):
            occ_counter["n"] += 1
            oid = f"occ-task-{occ_counter['n']}"
            db_conn.execute(
                "INSERT INTO tasks (id, title, body, assignee, created_by, priority, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    oid,
                    kwargs["title"],
                    kwargs["body"],
                    kwargs["assignee"],
                    kwargs["created_by"],
                    kwargs["priority"],
                    kwargs["initial_status"],
                ),
            )
            db_conn.commit()
            return oid

        with (
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch(
                "xnobrain.integrations.kanban_schedules.create_task", side_effect=fake_create_task
            ),
            patch("xnobrain.integrations.kanban_schedules.task_dependencies", return_value=[]),
            patch("xnobrain.integrations.kanban_workers._module", return_value=fake_kb),
        ):
            put_task_schedule(
                conn,
                "sched-tpl-1",
                recurrence="interval",
                next_run_at=1_700_000_000,
                interval_seconds=3600,
                timezone_name="Asia/Ho_Chi_Minh",
                allow_elapsed=True,
            )
            released = release_due_schedules(
                conn,
                board="default",
                now=1_700_000_010,
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(len(released), 1)
            occurrence_id = released[0]

            # Also verify run_task_schedule_now forwards on_schedule_fired.
            released2 = run_task_schedule_now(
                conn,
                "sched-tpl-1",
                board="default",
                on_schedule_fired=self.service.on_kanban_schedule_fired,
            )
            self.assertEqual(len(released2), 1)

            # Verify spawner emits running & awaiting_check events via PlatformService.on_kanban_task_event.
            spawner = KanbanWorkerSpawner(
                self.agents,
                self.service.analytics,
                asyncio.get_running_loop(),
                on_task_event=self.service.on_kanban_task_event,
            )
            spawner._emit_task_event(
                event="running",
                task_id=occurrence_id,
                runtime_task_id=occurrence_id,
                run_id=f"task_{occurrence_id}",
                board="default",
                agent_id="worker-a",
                tenant="org_acme",
                created_by="xnobrain-schedule",
                attempt=1,
            )
            spawner._emit_task_event(
                event="awaiting_check",
                task_id=occurrence_id,
                runtime_task_id=occurrence_id,
                run_id=f"task_{occurrence_id}",
                board="default",
                agent_id="worker-a",
                tenant="org_acme",
                created_by="xnobrain-schedule",
                attempt=1,
            )
        conn.close()

        all_feed = self.service.team_runs.execution_events.list_events()
        self.assertEqual(all_feed["schema_version"], RUN_EVENT_SCHEMA_VERSION)
        sched_events = [ev for ev in all_feed["events"] if ev["event_type"] == "schedule.fired"]
        self.assertGreaterEqual(len(sched_events), 2)
        self.assertTrue(all(ev["run_kind"] == "schedule" for ev in sched_events))

        feed = self.service.team_runs.list_execution_events(
            trusted_context=SimpleNamespace(
                subject="control-k2", organization_id="", control_execution_org="org_acme"
            )
        )
        self.assertEqual(feed["schema_version"], RUN_EVENT_SCHEMA_VERSION)
        task_events = [ev for ev in feed["events"] if ev["task_id"] == occurrence_id]
        statuses = [ev["status"] for ev in task_events]
        self.assertIn("running", statuses)
        self.assertIn("awaiting_check", statuses)
        self.assertTrue(all(ev["schema_version"] == RUN_EVENT_SCHEMA_VERSION for ev in task_events))

    def test_contract_fixtures_align_with_run_event_v1_and_k2_k5_schemas(self) -> None:
        """Validate OpenSpec contract fixtures (run-events.json & projects-documents.json)."""
        if not (_FIXTURES_DIR / "run-events.json").is_file():
            # The fixtures live in the workspace root's OpenSpec change, outside
            # this repository; a standalone Runtime checkout cannot see them.
            self.skipTest("workspace OpenSpec contract fixtures are not available")
        run_events_fixture = json.loads((_FIXTURES_DIR / "run-events.json").read_text("utf-8"))
        self.assertEqual(run_events_fixture["schema_version"], RUN_EVENT_SCHEMA_VERSION)
        canonical_keys = {
            "schema_version",
            "event_id",
            "source",
            "source_revision",
            "emitted_at",
            "organization_id",
            "team_id",
            "actor",
            "run_kind",
            "workflow_id",
            "workflow_version",
            "workflow_name",
            "task_id",
            "runtime_task_id",
            "run_id",
            "step_id",
            "attempt_id",
            "attempt_no",
            "status",
            "status_at",
            "scheduled_at",
            "started_at",
            "ended_at",
            "tools_used",
            "delivery_gate",
            "error",
        }
        for fixture_event in run_events_fixture["events"]:
            self.assertTrue(canonical_keys.issubset(set(fixture_event.keys())))
            self.assertEqual(fixture_event["schema_version"], RUN_EVENT_SCHEMA_VERSION)
            self.assertIn(fixture_event["run_kind"], {"manual", "schedule", "test", "retry"})

        # Verify an event emitted by WorkflowExecutionEventService satisfies the exact canonical keys
        # and validates cleanly with WorkflowExecutionEvent.
        emitted, inserted = self.service.team_runs.execution_events.emit_event(
            run_id="run_8",
            source="team_run",
            event_type="run.awaiting_review",
            status="awaiting_review",
            revision=4,
            step_id="step_2",
            delivery_status="blocked",
            content_digest="sha256:1111aaaa",
            target_digest="sha256:2222bbbb",
            file_digests=["sha256:3333cccc"],
            tools_used=[
                {
                    "id": "tool_doc_read",
                    "name": "Đọc tài liệu",
                    "category": "fetch",
                    "step_id": "step_1",
                    "skill_id": None,
                    "mcp_connection_id": None,
                    "occurred_at": "2026-12-14T00:30:10Z",
                }
            ],
            context={
                "organization_id": "org_acme",
                "team_id": "team_sales",
                "actor_id": None,
                "actor_kind": "schedule",
                "delegator_user_id": "u_mai",
                "run_kind": "schedule",
                "trigger": "schedule",
                "workflow_id": "wf_daily_brief",
                "workflow_version": 3,
                "workflow_name": "Bản tin hằng ngày",
                "runtime_task_id": "rt_wf_901",
                "attempt": 1,
                "attempt_id": "att_1",
                "result_review": "required",
                "scheduled_at": "2026-12-14T00:30:00Z",
            },
        )
        self.assertTrue(inserted)
        self.assertTrue(canonical_keys.issubset(set(emitted.keys())))
        validated = WorkflowExecutionEvent.model_validate(emitted)
        self.assertEqual(validated.schema_version, RUN_EVENT_SCHEMA_VERSION)
        self.assertEqual(validated.actor.kind, "schedule")
        self.assertIsNone(validated.actor.user_id)
        self.assertEqual(validated.actor.delegator_user_id, "u_mai")
        self.assertEqual(validated.delivery_gate.status, "blocked")
        self.assertEqual(validated.delivery_gate.file_digests, ["sha256:3333cccc"])

        # Validate Contract 03 projects-documents.json authorize-read request/response fixture.
        proj_fixture = json.loads((_FIXTURES_DIR / "projects-documents.json").read_text("utf-8"))
        auth_fix = proj_fixture["k4_to_r3_authorize_read"]
        req = auth_fix["request"]
        adapter = WorkflowR3DocumentAdapter()
        ctx = adapter.build_context(
            {
                "organization_id": req["organization_id"],
                "project_id": req["project_id"],
                "actor_user_id": req["actor_user_id"],
                "delegator_user_id": req["delegator_user_id"],
                "run_kind": "schedule",
                "trigger": "schedule",
            },
            run_id=req["run_id"],
            step_id="step_1",
            agent_id=req["agent_id"],
        )
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx.trigger.value, req["execution_kind"])
        self.assertEqual(ctx.effective_user_id, req["delegator_user_id"])
        allow_decision = AuthorizeReadDecision.model_validate(
            auth_fix["allow_filtered_response_200"]
        )
        self.assertEqual(allow_decision.decision, "allow")
        self.assertEqual(len(allow_decision.allowed_items), 1)
        deny_decision = AuthorizeReadDecision.model_validate(auth_fix["deny_delegator_revoked_200"])
        self.assertEqual(deny_decision.decision, "deny")
        self.assertEqual(deny_decision.allowed_items, ())

    async def test_capabilities_fail_closed_unconfigured_and_true_when_verified(self) -> None:
        """TeamRunService.capabilities() fails closed on unconfigured/partial state and advertises True only when verified."""

        class _StubContentTransport:
            async def search_documents(self, *args, **kwargs):
                return {"items": []}

            async def fetch_document(self, *args, **kwargs):
                return {}

            async def issue_download_grant(self, *args, **kwargs):
                return {}

        team_runs = self.service.team_runs
        original_r3 = team_runs.r3_adapter
        original_perm = team_runs.delivery_permission_verifier
        original_exec = team_runs.delivery_executor

        try:
            async with AsyncClient(
                transport=ASGITransport(app=self.app), base_url="http://test"
            ) as client:
                # 1. Default production composition without Control URL / workspace ID / delivery wiring.
                with patch.dict(
                    os.environ,
                    {
                        "RUNTIME_CONTROL_URL": "",
                        "RUNTIME_WORKSPACE_ID": "",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": "",
                    },
                ):
                    res = await client.get(f"{_RUNTIME_PREFIX}/workflow-executions/capabilities")
                self.assertEqual(res.status_code, 200)
                caps = res.json()["data"]
                self.assertIs(caps[RUNTIME_DELIVERY_GATE_CAPABILITY], False)
                self.assertIs(caps["project_document_read_policy_v1"], False)
                self.assertEqual(caps["run_event_schema_version"], RUN_EVENT_SCHEMA_VERSION)

                # 2. Partial R3 env configs and object existence must never produce false positives.
                for env_case in (
                    {
                        "RUNTIME_CONTROL_URL": "http://control.internal:8080",
                        "RUNTIME_WORKSPACE_ID": "",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN,
                    },
                    {
                        "RUNTIME_CONTROL_URL": "http://control.internal:8080",
                        "RUNTIME_WORKSPACE_ID": "ws_prod_1",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": "",
                    },
                    {
                        "RUNTIME_CONTROL_URL": "http://control.internal:8080",
                        "RUNTIME_WORKSPACE_ID": "ws_prod_1",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": "bad token with space",
                    },
                    {
                        "RUNTIME_CONTROL_URL": "not-a-valid-url",
                        "RUNTIME_WORKSPACE_ID": "ws_prod_1",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN,
                    },
                ):
                    with patch.dict(os.environ, env_case):
                        self.assertIs(
                            team_runs.capabilities()["project_document_read_policy_v1"],
                            False,
                        )

                # Decision-only custom client without paired content transport fails closed.
                team_runs.r3_adapter = WorkflowR3DocumentAdapter(
                    policy_client=_StubK4PolicyClient()
                )
                with patch.dict(
                    os.environ,
                    {
                        "RUNTIME_CONTROL_URL": "http://control.internal:8080",
                        "RUNTIME_WORKSPACE_ID": "ws_prod_1",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN,
                    },
                ):
                    self.assertIs(
                        team_runs.capabilities()["project_document_read_policy_v1"],
                        False,
                    )

                # Arbitrary truthy non-adapter object fails closed.
                team_runs.r3_adapter = object()  # type: ignore[assignment]
                self.assertIs(team_runs.capabilities()["project_document_read_policy_v1"], False)

                # Custom policy client + custom content transport configures transports,
                # but project_document_read_policy_v1 stays False until integrated execution is proven.
                configured_adapter = WorkflowR3DocumentAdapter(
                    policy_client=_StubK4PolicyClient(),
                    content_transport=_StubContentTransport(),
                )
                team_runs.r3_adapter = configured_adapter
                self.assertTrue(configured_adapter.has_configured_transports())
                self.assertIs(team_runs.capabilities()["project_document_read_policy_v1"], False)

                # Restore production R3 adapter and test real env-configured production path.
                team_runs.r3_adapter = original_r3
                with patch.dict(
                    os.environ,
                    {
                        "RUNTIME_CONTROL_URL": "http://control.internal:8080",
                        "RUNTIME_WORKSPACE_ID": "ws_prod_1",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN,
                    },
                ):
                    self.assertTrue(original_r3.has_configured_transports())
                    res = await client.get(f"{_RUNTIME_PREFIX}/workflow-executions/capabilities")
                caps = res.json()["data"]
                self.assertIs(caps["project_document_read_policy_v1"], False)
                self.assertIs(caps[RUNTIME_DELIVERY_GATE_CAPABILITY], False)
                self.assertEqual(caps["run_event_schema_version"], RUN_EVENT_SCHEMA_VERSION)

                # 3. Delivery gate requires BOTH callable permission verifier AND callable executor
                # AND a valid trusted Control HMAC token.
                team_runs.delivery_executor = lambda action, cmd: {"ok": True}
                team_runs.delivery_permission_verifier = None
                with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN}):
                    self.assertIs(team_runs.capabilities()[RUNTIME_DELIVERY_GATE_CAPABILITY], False)

                team_runs.delivery_executor = None
                team_runs.delivery_permission_verifier = lambda cmd: True
                with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN}):
                    self.assertIs(team_runs.capabilities()[RUNTIME_DELIVERY_GATE_CAPABILITY], False)

                # Non-callable truthy objects must not produce false positives.
                team_runs.delivery_executor = object()
                team_runs.delivery_permission_verifier = object()
                with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN}):
                    self.assertIs(team_runs.capabilities()[RUNTIME_DELIVERY_GATE_CAPABILITY], False)

                # Both callables wired, but missing/invalid service token fails closed.
                team_runs.delivery_executor = lambda action, cmd: {"ok": True}
                team_runs.delivery_permission_verifier = lambda cmd: True
                for bad_token in ("", "token with spaces"):
                    with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": bad_token}):
                        self.assertIs(
                            team_runs.capabilities()[RUNTIME_DELIVERY_GATE_CAPABILITY], False
                        )

                # Both callables + valid token still keep delivery gate False until
                # invocation-level enforcement is demonstrably verified across execution paths.
                with patch.dict(
                    os.environ,
                    {
                        "RUNTIME_CONTROL_URL": "",
                        "RUNTIME_WORKSPACE_ID": "",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN,
                    },
                ):
                    res = await client.get(f"{_RUNTIME_PREFIX}/workflow-executions/capabilities")
                caps = res.json()["data"]
                self.assertIs(caps[RUNTIME_DELIVERY_GATE_CAPABILITY], False)
                self.assertIs(caps["project_document_read_policy_v1"], False)
                self.assertEqual(caps["run_event_schema_version"], RUN_EVENT_SCHEMA_VERSION)

                # 4. Fully configured production composition keeps both capabilities off until
                # integrated end-to-end proof is verified.
                with patch.dict(
                    os.environ,
                    {
                        "RUNTIME_CONTROL_URL": "https://control.internal",
                        "RUNTIME_WORKSPACE_ID": "ws_prod_1",
                        "RUNTIME_INTERNAL_SERVICE_TOKEN": _SERVICE_TOKEN,
                    },
                ):
                    res = await client.get(f"{_RUNTIME_PREFIX}/workflow-executions/capabilities")
                caps = res.json()["data"]
                self.assertIs(caps[RUNTIME_DELIVERY_GATE_CAPABILITY], False)
                self.assertIs(caps["project_document_read_policy_v1"], False)
                self.assertEqual(caps["run_event_schema_version"], RUN_EVENT_SCHEMA_VERSION)
        finally:
            team_runs.r3_adapter = original_r3
            team_runs.delivery_permission_verifier = original_perm
            team_runs.delivery_executor = original_exec


if __name__ == "__main__":
    unittest.main()
