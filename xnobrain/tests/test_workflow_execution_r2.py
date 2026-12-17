"""Focused R2 tests for unified workflow execution events, retry, scheduling, and delivery gating."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.repositories.files import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.team_runs import TeamRunService
from xnobrain.services.workflow_delivery_gate import (
    DeliveryUnconfirmedError,
    classify_tool_category,
    compute_destination_digest,
    effective_result_review_required,
    extract_tools_used,
    filter_toolsets_for_execution,
)
from xnobrain.services.workflow_execution_events import sanitize_accounting_context
from xnobrain.trusted_context import TrustedRequestContext

_TRUSTED_CONTROL = TrustedRequestContext(
    subject="user-1",
    tenant_id="personal-user-1",
    organization_id="",
    control_execution_org="org-1",
)
_TRUSTED_OTHER_ORG = TrustedRequestContext(
    subject="user-1",
    tenant_id="personal-user-1",
    organization_id="",
    control_execution_org="org-2",
)

_LEGACY_RUN_KEYS = {
    "id",
    "team_id",
    "status",
    "error",
    "mode",
    "task",
    "synthesis_instruction",
    "orchestrator_id",
    "orchestrator_summary",
    "created_at",
    "started_at",
    "ended_at",
    "completed_at",
    "updated_at",
    "revision",
    "steps",
    "coordinator_conversation_id",
    "synthesis_conversation_id",
}
_LEGACY_STEP_KEYS = {
    "model",
    "id",
    "agent_id",
    "role",
    "task",
    "needs",
    "allowed_tools",
    "skills",
    "status",
    "summary",
    "summary_chars",
    "error",
    "conversation_id",
    "started_at",
    "ended_at",
}


class _FakeUpdates:
    def require_dispatch(self) -> None:
        return None


class _FakePlatform:
    def __init__(self, repository: FileRepository):
        self.repository = repository
        self.runtime_updates = _FakeUpdates()
        self.run_admission = None
        self.team_rooms = None
        self.distributed_workers = False
        self.organization_id = None

    def get_team(self, team_id: str) -> dict:
        return self.repository.get_team(team_id)

    def _build_team_workflow(self, team: dict, body: dict) -> list[dict]:
        raw = body.get("workflow") or team.get("workflow") or []
        result = []
        for step in raw:
            result.append(
                {
                    "id": str(step["id"]),
                    "agent_id": str(step["agent_id"]),
                    "role": str(step.get("role") or "worker"),
                    "task": str(step.get("task") or body.get("task") or ""),
                    "model": step.get("model"),
                    "needs": [str(n) for n in step.get("needs") or []],
                    "allowed_tools": [str(t) for t in step.get("allowed_tools") or []],
                    "skills": [str(s) for s in step.get("skills") or []],
                }
            )
        return result

    def _team_agents_index(self) -> dict:
        return {
            "coord": {"id": "coord", "display_name": "Coordinator", "model": "gpt-test"},
            "worker-a": {"id": "worker-a", "display_name": "Worker A", "model": "gpt-test"},
            "worker-b": {"id": "worker-b", "display_name": "Worker B", "model": "gpt-test"},
        }


class _FakeAgents:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    async def chat(self, agent_id: str, request: dict) -> dict:
        self.calls.append((agent_id, dict(request)))
        return await self._handler(agent_id, request)

    def list_skills(self, agent_id: str) -> dict:
        return {"skills": []}

    def get_conversation(self, agent_id: str, conversation_id: str) -> dict:
        return {"messages": []}

    def delete_conversation(self, agent_id: str, conversation_id: str) -> None:
        return None


class WorkflowExecutionR2Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "root"
        self.profiles = base / "profiles"
        self.data_dir = base / "data"
        for path in (self.root, self.profiles, self.data_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.repository = FileRepository(self.data_dir, self.profiles, root_profile=self.root)
        self.platform = _FakePlatform(self.repository)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _put_team(
        self,
        team_id: str = "wf_team_1",
        *,
        workflow: list[dict] | None = None,
        result_review: str | None = None,
        coordinator_allowed_tools: list[str] | None = None,
        synthesis_allowed_tools: list[str] | None = None,
    ) -> dict:
        team = {
            "id": team_id,
            "name": "Daily Brief",
            "orchestrator_id": "coord",
            "synthesis_agent_id": "coord",
            "coordinator_prompt": "Coordinate cleanly.",
            "coordinator_allowed_tools": coordinator_allowed_tools or [],
            "synthesis_allowed_tools": synthesis_allowed_tools or [],
            "synthesis_instruction": "Summarize the workflow output.",
            "members": [
                {
                    "agent_id": "worker-a",
                    "role": "researcher",
                    "allowed_tools": [],
                    "enabled": True,
                },
                {"agent_id": "worker-b", "role": "writer", "allowed_tools": [], "enabled": True},
            ],
            "workflow": workflow
            or [
                {
                    "id": "step-1",
                    "agent_id": "worker-a",
                    "role": "researcher",
                    "task": "Fetch market data",
                    "needs": [],
                    "allowed_tools": ["web_search", "read_file"],
                    "skills": [],
                },
                {
                    "id": "step-2",
                    "agent_id": "worker-b",
                    "role": "writer",
                    "task": "Draft summary",
                    "needs": ["step-1"],
                    "allowed_tools": ["todo"],
                    "skills": [],
                },
            ],
            "communication_level": 1,
            "max_parallel": 2,
            "enabled": True,
            "created_at": "2026-12-14T00:00:00Z",
            "updated_at": "2026-12-14T00:00:00Z",
        }
        if result_review is not None:
            team["result_review"] = result_review
        self.repository.put_team(team)
        return team

    async def test_real_vs_test_events_tools_used_and_legacy_schema_preserved(self) -> None:
        """W4.1/WM-01/WM-02/B2.1: Real runs emit step events & actual tools_used; test runs stay isolated."""
        self._put_team("wf_team_1")

        async def handler(agent_id: str, request: dict) -> dict:
            if agent_id == "worker-a":
                return {
                    "response": "Fetched metrics from MCP.",
                    "tool_calls": [
                        {
                            "id": "tc-1",
                            "name": "crm:search_orders",
                            "skill_id": "sales-lookup",
                        }
                    ],
                }
            return {"response": f"Output from {agent_id}"}

        agents = _FakeAgents(handler)
        service = TeamRunService(self.repository, agents, self.platform)

        real_record = await service.run_sync(
            "wf_team_1",
            {
                "task": "Run daily brief",
                "execution_context": {
                    "org_id": "org-1",
                    "team_id": "dept-1",
                    "actor_id": "user-1",
                    "workflow_id": "wf-1",
                    "workflow_version": 3,
                    "trigger": "manual",
                    "run_kind": "real",
                    "accounting_context": {
                        "connection_owner_id": "org-1",
                        "connection_owner_type": "organization",
                        "api_key": "SECRET_MUST_NOT_LEAK",
                        "prompt": "SECRET_PROMPT",
                    },
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )

        # Verify legacy run JSON schema keys are 100% preserved.
        stored_path = self.data_dir / "teams" / "runs" / "wf_team_1" / f"{real_record['id']}.json"
        stored = json.loads(stored_path.read_text(encoding="utf-8"))
        self.assertEqual(set(stored), _LEGACY_RUN_KEYS)
        self.assertEqual(set(stored["steps"][0]), _LEGACY_STEP_KEYS)

        # Run a test run and verify isolation from default real event stream.
        with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "test-secret-key"}):
            test_result = await service.test_run(
                "wf_team_1",
                {
                    "prompt": "Test daily brief",
                    "execution_context": {
                        "org_id": "org-1",
                        "workflow_id": "wf-1",
                        "workflow_version": 3,
                    },
                },
                trusted_context=_TRUSTED_CONTROL,
            )
        self.assertTrue(test_result["test_run_id"].startswith("trun_"))

        # Default event feed excludes test runs and emits canonical run_event.v1.
        real_feed = service.list_execution_events(
            org_id="org-1", workflow_id="wf-1", trusted_context=_TRUSTED_CONTROL
        )
        self.assertTrue(real_feed["events"])
        self.assertEqual(real_feed["schema_version"], "run_event.v1")
        self.assertTrue(all(ev["schema_version"] == "run_event.v1" for ev in real_feed["events"]))
        self.assertTrue(all(ev["source"] == "runtime" for ev in real_feed["events"]))
        self.assertTrue(all(ev["run_kind"] != "test" for ev in real_feed["events"]))
        event_types = [ev["event_type"] for ev in real_feed["events"]]
        self.assertIn("run.created", event_types)
        self.assertIn("run.started", event_types)
        self.assertIn("run.step.started", event_types)
        self.assertIn("run.step.completed", event_types)
        self.assertIn("run.completed", event_types)

        # Verify tools_used only contains actually invoked tools, NOT configured allowed_tools.
        summary = service.get_execution_summary(
            "wf_team_1", real_record["id"], trusted_context=_TRUSTED_CONTROL
        )
        step1_tools = summary["steps"]["step-1"]["tools_used"]
        self.assertEqual(len(step1_tools), 1)
        self.assertEqual(step1_tools[0]["name"], "crm:search_orders")
        self.assertEqual(step1_tools[0]["category"], "fetch")
        self.assertEqual(step1_tools[0]["mcp_server"], "crm")
        self.assertEqual(step1_tools[0]["mcp_connection_id"], "crm")
        self.assertEqual(step1_tools[0]["skill_id"], "sales-lookup")
        # step-2 had allowed_tools=["todo"] but called no tools -> tools_used must be empty.
        self.assertEqual(summary["steps"]["step-2"]["tools_used"], [])

        # Verify accounting context stripped secrets.
        self.assertEqual(
            summary["accounting_context"],
            {"connection_owner_id": "org-1", "connection_owner_type": "organization"},
        )

        # Explicitly requesting include_test=True returns test run events too.
        all_feed = service.list_execution_events(
            org_id="org-1",
            workflow_id="wf-1",
            include_test=True,
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertTrue(any(ev["run_kind"] == "test" for ev in all_feed["events"]))

    async def test_parallel_steps_and_restart_staleness_event(self) -> None:
        """W4.1: Parallel steps run concurrently and restart staleness emits failed event."""
        self._put_team(
            "wf_parallel",
            workflow=[
                {
                    "id": "p1",
                    "agent_id": "worker-a",
                    "role": "a",
                    "task": "Parallel 1",
                    "needs": [],
                    "allowed_tools": [],
                    "skills": [],
                },
                {
                    "id": "p2",
                    "agent_id": "worker-b",
                    "role": "b",
                    "task": "Parallel 2",
                    "needs": [],
                    "allowed_tools": [],
                    "skills": [],
                },
            ],
        )
        started = asyncio.Event()
        both_running = False

        async def handler(agent_id: str, request: dict) -> dict:
            nonlocal both_running
            if agent_id in {"worker-a", "worker-b"}:
                if started.is_set():
                    both_running = True
                else:
                    started.set()
                    await asyncio.sleep(0.05)
            return {"response": f"ok {agent_id}"}

        service = TeamRunService(self.repository, _FakeAgents(handler), self.platform)
        record = await service.run_sync("wf_parallel", {"task": "Run parallel"})
        self.assertEqual(record["status"], "completed")
        self.assertTrue(both_running)

        # Simulate a stale run left in "running" after process restart.
        stale_id = "tr_stale_restart_1"
        stale_record = {
            "id": stale_id,
            "team_id": "wf_parallel",
            "status": "running",
            "error": None,
            "mode": "async",
            "task": "Interrupted task",
            "synthesis_instruction": "synth",
            "orchestrator_id": "coord",
            "orchestrator_summary": "",
            "coordinator_conversation_id": None,
            "synthesis_conversation_id": None,
            "created_at": "2026-12-14T00:00:00Z",
            "started_at": "2026-12-14T00:00:01Z",
            "ended_at": None,
            "completed_at": None,
            "updated_at": "2026-12-14T00:00:01Z",
            "revision": 2,
            "steps": [],
        }
        self.repository.put_team_run(stale_record)
        service.execution_events.register_run(
            run_id=stale_id,
            team_id="wf_parallel",
            workflow_steps=[],
            context={"team_id": "wf_parallel", "org_id": "org-1", "workflow_id": "wf_parallel"},
        )
        healed = service.get_run("wf_parallel", stale_id)
        self.assertEqual(healed["status"], "failed")
        self.assertEqual(healed["error"], "interrupted_by_restart")

        feed = service.list_execution_events(run_id=stale_id, trusted_context=_TRUSTED_CONTROL)
        self.assertTrue(
            any(
                ev["event_type"] == "run.failed" and ev["error_code"] == "interrupted_by_restart"
                for ev in feed["events"]
            )
        )

    async def test_retry_preserves_lineage_dedup_and_stale_event_guard(self) -> None:
        """B2.2/BB-02/BB-03: Retry increments attempt, tracks runtime_task_id, ignores duplicate/stale events."""
        self._put_team("wf_retry")
        attempt_counter = {"n": 0}

        async def handler(agent_id: str, request: dict) -> dict:
            if agent_id == "worker-a" and attempt_counter["n"] == 0:
                attempt_counter["n"] += 1
                raise ServiceError("transient error", status=502, code="upstream_timeout")
            return {"response": f"ok {agent_id}"}

        service = TeamRunService(self.repository, _FakeAgents(handler), self.platform)
        first = await service.run_sync(
            "wf_retry",
            {
                "task": "Sync board task",
                "execution_context": {
                    "org_id": "org-1",
                    "workflow_id": "wf-retry",
                    "workflow_version": 2,
                    "task_id": "card-42",
                    "runtime_task_id": "rt-task-1",
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(first["status"], "failed")

        # Retry with a new runtime_task_id (BB-02).
        retried = await service.retry_run(
            "wf_retry",
            first["id"],
            {"runtime_task_id": "rt-task-2"},
            trusted_context=_TRUSTED_CONTROL,
        )
        # Wait for async retry run to complete.
        entry = service.registry_entry(retried["id"])
        if entry is not None and entry.task is not None:
            await entry.task

        retry_summary = service.get_execution_summary(
            "wf_retry", retried["id"], trusted_context=_TRUSTED_CONTROL
        )
        child = service.repository.get_team_run("wf_retry", retried["id"])
        history = service._summarize_for_list(child)
        self.assertEqual(history["id"], retried["id"])
        self.assertEqual(history["parent_run_id"], first["id"])
        self.assertEqual(history["attempt"], 2)
        self.assertEqual(retry_summary["attempt"], 2)
        self.assertEqual(retry_summary["parent_run_id"], first["id"])
        self.assertEqual(retry_summary["task_id"], "card-42")
        self.assertEqual(retry_summary["runtime_task_id"], "rt-task-2")
        self.assertEqual(retry_summary["status"], "completed")
        self.assertEqual(len(retry_summary["attempts"]), 2)

        # Duplicate event_id is ignored (idempotent).
        ev1, inserted1 = service.execution_events.emit_event(
            run_id=retried["id"],
            source="team_run",
            event_type="run.completed",
            status="completed",
            revision=retry_summary["revision"] + 1,
            event_id="evt:dedup-check-1",
        )
        ev2, inserted2 = service.execution_events.emit_event(
            run_id=retried["id"],
            source="team_run",
            event_type="run.completed",
            status="completed",
            revision=retry_summary["revision"] + 1,
            event_id="evt:dedup-check-1",
        )
        self.assertTrue(inserted1)
        self.assertFalse(inserted2)
        self.assertEqual(ev1["sequence"], ev2["sequence"])

        # Out-of-order stale failure event (lower revision) MUST NOT overwrite completed status.
        service.execution_events.emit_event(
            run_id=retried["id"],
            source="team_run",
            event_type="run.failed",
            status="failed",
            revision=1,
            error_code="late_stale_error",
            event_id="evt:stale-late-fail",
        )
        after_stale = service.get_execution_summary(
            "wf_retry", retried["id"], trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(after_stale["status"], "completed")
        self.assertNotEqual(after_stale.get("error_code"), "late_stale_error")

    async def test_schedule_events_separate_recurring_occurrences(self) -> None:
        """B2.2/BB-02: Recurring schedule fires distinct occurrence events; one-shot keeps task_id."""
        service = TeamRunService(self.repository, _FakeAgents(lambda *_: None), self.platform)
        ev_once, ins_once = service.execution_events.emit_schedule_event(
            schedule_task_id="task-once-1",
            occurrence_task_id="task-once-1",
            recurrence="once",
            scheduled_for="2026-12-14T08:00:00Z",
            org_id="org-1",
            workflow_id="wf-1",
        )
        self.assertTrue(ins_once)
        self.assertEqual(ev_once["task_id"], "task-once-1")
        self.assertEqual(ev_once["run_kind"], "schedule")
        self.assertEqual(ev_once["trigger"], "schedule")
        self.assertEqual(ev_once["schema_version"], "run_event.v1")

        # Recurring schedule fires 3 times -> 3 distinct occurrence task_ids / run_ids.
        occ_runs = set()
        for idx in range(1, 4):
            ev, ins = service.execution_events.emit_schedule_event(
                schedule_task_id="sched-cfg-1",
                occurrence_task_id=f"occ-{idx}",
                recurrence="interval",
                scheduled_for=f"2026-12-1{idx}T07:00:00Z",
                org_id="org-1",
                workflow_id="wf-daily",
                workflow_version=3,
            )
            self.assertTrue(ins)
            occ_runs.add(ev["run_id"])
        self.assertEqual(len(occ_runs), 3)
        feed = service.list_execution_events(
            org_id="org-1", workflow_id="wf-daily", trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(len(feed["events"]), 3)
        self.assertTrue(all(ev["task_id"] != "sched-cfg-1" for ev in feed["events"]))

    async def test_test_run_blocks_external_send_and_forbids_delivery(self) -> None:
        """W4.2/WR-01: Test runs strip external send tools and never execute real deliveries."""
        self._put_team(
            "wf_ext",
            result_review="required",
            workflow=[
                {
                    "id": "send-step",
                    "agent_id": "worker-a",
                    "role": "notifier",
                    "task": "Send newsletter",
                    "needs": [],
                    "allowed_tools": ["web_search", "channel_send", "send_email"],
                    "skills": [],
                }
            ],
        )

        async def handler(agent_id: str, request: dict) -> dict:
            # Verify external send tools were stripped before agent execution!
            toolsets = request.get("toolsets") or []
            self.assertNotIn("channel_send", toolsets)
            self.assertNotIn("send_email", toolsets)
            if agent_id == "worker-a":
                from xnobrain.integrations.workflow_delivery_guard import guard_tool_call

                allowed, blocked_resp = guard_tool_call(
                    "send_email",
                    {
                        "to": "subscribers@example.com",
                        "connection_id": "conn_smtp_1",
                        "subject": "Weekly Newsletter",
                        "body": "Draft newsletter ready.",
                    },
                )
                self.assertFalse(allowed)
                self.assertEqual(blocked_resp["status"], "dry_run")
            return {"response": "Draft newsletter ready."}

        agents = _FakeAgents(handler)
        service = TeamRunService(self.repository, agents, self.platform)

        with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "test-secret-key"}):
            result = await service.test_run(
                "wf_ext",
                {"prompt": "Preview newsletter", "execution_context": {"org_id": "org-1"}},
                trusted_context=_TRUSTED_CONTROL,
            )
        test_run_id = result["test_run_id"]
        summary = service.get_execution_summary(
            "wf_ext", test_run_id, trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(summary["delivery_status"], "dry_run")

        # Attempting to execute delivery on a test run is strictly forbidden.
        with self.assertRaises(ServiceError) as ctx:
            await service.execute_approved_delivery(
                "wf_ext",
                test_run_id,
                {
                    "approval_id": "ap-1",
                    "approval_type": "workflow_result",
                    "decision": "approved",
                    "run_id": test_run_id,
                    "content_digest": summary["content_digest"],
                    "artifact_digests": [],
                    "payload_digest": summary["pending_actions"][0]["payload_digest"],
                    "destination_digest": summary["pending_actions"][0]["destination_digest"],
                    "action_id": summary["pending_actions"][0]["action_id"],
                    "idempotency_key": "idem-1",
                },
                executor=lambda _a, _c: {"id": "sent"},
                permission_verifier=lambda _c: True,
                trusted_context=_TRUSTED_CONTROL,
            )
        self.assertEqual(ctx.exception.code, "test_run_delivery_forbidden")

    async def test_per_result_approval_gating_dedup_binding_revocation_and_unconfirmed(
        self,
    ) -> None:
        """W4.2/WR-01/WR-02: Per-result approval, binding check, dedup, revocation, unconfirmed reconciliation."""
        self._put_team(
            "wf_gated",
            result_review="required",
            workflow=[
                {
                    "id": "notify",
                    "agent_id": "worker-a",
                    "role": "sender",
                    "task": "Send report to Zalo",
                    "needs": [],
                    "allowed_tools": ["web_search", "zalo_send"],
                    "skills": [],
                }
            ],
        )

        async def handler(agent_id: str, request: dict) -> dict:
            self.assertNotIn("zalo_send", request.get("toolsets") or [])
            if agent_id == "worker-a":
                from xnobrain.integrations.workflow_delivery_guard import guard_tool_call

                allowed, blocked_resp = guard_tool_call(
                    "zalo_send",
                    {
                        "channel_id": "zalo-sales-room",
                        "connection_id": "conn_zalo_1",
                        "text": "Final report body v1.",
                    },
                )
                self.assertFalse(allowed)
                self.assertEqual(blocked_resp["status"], "blocked")
            return {"response": "Final report body v1."}

        service = TeamRunService(self.repository, _FakeAgents(handler), self.platform)
        service.document_access_verifier = lambda _payload: True
        run1 = await service.run_sync(
            "wf_gated",
            {
                "task": "Daily send day 1",
                "execution_context": {
                    "org_id": "org-1",
                    "workflow_id": "wf-gated",
                    "workflow_version": 5,
                    "result_review": "required",
                    "document_access_context": {"doc_id": "doc-1"},
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        summary1 = service.get_execution_summary(
            "wf_gated", run1["id"], trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(summary1["status"], "awaiting_review")
        self.assertEqual(summary1["delivery_status"], "blocked")
        action = summary1["pending_actions"][0]

        # 1. workflow_version approval cannot authorize delivery (WR-01).
        with self.assertRaises(ServiceError) as ctx_ver:
            await service.execute_approved_delivery(
                "wf_gated",
                run1["id"],
                {
                    "approval_id": "ap-ver",
                    "approval_type": "workflow_version",
                    "decision": "approved",
                    "run_id": run1["id"],
                    "workflow_version": 5,
                    "content_digest": summary1["content_digest"],
                    "artifact_digests": [],
                    "payload_digest": action["payload_digest"],
                    "destination_digest": action["destination_digest"],
                    "action_id": action["action_id"],
                    "idempotency_key": "idem-ver",
                },
                executor=lambda _a, _c: {"id": "nope"},
                permission_verifier=lambda _c: True,
                trusted_context=_TRUSTED_CONTROL,
            )
        self.assertEqual(ctx_ver.exception.code, "invalid_approval_type")

        # 2. Content/destination mismatch rejected (WR-02).
        with self.assertRaises(ServiceError) as ctx_bind:
            await service.execute_approved_delivery(
                "wf_gated",
                run1["id"],
                {
                    "approval_id": "ap-1",
                    "approval_type": "workflow_result",
                    "decision": "approved",
                    "run_id": run1["id"],
                    "workflow_version": 5,
                    "content_digest": "tampered_digest",
                    "artifact_digests": [],
                    "payload_digest": action["payload_digest"],
                    "destination_digest": action["destination_digest"],
                    "action_id": action["action_id"],
                    "idempotency_key": "idem-bind",
                },
                executor=lambda _a, _c: {"id": "nope"},
                permission_verifier=lambda _c: True,
                trusted_context=_TRUSTED_CONTROL,
            )
        self.assertEqual(ctx_bind.exception.code, "delivery_binding_mismatch")

        # 3. Document access revoked after approval (R3 seam) keeps approved decision & blocks delivery.
        revoked_res = await service.execute_approved_delivery(
            "wf_gated",
            run1["id"],
            {
                "approval_id": "ap-1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run1["id"],
                "workflow_version": 5,
                "content_digest": summary1["content_digest"],
                "artifact_digests": [],
                "payload_digest": action["payload_digest"],
                "destination_digest": action["destination_digest"],
                "action_id": action["action_id"],
                "idempotency_key": "idem-doc-revoked",
            },
            executor=lambda _a, _c: {"id": "should-not-run"},
            document_access_verifier=lambda _payload: False,
            permission_verifier=lambda _c: True,
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(revoked_res["approval_decision"], "approved")
        self.assertEqual(revoked_res["delivery_status"], "blocked")
        self.assertEqual(revoked_res["error_code"], "document_access_revoked")
        self.assertFalse(revoked_res["executed"])

        # 4. Unconfirmed destination blocks blind retry until reconciled (W4.2).
        def unconfirmed_exec(_a, _c):
            raise DeliveryUnconfirmedError("timeout waiting for webhook ack")

        unconf = await service.execute_approved_delivery(
            "wf_gated",
            run1["id"],
            {
                "approval_id": "ap-1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run1["id"],
                "workflow_version": 5,
                "content_digest": summary1["content_digest"],
                "artifact_digests": [],
                "payload_digest": action["payload_digest"],
                "destination_digest": action["destination_digest"],
                "action_id": action["action_id"],
                "idempotency_key": "idem-unconf",
            },
            executor=unconfirmed_exec,
            document_access_verifier=lambda _payload: True,
            permission_verifier=lambda _c: True,
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(unconf["delivery_status"], "unconfirmed")
        self.assertTrue(unconf["reconciliation_required"])

        # Blind retry must be rejected with 409!
        with self.assertRaises(ServiceError) as ctx_unconf:
            await service.execute_approved_delivery(
                "wf_gated",
                run1["id"],
                {
                    "approval_id": "ap-1",
                    "approval_type": "workflow_result",
                    "decision": "approved",
                    "run_id": run1["id"],
                    "workflow_version": 5,
                    "content_digest": summary1["content_digest"],
                    "artifact_digests": [],
                    "payload_digest": action["payload_digest"],
                    "destination_digest": action["destination_digest"],
                    "action_id": action["action_id"],
                    "idempotency_key": "idem-retry-too-early",
                },
                executor=lambda _a, _c: {"id": "too-early"},
                document_access_verifier=lambda _payload: True,
                permission_verifier=lambda _c: True,
                trusted_context=_TRUSTED_CONTROL,
            )
        self.assertEqual(ctx_unconf.exception.code, "delivery_unconfirmed_reconciliation_required")

        # Reconcile as NOT delivered -> unlocks safe retry.
        reconciled = service.reconcile_delivery(
            "wf_gated",
            run1["id"],
            {
                "action_id": action["action_id"],
                "confirmed_delivered": False,
                "reconciled_by": "ops-1",
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(reconciled["delivery_status"], "failed")
        self.assertFalse(reconciled["reconciliation_required"])

        # Now execute succeeds and duplicate call is deduplicated!
        send_count = {"n": 0}

        def real_exec(_a, _c):
            send_count["n"] += 1
            return {"id": "msg-receipt-99"}

        delivered = await service.execute_approved_delivery(
            "wf_gated",
            run1["id"],
            {
                "approval_id": "ap-1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run1["id"],
                "workflow_version": 5,
                "content_digest": summary1["content_digest"],
                "artifact_digests": [],
                "payload_digest": action["payload_digest"],
                "destination_digest": action["destination_digest"],
                "action_id": action["action_id"],
                "idempotency_key": "idem-final",
            },
            executor=real_exec,
            document_access_verifier=lambda _payload: True,
            permission_verifier=lambda _c: True,
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(delivered["delivery_status"], "delivered")
        self.assertTrue(delivered["executed"])
        self.assertFalse(delivered["deduplicated"])
        self.assertEqual(send_count["n"], 1)

        # Second call with same run/content/action deduplicates without calling executor again.
        dup = await service.execute_approved_delivery(
            "wf_gated",
            run1["id"],
            {
                "approval_id": "ap-1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run1["id"],
                "workflow_version": 5,
                "content_digest": summary1["content_digest"],
                "artifact_digests": [],
                "payload_digest": action["payload_digest"],
                "destination_digest": action["destination_digest"],
                "action_id": action["action_id"],
                "idempotency_key": "idem-final-dup",
            },
            executor=real_exec,
            document_access_verifier=lambda _payload: True,
            permission_verifier=lambda _c: True,
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(dup["delivery_status"], "delivered")
        self.assertFalse(dup["executed"])
        self.assertTrue(dup["deduplicated"])
        self.assertEqual(send_count["n"], 1)

        # 5. Second run of the same approved version MUST still require its own per-result approval!
        run2 = await service.run_sync(
            "wf_gated",
            {
                "task": "Daily send day 2",
                "execution_context": {
                    "org_id": "org-1",
                    "workflow_id": "wf-gated",
                    "workflow_version": 5,
                    "result_review": "required",
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        summary2 = service.get_execution_summary(
            "wf_gated", run2["id"], trusted_context=_TRUSTED_CONTROL
        )
        self.assertNotEqual(run1["id"], run2["id"])
        self.assertEqual(summary2["status"], "awaiting_review")
        self.assertEqual(summary2["delivery_status"], "blocked")

    async def test_ungateable_external_toolset_rejected_and_r3_step_denial(self) -> None:
        """W4.2/WR-01 + R3 seam: Ungateable external toolset fails closed; R3 denial blocks step."""
        self._put_team(
            "wf_ungated",
            result_review="inherit",
            workflow=[
                {
                    "id": "bad-step",
                    "agent_id": "worker-a",
                    "role": "sender",
                    "task": "Send via ungated tool",
                    "needs": [],
                    "allowed_tools": ["ungated_webhook"],
                    "skills": [],
                }
            ],
        )
        service = TeamRunService(self.repository, _FakeAgents(lambda *_: None), self.platform)
        with self.assertRaises(ServiceError) as ctx:
            await service.start_run(
                "wf_ungated",
                {
                    "task": "Should fail closed",
                    "execution_context": {
                        "result_review": "inherit",
                        "org_result_review_required": True,
                    },
                },
                trusted_context=_TRUSTED_CONTROL,
            )
        self.assertEqual(ctx.exception.code, "external_action_gating_unsupported")

        # Verify R3 document_access_verifier blocks step execution when access is revoked.
        self._put_team("wf_doc_check")
        service2 = TeamRunService(
            self.repository,
            _FakeAgents(lambda a, r: asyncio.sleep(0, result={"response": "ok"})),
            self.platform,
        )
        service2.document_access_verifier = lambda _payload: False
        rec = await service2.run_sync(
            "wf_doc_check",
            {
                "task": "Read confidential doc",
                "execution_context": {
                    "org_id": "org-1",
                    "document_access_context": {"doc_id": "doc-secret"},
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(rec["status"], "failed")
        feed = service2.list_execution_events(run_id=rec["id"], trusted_context=_TRUSTED_CONTROL)
        self.assertTrue(
            any(
                ev["event_type"] == "run.step.failed"
                and ev["error_code"] == "document_access_denied"
                for ev in feed["events"]
            )
        )

    def test_policy_and_helper_unit_invariants(self) -> None:
        """Unit checks for policy inheritance, tool classification, and accounting sanitization."""
        self.assertTrue(
            effective_result_review_required(
                result_review="inherit",
                org_result_review_required=True,
                has_external_actions=True,
            )
        )
        self.assertTrue(
            effective_result_review_required(
                result_review="required",
                org_result_review_required=False,
                has_external_actions=False,
            )
        )
        self.assertFalse(
            effective_result_review_required(
                result_review="inherit",
                org_result_review_required=False,
                has_external_actions=False,
            )
        )
        self.assertEqual(classify_tool_category("web_search"), "fetch")
        self.assertEqual(classify_tool_category("python_eval"), "process")
        self.assertEqual(classify_tool_category("send_email"), "external_send")
        allowed, blocked = filter_toolsets_for_execution(
            ["web_search", "send_email", "zalo_send"],
            is_test_run=True,
            require_result_review=False,
        )
        self.assertEqual(allowed, ["web_search"])
        self.assertEqual(blocked, ["send_email", "zalo_send"])
        self.assertEqual(
            extract_tools_used({"response": "no calls"}, step_id="s1"),
            [],
        )
        self.assertIsNone(sanitize_accounting_context({"secret_token": "abc"}))
        self.assertEqual(
            compute_destination_digest({"channel": "zalo", "id": "123"}),
            compute_destination_digest({"id": "123", "channel": "zalo"}),
        )

    async def test_cancel_emits_cancelled_event_and_routes_registered(self) -> None:
        """BB-03 & route contract: Cancellation emits run.cancelled; R2 routes & operations resolve."""
        from xnobrain.handlers.operations.teams import operations as team_operations
        from xnobrain.routes.teams import ROUTES as TEAM_ROUTES

        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_handler(agent_id: str, request: dict) -> dict:
            started.set()
            await gate.wait()
            return {"response": "never reached"}

        self._put_team("wf_cancel")
        service = TeamRunService(self.repository, _FakeAgents(slow_handler), self.platform)
        rec = await service.start_run(
            "wf_cancel",
            {
                "task": "Will cancel",
                "execution_context": {"org_id": "org-1", "workflow_id": "wf-cancel"},
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        cancelled = await service.cancel_run("wf_cancel", rec["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        feed = service.list_execution_events(run_id=rec["id"], trusted_context=_TRUSTED_CONTROL)
        cancelled_events = [ev for ev in feed["events"] if ev["event_type"] == "run.cancelled"]
        self.assertTrue(cancelled_events)
        self.assertIsNotNone(cancelled_events[-1]["timestamps"]["canceled_at"])

        # Task retry with new runtime_task_id emits run.retry_started and records attempt lineage.
        retry_ev, inserted = service.execution_events.emit_task_retry_event(
            task_id="card-99",
            previous_runtime_task_id="rt-old",
            new_runtime_task_id="rt-new",
            attempt=2,
            org_id="org-1",
            team_id="dept-1",
        )
        self.assertTrue(inserted)
        self.assertEqual(retry_ev["event_type"], "run.retry_started")
        self.assertEqual(retry_ev["runtime_task_id"], "rt-new")
        self.assertEqual(retry_ev["attempt"], 2)

        # Verify all 5 R2 routes and operation names are wired in teams.py.
        expected_ops = {
            "team_runs_execution_get",
            "team_runs_retry",
            "team_runs_delivery_execute",
            "team_runs_delivery_reconcile",
            "workflow_execution_events_list",
        }
        route_ops = {r.operation for r in TEAM_ROUTES}
        self.assertTrue(expected_ops.issubset(route_ops))

        fake_handler = SimpleNamespace(
            service=SimpleNamespace(team_runs=service, list_teams=lambda: [])
        )
        fake_req = SimpleNamespace(
            path_params={"team_id": "wf_cancel", "run_id": rec["id"]},
            query_params={},
            headers={},
            state=SimpleNamespace(),
        )
        ops = team_operations(fake_handler, fake_req, {})
        self.assertTrue(expected_ops.issubset(ops.keys()))

    async def test_scheduled_run_project_attribution_and_snapshot_hydration(self) -> None:
        """Execution events & get_run/list_runs expose immutable project/team/schedule attribution without mutating on-disk schema."""
        self._put_team("wf_sched_attr")
        service = TeamRunService(
            self.repository,
            _FakeAgents(lambda a, r: asyncio.sleep(0, result={"response": "ok"})),
            self.platform,
        )
        rec = await service.run_sync(
            "wf_sched_attr",
            {
                "task": "Scheduled project report",
                "execution_context": {
                    "schedule_id": "schedule-attr-1",
                    "org_id": "org-1",
                    "team_id": "team-proj-1",
                    "actor_id": None,
                    "actor_kind": "schedule",
                    "delegator_user_id": "usr-delegator",
                    "project_id": "proj-1",
                    "project_task_id": "ptask-1",
                    "execution_kind": "workflow_run_schedule",
                    "workflow_id": "wf-1",
                    "workflow_version": 2,
                    "trigger": "schedule",
                    "run_kind": "schedule",
                    "accounting_context": {
                        "organization_id": "org-1",
                        "team_id": "team-proj-1",
                        "project_team_id": "team-proj-1",
                        "workflow_team_id": "team-wf-orig",
                        "project_id": "proj-1",
                        "project_task_id": "ptask-1",
                        "actor_kind": "scheduled",
                        "delegator_user_id": "usr-delegator",
                        "api_key": "MUST_BE_STRIPPED",
                    },
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )

        # On-disk legacy JSON schema remains untouched.
        stored_path = self.data_dir / "teams" / "runs" / "wf_sched_attr" / f"{rec['id']}.json"
        stored = json.loads(stored_path.read_text(encoding="utf-8"))
        self.assertEqual(set(stored), _LEGACY_RUN_KEYS)

        # Events expose immutable project_id, project_task_id, runtime_team_id, team_id, actor_kind, delegator_user_id.
        feed = service.list_execution_events(run_id=rec["id"], trusted_context=_TRUSTED_CONTROL)
        self.assertTrue(feed["events"])
        ev = feed["events"][-1]
        self.assertEqual(ev["team_id"], "team-proj-1")
        self.assertEqual(ev["runtime_team_id"], "wf_sched_attr")
        self.assertEqual(ev["project_id"], "proj-1")
        self.assertEqual(ev["project_task_id"], "ptask-1")
        self.assertEqual(ev["actor_kind"], "schedule")
        self.assertIsNone(ev["actor_id"])
        self.assertEqual(ev["delegator_user_id"], "usr-delegator")
        self.assertEqual(ev["accounting_context"]["project_team_id"], "team-proj-1")
        self.assertEqual(ev["accounting_context"]["workflow_team_id"], "team-wf-orig")
        self.assertEqual(ev["accounting_context"]["delegator_user_id"], "usr-delegator")
        self.assertNotIn("api_key", ev["accounting_context"])

        # get_run and list_runs hydrate execution metadata for Control history snapshots.
        fetched = service.get_run("wf_sched_attr", rec["id"])
        self.assertEqual(fetched["team_id"], "wf_sched_attr")
        self.assertEqual(fetched["execution_team_id"], "team-proj-1")
        self.assertEqual(fetched["schedule_id"], "schedule-attr-1")
        self.assertEqual(fetched["execution_kind"], "workflow_run_schedule")
        self.assertEqual(fetched["trigger"], "schedule")
        self.assertEqual(fetched["actor_kind"], "schedule")
        self.assertIsNone(fetched["actor_id"])
        self.assertEqual(fetched["delegator_user_id"], "usr-delegator")
        self.assertEqual(fetched["project_id"], "proj-1")
        self.assertEqual(fetched["project_task_id"], "ptask-1")

        listed = service.list_runs("wf_sched_attr")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["execution_team_id"], "team-proj-1")
        self.assertEqual(listed[0]["schedule_id"], "schedule-attr-1")
        self.assertEqual(listed[0]["trigger"], "schedule")
        self.assertIsNone(listed[0]["actor_id"])


if __name__ == "__main__":
    unittest.main()
