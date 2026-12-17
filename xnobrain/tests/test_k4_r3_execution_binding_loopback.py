"""Integrated K4/R3 execution binding, activation ack, Kanban auth, retry, and queued context tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import httpx

from xnobrain.integrations.project_document_access import (
    ControlProjectDocumentClient,
    ControlProjectDocumentContentTransport,
)
from xnobrain.integrations.project_document_kanban import (
    build_worker_context,
)
from xnobrain.integrations.workflow_r3_adapter import WorkflowR3DocumentAdapter
from xnobrain.models.kanban import KanbanTaskCreate
from xnobrain.models.project_documents import (
    DocumentAccessError,
    DocumentReadAction,
    ExecutionTrigger,
    ProjectDocumentContext,
)
from xnobrain.repositories.files import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.services.team_runs import TeamRunService
from xnobrain.services.workflow_execution_events import normalize_execution_context
from xnobrain.trusted_context import (
    TrustedRequestContext,
    control_execution_org_signature,
    is_control_execution_route,
    verify_control_execution_org,
)


class TestK4R3ExecutionBindingUnit(unittest.IsolatedAsyncioTestCase):
    """Focused Runtime tests for K4/R3 re-review P0-P1 fixes."""

    def test_kanban_task_create_route_allowlisted_and_signed(self) -> None:
        path = "/xnobrain/api/runtime/v1/kanban/boards/brain/tasks"
        self.assertTrue(is_control_execution_route("POST", path))
        self.assertFalse(is_control_execution_route("GET", path))
        self.assertFalse(
            is_control_execution_route("POST", "/xnobrain/api/runtime/v1/kanban/boards/../x/tasks")
        )
        token = "runtime-shared-secret"
        sig = control_execution_org_signature(token, "POST", path, "u_an", "ten_1", "", "org_acme")
        self.assertEqual(
            verify_control_execution_org(token, "POST", path, "u_an", "ten_1", "", "org_acme", sig),
            "org_acme",
        )
        # KanbanTaskCreate model accepts execution_context + binding_id + attempt.
        model = KanbanTaskCreate.model_validate(
            {
                "title": "Analyze Q4 report",
                "description": "Use pinned docs",
                "execution_context": {
                    "org_id": "org_acme",
                    "project_id": "prj_q4",
                    "binding_id": "peb_1",
                    "attempt": 1,
                },
            }
        )
        self.assertIsNotNone(model.execution_context)
        self.assertEqual(model.execution_context["binding_id"], "peb_1")

    def test_kanban_raw_run_id_matches_control_without_task_prefix(self) -> None:
        ctx, _ = build_worker_context(
            {
                "organization_id": "org_acme",
                "project_id": "prj_q4",
                "actor_user_id": "u_an",
                "delegation_id": "peb_raw_1",
                "execution_kind": "brain_task",
                "attempt": 2,
            },
            task_id="rt_task_42",
            agent_id="brain",
            board="brain",
            attempt=2,
        )
        self.assertEqual(ctx.run_id, "rt_task_42")
        self.assertEqual(ctx.binding_id, "peb_raw_1")
        self.assertEqual(ctx.delegation_id, "peb_raw_1")
        self.assertEqual(ctx.attempt, 2)

    def test_manual_top_level_context_with_matching_document_access_context(self) -> None:
        adapter = WorkflowR3DocumentAdapter()
        run_ctx = {
            "org_id": "org_acme",
            "team_id": "team_sales",
            "actor_id": "u_an",
            "project_id": "prj_q4",
            "project_task_id": "ptask_1",
            "delegation_id": "peb_manual_1",
            "binding_id": "peb_manual_1",
            "execution_kind": "workflow_run_manual",
            "attempt": 1,
            "workflow_id": "wf_1",
            "document_access_context": {
                "execution_kind": "workflow_run_manual",
                "organization_id": "org_acme",
                "project_id": "prj_q4",
                "binding_id": "peb_manual_1",
                "delegation_id": "peb_manual_1",
                "actor_user_id": "u_an",
                "attempt": 1,
            },
        }
        ctx = adapter.build_context(
            run_ctx,
            run_id="run_manual_1",
            step_id="step-1",
            agent_id="agt_1",
            attempt=1,
        )
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(ctx.project_id, "prj_q4")
        self.assertEqual(ctx.project_task_id, "ptask_1")
        self.assertEqual(ctx.binding_id, "peb_manual_1")
        self.assertEqual(ctx.delegation_id, "peb_manual_1")
        self.assertEqual(ctx.trigger, ExecutionTrigger.WORKFLOW_RUN_MANUAL)

        # Tampering nested binding_id fails closed.
        tampered = {
            **run_ctx,
            "document_access_context": {
                **run_ctx["document_access_context"],
                "binding_id": "peb_other",
            },
        }
        with self.assertRaises(ServiceError):
            adapter.build_context(
                tampered,
                run_id="run_manual_1",
                step_id="step-1",
                agent_id="agt_1",
                attempt=1,
            )

    def test_schedule_delegator_never_falls_back_to_actor(self) -> None:
        ctx = normalize_execution_context(
            {
                "org_id": "org_acme",
                "actor_id": "u_should_not_fallback",
                "trigger": "schedule",
                "run_kind": "scheduled",
                "execution_kind": "workflow_run_schedule",
            }
        )
        self.assertIsNone(ctx.get("delegator_user_id"))
        self.assertEqual(ctx["run_kind"], "schedule")

    async def test_retry_preserves_schedule_vs_manual_and_restores_queued_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = FileRepository(root, root / "profiles")

            class _StubUpdates:
                def require_dispatch(self) -> None:
                    return None

            class _StubPlatform:
                def __init__(self, r: FileRepository) -> None:
                    self.repository = r
                    self.runtime_updates = _StubUpdates()
                    self.conversation_runs = None
                    self.run_admission = None
                    self.team = {
                        "id": "team_sched",
                        "name": "Scheduled Team",
                        "enabled": True,
                        "orchestrator_id": "agt_1",
                        "members": [{"agent_id": "agt_1", "role": "worker", "enabled": True}],
                        "workflow": [
                            {
                                "id": "s1",
                                "agent_id": "agt_1",
                                "role": "worker",
                                "task": "Run",
                                "needs": [],
                                "allowed_tools": [],
                                "skills": [],
                            }
                        ],
                    }

                def get_team(self, team_id: str) -> dict:
                    return dict(self.team)

                def _build_team_workflow(self, team: dict, body: dict) -> list[dict]:
                    return list(team["workflow"])

            class _StubAgents:
                async def chat(self, agent_id: str, request: dict) -> dict:
                    return {"response": "ok"}

            platform = _StubPlatform(repo)
            svc = TeamRunService(repo, _StubAgents(), platform)

            # Seed a completed scheduled run state and retry it.
            orig_run_id = "run_sched_orig"
            repo.put_team_run(
                {
                    "id": orig_run_id,
                    "team_id": "team_sched",
                    "orchestrator_id": "agt_1",
                    "status": "failed",
                    "task": "Scheduled brief",
                    "steps": [],
                }
            )
            svc.execution_events.register_run(
                run_id=orig_run_id,
                team_id="team_sched",
                context={
                    "org_id": "org_acme",
                    "team_id": "team_sales",
                    "actor_id": None,
                    "delegator_user_id": "u_delegator",
                    "project_id": "prj_q4",
                    "binding_id": "peb_sched_1",
                    "delegation_id": "peb_sched_1",
                    "execution_kind": "workflow_run_schedule",
                    "run_kind": "schedule",
                    "trigger": "schedule",
                    "workflow_id": "wf_sched",
                    "attempt": 1,
                },
                workflow_steps=platform.team["workflow"],
                status="failed",
                created_at="2026-12-14T00:00:00Z",
            )
            trusted = TrustedRequestContext(
                subject="u_operator",
                tenant_id="ten_1",
                organization_id="",
                control_execution_org="org_acme",
            )
            # Attach RunAdmissionService so enqueue_team persists execution_context!
            admission = RunAdmissionService(platform)
            platform.run_admission = admission
            platform.team_runs = svc

            retry_rec = await svc.retry_run(
                "team_sched",
                orig_run_id,
                body={"execution_context": {"binding_id": "peb_sched_2"}},
                trusted_context=trusted,
            )
            retry_id = retry_rec["id"]
            saved_ctx = svc._run_contexts[retry_id]
            self.assertEqual(saved_ctx["execution_kind"], "workflow_run_schedule")
            self.assertIsNone(saved_ctx["actor_id"])
            self.assertEqual(saved_ctx["delegator_user_id"], "u_delegator")
            self.assertEqual(saved_ctx["binding_id"], "peb_sched_2")
            self.assertEqual(saved_ctx["attempt"], 2)

            # Simulate restart while queued: clear in-memory _run_contexts and verify queue payload holds it.
            svc._run_contexts.clear()
            pending_rows = admission.store.pending()
            self.assertEqual(len(pending_rows), 1)
            queued_ctx = pending_rows[0]["payload"].get("execution_context")
            self.assertIsInstance(queued_ctx, dict)
            self.assertEqual(queued_ctx["project_id"], "prj_q4")
            self.assertEqual(queued_ctx["binding_id"], "peb_sched_2")
            self.assertEqual(queued_ctx["execution_kind"], "workflow_run_schedule")
            self.assertEqual(queued_ctx["delegator_user_id"], "u_delegator")


class TestK4R3LiveControlLoopback(unittest.IsolatedAsyncioTestCase):
    """Live Go Control (PG17) <-> Python Runtime loopback for activation ack, read, schedule occurrences, and terminalize."""

    async def test_live_pg17_activation_ack_read_occurrences_and_terminalize(self) -> None:
        base_url = os.getenv("K4_R3_LOOPBACK_URL", "").strip()
        ws_id = os.getenv("K4_R3_LOOPBACK_WS_ID", "").strip()
        ws_token = os.getenv("K4_R3_LOOPBACK_WS_TOKEN", "").strip()
        org_id = os.getenv("K4_R3_LOOPBACK_ORG_ID", "").strip()
        project_id = os.getenv("K4_R3_LOOPBACK_PROJECT_ID", "").strip()
        actor_id = os.getenv("K4_R3_LOOPBACK_ACTOR_ID", "").strip()
        agent_id = os.getenv("K4_R3_LOOPBACK_AGENT_ID", "").strip() or "agt_1"
        brain_binding_id = os.getenv("K4_R3_LOOPBACK_BRAIN_BINDING_ID", "").strip()
        sched_binding_id = os.getenv("K4_R3_LOOPBACK_SCHED_BINDING_ID", "").strip()
        file_id = os.getenv("K4_R3_LOOPBACK_FILE_ID", "").strip()
        version_id = os.getenv("K4_R3_LOOPBACK_VERSION_ID", "").strip()
        if not base_url or not ws_token or not brain_binding_id:
            self.skipTest("K4_R3_LOOPBACK_* environment variables not set")

        client = ControlProjectDocumentClient(
            base_url=base_url,
            workspace_id=ws_id,
            service_token=ws_token,
        )
        transport = ControlProjectDocumentContentTransport.from_policy_client(client)

        brain_ctx = ProjectDocumentContext(
            organization_id=org_id,
            project_id=project_id,
            actor_user_id=actor_id,
            delegator_user_id=actor_id,
            agent_id=agent_id,
            trigger=ExecutionTrigger.BRAIN_TASK,
            run_id="raw_task_101",
            attempt=1,
            binding_id=brain_binding_id,
            delegation_id=brain_binding_id,
            session_id="kanban:brain:raw_task_101:att-1",
        )

        # 1. Pending binding is UNREADABLE before activation ack!
        dec_pending = await client.authorize_read(
            brain_ctx,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
            requested_version_ids={file_id: version_id},
        )
        self.assertEqual(dec_pending.decision, "deny")
        self.assertEqual(dec_pending.reason, "delegator_revoked")

        # 2. Activation ack against paused project fails closed!
        async with httpx.AsyncClient(trust_env=False) as ctl:
            r = await ctl.post(f"{base_url}/__test/phase", json={"phase": "paused"})
            self.assertEqual(r.status_code, 200)
        with self.assertRaises(DocumentAccessError):
            await client.activate_execution(brain_ctx)

        # Restore active phase -> activation ack succeeds with exact raw run_id!
        async with httpx.AsyncClient(trust_env=False) as ctl:
            r = await ctl.post(f"{base_url}/__test/phase", json={"phase": "active"})
            self.assertEqual(r.status_code, 200)

        confirmed = await client.activate_execution(brain_ctx)
        self.assertEqual(confirmed.binding_id, brain_binding_id)
        self.assertEqual(confirmed.run_id, "raw_task_101")

        # 3. After activation ack, authorize-read and content search/read succeed!
        dec_active = await client.authorize_read(
            confirmed,
            action=DocumentReadAction.DOWNLOAD,
            requested_file_ids=[file_id],
            requested_version_ids={file_id: version_id},
        )
        self.assertEqual(dec_active.decision, "allow")
        self.assertEqual(len(dec_active.allowed_items), 1)
        self.assertEqual(dec_active.allowed_items[0].file_id, file_id)
        self.assertEqual(dec_active.allowed_items[0].version_id, version_id)

        fetched = await transport.fetch_document(
            confirmed,
            item=dec_active.allowed_items[0],
            include_content=True,
        )
        self.assertEqual(fetched["file_id"], file_id)
        self.assertEqual(fetched["version_id"], version_id)
        self.assertIn("Q4", fetched["content"])

        # A previously allowed item must never act as a reusable capability.
        async with httpx.AsyncClient(base_url=base_url, trust_env=False) as admin:

            async def change(name, expected=200):
                resp = await admin.post(f"/__test/access/{name}")
                self.assertEqual(resp.status_code, expected, resp.text)
                if expected == 200:
                    return resp.json()

            binary = await change("rollback")

            async def check_binary():
                return await client.authorize_read(
                    confirmed,
                    action=DocumentReadAction.DOWNLOAD,
                    requested_file_ids=[binary["id"]],
                    requested_version_ids={binary["id"]: binary["version"]},
                )

            await change("team_library", 409)
            self.assertFalse((await check_binary()).allowed_items)
            await change("upgrade")
            await change("selected_folders")
            item = (await check_binary()).allowed_items[0]
            data, _, _ = await transport.download_document(confirmed, item=item)
            self.assertEqual(data.hex(), binary["hex"])
            for restrict, restore in [
                ("rollback", "upgrade"),
                ("leave", "rejoin"),
                ("project_only", "team_library"),
            ]:
                before = await change(restrict)
                self.assertFalse((await check_binary()).allowed_items)
                with self.assertRaises(DocumentAccessError):
                    await transport.download_document(confirmed, item=item)
                after = await change(restore)
                self.assertEqual(before["opens"], after["opens"])
                self.assertEqual((await check_binary()).allowed_items[0].file_id, binary["id"])

            before = await change("revoke")
            self.assertFalse((await check_binary()).allowed_items)
            with self.assertRaises(DocumentAccessError):
                await transport.download_document(confirmed, item=item)
            after = await change("project_only")
            self.assertEqual(before["opens"], after["opens"])
            await change("rollback")

        # 4. Wrong attempt on active binding is denied!
        wrong_attempt_ctx = confirmed.model_copy(update={"attempt": 2})
        dec_wrong_att = await client.authorize_read(
            wrong_attempt_ctx,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
        )
        self.assertEqual(dec_wrong_att.decision, "deny")

        # 5. Terminalize completion -> subsequent reads immediately denied!
        await client.terminalize_execution(confirmed, status="completed")
        dec_after_term = await client.authorize_read(
            confirmed,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
        )
        self.assertEqual(dec_after_term.decision, "deny")

        # 6. Scheduled occurrence 1 activates from parent schedule binding, reads, terminalizes,
        #    and occurrence 2 STILL activates cleanly from the same parent schedule binding!
        occ1_ctx = ProjectDocumentContext(
            organization_id=org_id,
            project_id=project_id,
            actor_user_id=None,
            delegator_user_id=actor_id,
            agent_id=agent_id,
            trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
            run_id="sched_occ_1",
            attempt=1,
            binding_id=sched_binding_id,
            delegation_id=sched_binding_id,
            schedule_task_id="sched_parent_task",
            session_id="kanban:wf:sched_occ_1:att-1",
        )
        occ1_confirmed = await client.activate_execution(
            occ1_ctx, schedule_task_id="sched_parent_task"
        )
        self.assertNotEqual(occ1_confirmed.binding_id, sched_binding_id)
        dec_occ1 = await client.authorize_read(
            occ1_confirmed,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
        )
        self.assertEqual(dec_occ1.decision, "allow")

        await client.terminalize_execution(occ1_confirmed, status="completed")
        dec_occ1_done = await client.authorize_read(
            occ1_confirmed,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
        )
        self.assertEqual(dec_occ1_done.decision, "deny")

        occ2_ctx = occ1_ctx.model_copy(
            update={"run_id": "sched_occ_2", "session_id": "kanban:wf:sched_occ_2:att-1"}
        )
        occ2_confirmed = await client.activate_execution(
            occ2_ctx, schedule_task_id="sched_parent_task"
        )
        self.assertNotEqual(occ2_confirmed.binding_id, occ1_confirmed.binding_id)
        dec_occ2 = await client.authorize_read(
            occ2_confirmed,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
        )
        self.assertEqual(dec_occ2.decision, "allow")

        # 7. Scheduled retry (attempt 2, child run_id, RootRunID=sched_occ_1, ScheduleTaskID)
        #    reads BEFORE async K5 ingestion AND after K5 is projected under root sched_occ_1!
        async with httpx.AsyncClient(trust_env=False) as ctl:
            r_sr2 = await ctl.post(
                f"{base_url}/__test/seed_retry_binding",
                json={
                    "execution_kind": "workflow_run_schedule",
                    "root_run_id": "sched_occ_1",
                    "workflow_id": "wf_sched_pg17",
                    "schedule_task_id": "sched_parent_task",
                    "attempt": 2,
                },
            )
            self.assertEqual(r_sr2.status_code, 200)
            sched_retry2_binding_id = r_sr2.json()["binding_id"]

        sched_retry2_ctx = ProjectDocumentContext(
            organization_id=org_id,
            project_id=project_id,
            actor_user_id=None,
            delegator_user_id=actor_id,
            agent_id=agent_id,
            trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
            run_id="sched_occ_1_retry_2",
            attempt=2,
            binding_id=sched_retry2_binding_id,
            delegation_id=sched_retry2_binding_id,
            schedule_task_id="sched_parent_task",
            session_id="kanban:wf:sched_occ_1_retry_2:att-2",
        )
        sr2_confirmed = await client.activate_execution(
            sched_retry2_ctx, schedule_task_id="sched_parent_task"
        )
        dec_sr2_pre = await client.authorize_read(
            sr2_confirmed,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
        )
        self.assertEqual(dec_sr2_pre.decision, "allow")

        async with httpx.AsyncClient(trust_env=False) as ctl:
            r = await ctl.post(
                f"{base_url}/__test/project_workflow_run",
                json={
                    "workflow_id": "wf_sched_pg17",
                    "run_id": "sched_occ_1",
                    "trigger_kind": "schedule",
                    "status": "running",
                    "last_attempt": 2,
                },
            )
            self.assertEqual(r.status_code, 200)
        dec_sr2_proj = await client.authorize_read(
            sr2_confirmed,
            action=DocumentReadAction.METADATA,
            requested_file_ids=[file_id],
        )
        self.assertEqual(dec_sr2_proj.decision, "allow")

        # 8. Consecutive manual retries (attempt 1 -> 2 -> 3) with K5 stored ONLY under root
        #    wf_man_root_1, including pre-projection reads, lagging K5, and grace expiration!
        man_att1_bid = os.getenv("K4_R3_LOOPBACK_MANUAL_ATT1_BINDING_ID", "").strip()
        if man_att1_bid:
            att1_ctx = ProjectDocumentContext(
                organization_id=org_id,
                project_id=project_id,
                actor_user_id=actor_id,
                delegator_user_id=actor_id,
                agent_id=agent_id,
                trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
                run_id="wf_man_root_1",
                attempt=1,
                binding_id=man_att1_bid,
                delegation_id=man_att1_bid,
                session_id="kanban:wf:wf_man_root_1:att-1",
            )
            att1_conf = await client.activate_execution(att1_ctx)
            # Read before K5 exists -> allowed within grace.
            dec_att1_pre = await client.authorize_read(
                att1_conf,
                action=DocumentReadAction.METADATA,
                requested_file_ids=[file_id],
            )
            self.assertEqual(dec_att1_pre.decision, "allow")

            # K5 marks attempt 1 failed under root_run_id -> attempt 1 denied immediately.
            async with httpx.AsyncClient(trust_env=False) as ctl:
                r = await ctl.post(
                    f"{base_url}/__test/project_workflow_run",
                    json={
                        "workflow_id": "wf_man_pg17",
                        "run_id": "wf_man_root_1",
                        "trigger_kind": "manual",
                        "status": "failed",
                        "last_attempt": 1,
                    },
                )
                self.assertEqual(r.status_code, 200)
            dec_att1_failed = await client.authorize_read(
                att1_conf,
                action=DocumentReadAction.METADATA,
                requested_file_ids=[file_id],
            )
            self.assertEqual(dec_att1_failed.decision, "deny")

            # Attempt 2 pre-dispatch + activation with child run_id wf_man_child_2
            # while K5 still holds attempt 1 failed.
            async with httpx.AsyncClient(trust_env=False) as ctl:
                r_m2 = await ctl.post(
                    f"{base_url}/__test/seed_retry_binding",
                    json={
                        "execution_kind": "workflow_run_manual",
                        "root_run_id": "wf_man_root_1",
                        "workflow_id": "wf_man_pg17",
                        "attempt": 2,
                    },
                )
                self.assertEqual(r_m2.status_code, 200)
                man_att2_bid = r_m2.json()["binding_id"]

            att2_ctx = att1_ctx.model_copy(
                update={
                    "run_id": "wf_man_child_2",
                    "attempt": 2,
                    "binding_id": man_att2_bid,
                    "delegation_id": man_att2_bid,
                    "session_id": "kanban:wf:wf_man_child_2:att-2",
                }
            )
            att2_conf = await client.activate_execution(att2_ctx)
            dec_att2_pre = await client.authorize_read(
                att2_conf,
                action=DocumentReadAction.METADATA,
                requested_file_ids=[file_id],
            )
            self.assertEqual(dec_att2_pre.decision, "allow")

            # K5 advances under root wf_man_root_1 to attempt 2 running, then failed.
            async with httpx.AsyncClient(trust_env=False) as ctl:
                r = await ctl.post(
                    f"{base_url}/__test/project_workflow_run",
                    json={
                        "workflow_id": "wf_man_pg17",
                        "run_id": "wf_man_root_1",
                        "trigger_kind": "retry",
                        "status": "running",
                        "last_attempt": 2,
                    },
                )
                self.assertEqual(r.status_code, 200)
            dec_att2_proj = await client.authorize_read(
                att2_conf,
                action=DocumentReadAction.METADATA,
                requested_file_ids=[file_id],
            )
            self.assertEqual(dec_att2_proj.decision, "allow")

            async with httpx.AsyncClient(trust_env=False) as ctl:
                r = await ctl.post(
                    f"{base_url}/__test/project_workflow_run",
                    json={
                        "workflow_id": "wf_man_pg17",
                        "run_id": "wf_man_root_1",
                        "trigger_kind": "retry",
                        "status": "failed",
                        "last_attempt": 2,
                    },
                )
                self.assertEqual(r.status_code, 200)
            dec_att2_failed = await client.authorize_read(
                att2_conf,
                action=DocumentReadAction.METADATA,
                requested_file_ids=[file_id],
            )
            self.assertEqual(dec_att2_failed.decision, "deny")

            # Attempt 3 pre-dispatch + activation with child run_id wf_man_child_3
            # -> allowed within grace, then denied once grace expires without K5 advancing!
            async with httpx.AsyncClient(trust_env=False) as ctl:
                r_m3 = await ctl.post(
                    f"{base_url}/__test/seed_retry_binding",
                    json={
                        "execution_kind": "workflow_run_manual",
                        "root_run_id": "wf_man_root_1",
                        "workflow_id": "wf_man_pg17",
                        "attempt": 3,
                    },
                )
                self.assertEqual(r_m3.status_code, 200)
                man_att3_bid = r_m3.json()["binding_id"]

            att3_ctx = att1_ctx.model_copy(
                update={
                    "run_id": "wf_man_child_3",
                    "attempt": 3,
                    "binding_id": man_att3_bid,
                    "delegation_id": man_att3_bid,
                    "session_id": "kanban:wf:wf_man_child_3:att-3",
                }
            )
            att3_conf = await client.activate_execution(att3_ctx)
            dec_att3_pre = await client.authorize_read(
                att3_conf,
                action=DocumentReadAction.METADATA,
                requested_file_ids=[file_id],
            )
            self.assertEqual(dec_att3_pre.decision, "allow")

            async with httpx.AsyncClient(trust_env=False) as ctl:
                r = await ctl.post(f"{base_url}/__test/advance_clock", json={"seconds": 60})
                self.assertEqual(r.status_code, 200)
            dec_att3_expired = await client.authorize_read(
                att3_conf,
                action=DocumentReadAction.METADATA,
                requested_file_ids=[file_id],
            )
            self.assertEqual(dec_att3_expired.decision, "deny")


if __name__ == "__main__":
    unittest.main()
