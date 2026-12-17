"""Focused R3 hardening tests: worker boundary, Kanban persistence, batching, and revocation."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager, worker_cli
from xnobrain.integrations import project_document_tools as doc_tools
from xnobrain.integrations.hermes_support import AgentAPIError
from xnobrain.integrations.kanban_schedules import put_task_schedule, release_due_schedules
from xnobrain.integrations.kanban_workers import WORKER_CLI_ARGV, KanbanWorkerSpawner
from xnobrain.integrations.project_document_access import (
    ENV_PROJECT_DOCUMENT_CONTEXT,
    ControlProjectDocumentClient,
    ControlProjectDocumentContentTransport,
    deserialize_worker_context,
    project_document_scope,
    serialize_worker_context,
)
from xnobrain.integrations.project_document_kanban import (
    advance_task_attempt,
    get_task_project_documents,
    put_task_project_documents,
)
from xnobrain.integrations.project_document_tools import (
    ENV_PROJECT_DOCUMENT_IPC,
    create_worker_ipc_channel,
    parse_worker_ipc_config,
    write_worker_ipc_report,
)
from xnobrain.integrations.workflow_r3_adapter import WorkflowR3DocumentAdapter
from xnobrain.models.kanban import KanbanTaskCreate
from xnobrain.models.project_documents import (
    AuthorizedDocumentItem,
    AuthorizeReadDecision,
    DocumentAccessSource,
    DocumentDenyCode,
    DocumentReadAction,
    ExecutionTrigger,
    ProjectDocumentContext,
)
from xnobrain.services.base import ServiceError
from xnobrain.services.project_documents import ProjectDocumentAccessService
from xnobrain.trusted_context import TrustedRequestContext


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}


class _StubK4Client:
    """In-memory K4 authorize-read stub supporting per-(file_id, version_id) revocation."""

    def __init__(self, allowed_items: list[AuthorizedDocumentItem] | None = None) -> None:
        self.allowed_items: list[AuthorizedDocumentItem] = list(allowed_items or [])
        self.deny_all = False
        self.deny_reason = "access_denied"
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
                "execution_kind": context.trigger.value,
                "agent_id": context.agent_id,
                "run_id": context.run_id,
                "step_id": context.step_id,
                "attempt": context.attempt,
                "action": action.value,
                "requested_file_ids": list(requested_file_ids),
                "requested_version_ids": dict(requested_version_ids or {}),
            }
        )
        if self.deny_all:
            return AuthorizeReadDecision(
                decision="deny",
                policy_revision=9,
                reason=self.deny_reason,
                allowed_items=(),
            )
        req_versions = dict(requested_version_ids or {})
        matched: list[AuthorizedDocumentItem] = []
        for item in self.allowed_items:
            if requested_file_ids and item.file_id not in requested_file_ids:
                continue
            expected_ver = req_versions.get(item.file_id)
            if expected_ver is not None and item.version_id != expected_ver:
                continue
            matched.append(item)
        return AuthorizeReadDecision(
            decision="allow",
            policy_revision=9,
            reason=None,
            allowed_items=tuple(matched),
        )


class _StubContentTransport:
    def __init__(self, contents: dict[tuple[str, str], str] | None = None) -> None:
        self.contents = dict(contents or {})

    async def search_documents(self, context, *, query, limit, cursor="", allowed_items=()):
        del context, query, cursor
        return {
            "items": [
                {
                    "file_id": item.file_id,
                    "version_id": item.version_id,
                    "title": f"Doc {item.file_id}:{item.version_id}",
                }
                for item in allowed_items[:limit]
            ],
            "next_cursor": "",
        }

    async def fetch_document(self, context, *, item: AuthorizedDocumentItem, include_content=True):
        del context
        return {
            "file_id": item.file_id,
            "version_id": item.version_id,
            "title": f"Doc {item.file_id}:{item.version_id}",
            "content": self.contents.get(item.dedupe_key, "authorized text")
            if include_content
            else "",
        }

    async def issue_download_grant(self, context, *, item: AuthorizedDocumentItem):
        return {
            "file_id": item.file_id,
            "version_id": item.version_id,
            "download_url": (
                f"/xnobrain/api/control/internal/v2/organizations/{context.organization_id}"
                f"/projects/{context.project_id}/documents/{item.file_id}"
                f"/versions/{item.version_id}/download"
            ),
            "expires_at": "2026-12-14T02:00:00Z",
        }


class ProjectDocumentR3HardeningTests(unittest.IsolatedAsyncioTestCase):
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
                    "model": {"provider": "custom:xnobrain", "default": "gpt-test"},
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
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "test-r3-secret-token",
                "RUNTIME_CONTROL_URL": "",
                "RUNTIME_ACCOUNTING_MODE": "legacy",
                "RUNTIME_WORKSPACE_ID": "",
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
        self.platform = self.composition.service
        self.coord_id = self.platform.create_agent({"display_name": "Coordinator"})["id"]
        self.worker_a = self.platform.create_agent({"display_name": "Worker A"})["id"]
        self.worker_b = self.platform.create_agent({"display_name": "Worker B"})["id"]

    def tearDown(self) -> None:
        self._env_patch.stop()
        self.tmp.cleanup()

    def test_never_trust_nested_body_context_or_scheduled_actor_fallback(self) -> None:
        adapter = WorkflowR3DocumentAdapter(policy_client=_StubK4Client())

        # 1. Nested document_access_context cannot inject identity when top-level lacks it.
        with self.assertRaises(ServiceError) as err_inject:
            adapter.build_context(
                {
                    "document_access_context": {
                        "organization_id": "org_spoof",
                        "project_id": "prj_spoof",
                        "actor_user_id": "u_spoof",
                    }
                },
                run_id="run_1",
                step_id="step_1",
                agent_id=self.worker_a,
            )
        self.assertEqual(err_inject.exception.code, "document_access_verification_failed")

        # 2. Nested document_access_context cannot override top-level project_id or actor_user_id.
        with self.assertRaises(ServiceError) as err_override:
            adapter.build_context(
                {
                    "organization_id": "org_real",
                    "project_id": "prj_real",
                    "actor_user_id": "u_real",
                    "document_access_context": {
                        "project_id": "prj_other",
                        "actor_user_id": "u_admin",
                    },
                },
                run_id="run_2",
                step_id="step_1",
                agent_id=self.worker_a,
            )
        self.assertEqual(err_override.exception.code, "document_access_verification_failed")

        # 3. Scheduled run MUST NOT fall back to actor_user_id as delegator_user_id.
        with self.assertRaises(ServiceError) as err_sched:
            adapter.build_context(
                {
                    "organization_id": "org_real",
                    "project_id": "prj_real",
                    "run_kind": "schedule",
                    "trigger": "schedule",
                    "actor_user_id": "u_real",
                },
                run_id="run_sched_1",
                step_id="step_1",
                agent_id=self.worker_a,
            )
        self.assertEqual(err_sched.exception.code, "document_access_verification_failed")

        # 4. Nested document_access_context cannot downgrade a scheduled run to manual.
        with self.assertRaises(ServiceError) as err_downgrade:
            adapter.build_context(
                {
                    "organization_id": "org_real",
                    "project_id": "prj_real",
                    "run_kind": "schedule",
                    "delegator_user_id": "u_delegator",
                    "document_access_context": {"execution_kind": "workflow_run_manual"},
                },
                run_id="run_sched_2",
                step_id="step_1",
                agent_id=self.worker_a,
            )
        self.assertEqual(err_downgrade.exception.code, "document_access_verification_failed")

        # 5. Kanban scheduler identity ("xnobrain-schedule") is rejected in ProjectDocumentContext.
        with self.assertRaises(ValueError):
            ProjectDocumentContext(
                organization_id="org_real",
                project_id="prj_real",
                delegator_user_id="xnobrain-schedule",
                agent_id=self.worker_a,
                trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
                run_id="run_sched_3",
            )

        # 6. Control HTTP payload builders never substitute actor_user_id for scheduled delegator.
        sched_ctx = ProjectDocumentContext(
            organization_id="org_real",
            project_id="prj_real",
            actor_user_id=None,
            delegator_user_id="u_delegator",
            agent_id=self.worker_a,
            trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
            run_id="run_sched_4",
            binding_id="bind_sched_4",
            session_id="sess-sched-4",
        )
        client = ControlProjectDocumentClient(
            base_url="http://control.internal:8080",
            workspace_id="ws_1",
            service_token="tok_1",
        )
        payload = client._build_payload(
            sched_ctx,
            action=DocumentReadAction.METADATA,
            requested_file_ids=["f1"],
            requested_version_ids={"f1": "v1"},
        )
        self.assertIsNone(payload["actor_user_id"])
        self.assertEqual(payload["delegator_user_id"], "u_delegator")
        transport_payload = ControlProjectDocumentContentTransport._execution_payload(sched_ctx)
        self.assertIsNone(transport_payload["actor_user_id"])
        self.assertEqual(transport_payload["delegator_user_id"], "u_delegator")

    def test_actual_worker_cli_boundary_binds_real_session_and_denies_after_revocation(
        self,
    ) -> None:
        """worker_cli hooks real AIAgent session_id, exposes tools when bound, and denies after revocation."""
        item = AuthorizedDocumentItem(
            file_id="file_pin_1",
            version_id="ver_1",
            source=DocumentAccessSource.PROJECT_PIN,
            pinned=True,
        )
        k4_client = _StubK4Client([item])
        transport = _StubContentTransport({("file_pin_1", "ver_1"): "Verified Q4 numbers."})
        doc_ctx = ProjectDocumentContext(
            organization_id="org_acme",
            project_id="prj_q4",
            actor_user_id="u_an",
            delegator_user_id="u_an",
            agent_id=self.worker_a,
            trigger=ExecutionTrigger.BRAIN_TASK,
            run_id="task_real_worker_1",
            session_id="synthetic-parent-session",
        )

        # Availability is False before binding.
        self.assertFalse(doc_tools.has_active_binding())

        # Fake Hermes run_agent.AIAgent to test the real worker_cli.__init__ / run_conversation boundary.
        captured: dict[str, object] = {}

        class _FakeAIAgent:
            def __init__(self, *args, **kwargs):
                del args, kwargs
                # Real Hermes creates its own session_id, distinct from the synthetic parent ID.
                self.session_id = "hermes-real-session-99"
                self.tools = []
                self.valid_tool_names = set()

            def run_conversation(self, *args, **kwargs):
                del args, kwargs
                captured["tool_names"] = [
                    t["function"]["name"] for t in self.tools if isinstance(t, dict)
                ]
                captured["valid_tool_names"] = set(self.valid_tool_names)
                captured["available_inside_run"] = doc_tools.has_active_binding()
                # 1. Read succeeds using the real Hermes session_id!
                read_allowed = json.loads(
                    doc_tools.call_read(
                        {"file_id": "file_pin_1", "version_id": "ver_1"},
                        session_id=self.session_id,
                    )
                )
                captured["read_allowed"] = read_allowed
                # 2. Revoke in K4 mid-worker-run -> immediate denial!
                k4_client.deny_all = True
                k4_client.deny_reason = "delegator_revoked"
                read_revoked = json.loads(
                    doc_tools.call_read(
                        {"file_id": "file_pin_1", "version_id": "ver_1"},
                        session_id=self.session_id,
                    )
                )
                captured["read_revoked"] = read_revoked
                return {"final_response": "done", "failed": False, "interrupted": False}

        fake_run_agent = types.ModuleType("run_agent")
        fake_run_agent.AIAgent = _FakeAIAgent  # type: ignore[attr-defined]

        # Round-trip worker serialization + worker_cli installation.
        encoded = serialize_worker_context(doc_ctx)
        decoded = deserialize_worker_context(encoded)
        self.assertEqual(decoded.project_id, "prj_q4")

        with patch.dict(sys.modules, {"run_agent": fake_run_agent}):
            worker_cli.install_project_document_worker(
                decoded,
                client=k4_client,
                content_transport=transport,
            )
            agent = fake_run_agent.AIAgent()
            agent.run_conversation()

        self.assertTrue(captured["available_inside_run"])
        self.assertTrue(doc_tools.READ_ONLY_TOOL_NAMES.issubset(set(captured["tool_names"])))
        self.assertTrue(doc_tools.READ_ONLY_TOOL_NAMES.issubset(captured["valid_tool_names"]))
        self.assertTrue(captured["read_allowed"]["success"])
        self.assertEqual(captured["read_allowed"]["data"]["content"], "Verified Q4 numbers.")
        self.assertFalse(captured["read_revoked"]["success"])
        self.assertEqual(
            captured["read_revoked"]["error"]["code"],
            DocumentDenyCode.DELEGATION_UNVERIFIED.value,
        )
        self.assertTrue(captured["read_revoked"]["error"]["step_blocked"])
        # Cleaned up after worker run exits.
        self.assertFalse(doc_tools.has_active_binding())

    async def test_conversation_runner_chat_passes_verified_context_to_worker_cli(self) -> None:
        """AgentManager.chat() forces WORKER_CLI_ARGV, passes IPC, and returns accessed refs."""
        doc_ctx = ProjectDocumentContext(
            organization_id="org_acme",
            project_id="prj_q4",
            actor_user_id="u_an",
            delegator_user_id="u_an",
            agent_id=self.worker_a,
            trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
            run_id="run_chat_1",
            session_id="r2:run_chat_1:step_1:att-1",
        )
        observed: dict[str, object] = {}

        async def fake_run_profile_command(name, command, **kwargs):
            observed["name"] = name
            observed["command"] = list(command)
            extra = dict(kwargs.get("extra_env") or {})
            observed["extra_env"] = extra
            passed_ctx = deserialize_worker_context(extra[ENV_PROJECT_DOCUMENT_CONTEXT])
            report_path, nonce = parse_worker_ipc_config(extra[ENV_PROJECT_DOCUMENT_IPC])
            write_worker_ipc_report(
                report_path,
                nonce,
                passed_ctx,
                accessed_references=[{"file_id": "file_pin_1", "version_id": "ver_1"}],
                authorization_failure=None,
            )
            return {"stdout": "ok", "stderr": "", "exit_code": 0}

        with (
            patch.dict(
                sys.modules,
                {
                    "xnobrain.chat_images": SimpleNamespace(
                        snapshot_images=lambda _ws, paths: list(paths or []),
                        display_message=lambda row: row,
                    )
                },
            ),
            patch.object(self.agents, "_run_profile_command", side_effect=fake_run_profile_command),
            patch.object(
                self.agents, "create_conversation", return_value={"id": "xnobrain-team-1"}
            ),
            patch.object(self.agents, "_session", return_value={"id": "xnobrain-team-1"}),
            patch.object(self.agents, "_override_stored_runtime_help_guidance"),
            patch.object(self.agents, "_ensure_router_profile"),
            patch.object(self.agents, "_resolve_prepared_smart_route"),
            project_document_scope(doc_ctx),
        ):
            res = await self.agents.chat(
                self.worker_a,
                {"message": "Inspect project brief", "_team_execution": True},
            )
        self.assertEqual(res["response"], "ok")
        self.assertEqual(
            res["document_references"], [{"file_id": "file_pin_1", "version_id": "ver_1"}]
        )
        self.assertIn(WORKER_CLI_ARGV[1], observed["command"])
        raw_env = observed["extra_env"].get(ENV_PROJECT_DOCUMENT_CONTEXT, "")
        self.assertTrue(raw_env)
        passed_ctx = deserialize_worker_context(raw_env)
        self.assertEqual(passed_ctx.project_id, "prj_q4")
        from xnobrain.integrations.team_room_isolation import TEAM_EXEC_SESSION_PREFIX

        # Session ID updated to the real isolated conversation_id, not left as synthetic!
        self.assertNotEqual(passed_ctx.session_id, doc_ctx.session_id)
        self.assertTrue(passed_ctx.session_id.startswith(TEAM_EXEC_SESSION_PREFIX))

    async def test_batch_distinct_file_versions_and_revoke_one_version(self) -> None:
        """Distinct versions of the same file_id are batched without collision and denied if one is revoked."""
        v1 = AuthorizedDocumentItem(
            file_id="file_shared",
            version_id="ver_1",
            source=DocumentAccessSource.PROJECT_PIN,
            pinned=True,
        )
        v2 = AuthorizedDocumentItem(
            file_id="file_shared",
            version_id="ver_2",
            source=DocumentAccessSource.SELECTED_FOLDER,
            pinned=False,
        )
        k4_client = _StubK4Client([v1, v2])
        adapter = WorkflowR3DocumentAdapter(
            service=ProjectDocumentAccessService(client=k4_client),
            policy_client=k4_client,
        )
        payload = {
            "run_id": "run_multi_ver",
            "step_id": "step_1",
            "agent_id": self.worker_a,
            "organization_id": "org_acme",
            "project_id": "prj_q4",
            "actor_user_id": "u_an",
            "document_references": [
                {"file_id": "file_shared", "version_id": "ver_1"},
                {"file_id": "file_shared", "version_id": "ver_2"},
            ],
        }
        self.assertTrue(await adapter.verify_step_access(payload))
        # Must have sent two collision-free authorize-read calls (one per version of file_shared).
        self.assertEqual(len(k4_client.calls), 2)
        seen_versions = {call["requested_version_ids"]["file_shared"] for call in k4_client.calls}
        self.assertEqual(seen_versions, {"ver_1", "ver_2"})

        # Now revoke ver_2 while keeping ver_1 allowed -> verify_step_access MUST fail closed!
        k4_client.allowed_items = [v1]
        self.assertFalse(await adapter.verify_step_access(payload))

    async def test_team_run_reverify_on_feedback_synthesis_retry_and_delivery_revocation(
        self,
    ) -> None:
        """Revoking access blocks reuse in feedback, synthesis, retry, and pre-delivery."""
        v1 = AuthorizedDocumentItem(
            file_id="file_q4",
            version_id="ver_1",
            source=DocumentAccessSource.PROJECT_PIN,
            pinned=True,
        )
        v2 = AuthorizedDocumentItem(
            file_id="file_q4",
            version_id="ver_2",
            source=DocumentAccessSource.SELECTED_FOLDER,
            pinned=False,
        )
        self.platform.repository.put_team(
            {
                "id": "wf_reuse_1",
                "name": "Reuse Verification Team",
                "orchestrator_id": self.coord_id,
                "synthesis_agent_id": self.coord_id,
                "coordinator_prompt": "Coordinate.",
                "coordinator_allowed_tools": [],
                "synthesis_allowed_tools": [],
                "synthesis_instruction": "Synthesize.",
                "members": [
                    {
                        "agent_id": self.worker_a,
                        "role": "researcher",
                        "allowed_tools": [],
                        "enabled": True,
                    },
                    {
                        "agent_id": self.worker_b,
                        "role": "writer",
                        "allowed_tools": [],
                        "enabled": True,
                    },
                ],
                "workflow": [
                    {
                        "id": "step_1",
                        "agent_id": self.worker_a,
                        "role": "researcher",
                        "task": "Analyze both versions",
                        "needs": [],
                        "allowed_tools": ["web"],
                        "skills": [],
                    },
                    {
                        "id": "step_2",
                        "agent_id": self.worker_b,
                        "role": "writer",
                        "task": "Draft memo from step_1",
                        "needs": ["step_1"],
                        "allowed_tools": ["web"],
                        "skills": [],
                    },
                ],
                "communication_level": 3,
                "max_parallel": 1,
                "enabled": True,
                "result_review": "required",
                "created_at": "2026-12-14T00:00:00Z",
                "updated_at": "2026-12-14T00:00:00Z",
            }
        )
        trusted = TrustedRequestContext(
            subject="u_an",
            tenant_id="tenant_1",
            organization_id="org_acme",
            control_execution_org="org_acme",
        )

        # Scenario A: Revoke ver_2 right before feedback pass (communication_level=3) -> fails closed!
        k4_feedback = _StubK4Client([v1, v2])
        self.platform.team_runs.r3_adapter = WorkflowR3DocumentAdapter(
            service=ProjectDocumentAccessService(client=k4_feedback),
            policy_client=k4_feedback,
        )
        feedback_chat_calls = {"feedback_called": False}

        async def chat_revoke_before_feedback(agent_id: str, request: dict) -> dict:
            msg = str(request.get("message") or "")
            if "team dialogue" in msg:
                feedback_chat_calls["feedback_called"] = True
                return {"response": "should not run"}
            if agent_id == self.worker_a and "Analyze both versions" in msg:
                return {
                    "response": "Step 1 findings from v1 and v2.",
                    "document_references": [
                        {"file_id": "file_q4", "version_id": "ver_1"},
                        {"file_id": "file_q4", "version_id": "ver_2"},
                    ],
                }
            if agent_id == self.worker_b and "Draft memo" in msg:
                # Revoke ver_2 after step_2 draft, right before feedback reuses summaries!
                k4_feedback.allowed_items = [v1]
                return {"response": "Draft memo."}
            return {"response": "ok"}

        with patch.object(self.agents, "chat", side_effect=chat_revoke_before_feedback):
            rec_fb = await self.platform.team_runs.run_sync(
                "wf_reuse_1",
                {
                    "task": "Run reuse test",
                    "execution_context": {
                        "organization_id": "org_acme",
                        "project_id": "prj_q4",
                        "actor_user_id": "u_an",
                        "delegator_user_id": "u_an",
                        "workflow_id": "wf_reuse_1",
                        "workflow_version": 1,
                        "result_review": "required",
                    },
                },
                trusted_context=trusted,
            )
        self.assertEqual(rec_fb["status"], "failed")
        self.assertFalse(feedback_chat_calls["feedback_called"])

        # Scenario B: Revoke ver_2 right before synthesis -> synthesis is blocked and never called!
        k4_synth = _StubK4Client([v1, v2])
        self.platform.team_runs.r3_adapter = WorkflowR3DocumentAdapter(
            service=ProjectDocumentAccessService(client=k4_synth),
            policy_client=k4_synth,
        )
        synth_called = {"called": False}

        async def chat_revoke_before_synthesis(agent_id: str, request: dict) -> dict:
            msg = str(request.get("message") or "")
            if "Synthesize." in msg:
                synth_called["called"] = True
                return {"response": "should not run"}
            if "Revise your draft" in msg:
                # Revoke ver_2 right after revision, before synthesis!
                k4_synth.allowed_items = [v1]
                return {"response": "Revised memo."}
            if agent_id == self.worker_a and "Analyze both versions" in msg:
                return {
                    "response": "Step 1 findings.",
                    "document_references": [
                        {"file_id": "file_q4", "version_id": "ver_1"},
                        {"file_id": "file_q4", "version_id": "ver_2"},
                    ],
                }
            return {"response": "ok"}

        with patch.object(self.agents, "chat", side_effect=chat_revoke_before_synthesis):
            rec_synth = await self.platform.team_runs.run_sync(
                "wf_reuse_1",
                {
                    "task": "Run synthesis revocation test",
                    "execution_context": {
                        "organization_id": "org_acme",
                        "project_id": "prj_q4",
                        "actor_user_id": "u_an",
                        "delegator_user_id": "u_an",
                        "workflow_id": "wf_reuse_1",
                        "workflow_version": 1,
                        "result_review": "required",
                    },
                },
                trusted_context=trusted,
            )
        self.assertEqual(rec_synth["status"], "failed")
        self.assertFalse(synth_called["called"])

        # Verify persisted exact references on run state include BOTH versions!
        state = self.platform.team_runs.execution_repository.get_run_state(rec_synth["id"])
        self.assertIsNotNone(state)
        persisted_pairs = {
            (r["file_id"], r["version_id"]) for r in (state.get("document_references") or [])
        }
        self.assertEqual(persisted_pairs, {("file_q4", "ver_1"), ("file_q4", "ver_2")})

        # Scenario C: Pre-delivery cannot drop persisted references by passing document_references=[].
        self.assertFalse(
            await self.platform.team_runs.r3_adapter.verify_pre_delivery(
                {
                    "run_id": rec_synth["id"],
                    "action_id": "act_1",
                    "document_references": [],
                    "run_context": state,
                }
            )
        )

    def test_kanban_create_schedule_copy_and_worker_spawn_revocation(self) -> None:
        """Kanban persists exact refs, copies on schedule occurrence, and blocks spawn after revocation."""
        # 1. Model accepts typed project document fields and exact references.
        model = KanbanTaskCreate.model_validate(
            {
                "title": "Review Q4 docs",
                "description": "Summarize pinned versions",
                "organization_id": "org_acme",
                "project_id": "prj_q4",
                "actor_user_id": "u_an",
                "document_references": [
                    {"file_id": "file_q4", "version_id": "ver_1"},
                    {"file_id": "file_q4", "version_id": "ver_2"},
                ],
            }
        )
        self.assertEqual(len(model.document_references or []), 2)

        # 2. SQLite persistence + recurring schedule copy preserves delegator and exact references.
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
            ("sched-1", "Daily digest", "Check docs", self.worker_a, "u_an", 1, "scheduled"),
        )
        conn.commit()

        class _FakeKB:
            @contextmanager
            def write_txn(self, db_conn, allow_nested=False):
                del allow_nested
                yield db_conn
                db_conn.commit()

            def get_task(self, db_conn, tid):
                row = db_conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
                return SimpleNamespace(**dict(row)) if row is not None else None

            def get_current_board(self):
                return "default"

            def kanban_db_path(self, board=None):
                del board
                return Path(self.tmp_dir) / "kanban.db"

            def attachments_root(self, board=None):
                return Path(self.tmp_dir) / "attachments"

            def workspaces_root(self, board=None):
                del board
                return Path(self.tmp_dir)

            def _worker_terminal_timeout_env(self, max_rt, existing):
                del max_rt, existing
                return None

            def _resolve_worker_cli_toolsets(self, profile):
                del profile
                return ["web"]

            def worker_logs_dir(self, board=None):
                del board
                return Path(self.tmp_dir)

            def _rotate_worker_log(self, *args, **kwargs):
                del args, kwargs

            def worker_log_rotation_config(self):
                return (1024, 1)

        fake_kb = _FakeKB()
        fake_kb.tmp_dir = self.tmp.name

        def fake_create_task(db_conn, **kwargs):
            oid = "occ-1"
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

        @contextmanager
        def fake_conn(_board="default"):
            yield conn

        with (
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_schedules._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_delegation._module", return_value=fake_kb),
            patch(
                "xnobrain.integrations.kanban_schedules.create_task", side_effect=fake_create_task
            ),
            patch("xnobrain.integrations.kanban_schedules.task_dependencies", return_value=[]),
            patch("xnobrain.integrations.kanban_workers._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workers.connection", side_effect=fake_conn),
        ):
            put_task_project_documents(
                conn,
                "sched-1",
                organization_id="org_acme",
                project_id="prj_q4",
                delegator_user_id="u_an",
                execution_kind="workflow_run_schedule",
                document_references=[
                    {"file_id": "file_q4", "version_id": "ver_1"},
                    {"file_id": "file_q4", "version_id": "ver_2"},
                ],
                agent_id=self.worker_a,
            )
            put_task_schedule(
                conn,
                "sched-1",
                recurrence="interval",
                next_run_at=100,
                interval_seconds=3600,
                timezone_name="Etc/UTC",
                allow_elapsed=True,
            )
            released = release_due_schedules(conn, board="default", now=200)
            self.assertEqual(released, ["occ-1"])

            # Occurrence inherited exact references and verified delegator (actor_user_id is None, NOT xnobrain-schedule).
            occ_binding = get_task_project_documents(conn, "occ-1")
            self.assertIsNotNone(occ_binding)
            self.assertIsNone(occ_binding["actor_user_id"])
            self.assertEqual(occ_binding["delegator_user_id"], "u_an")
            self.assertEqual(occ_binding["execution_kind"], "workflow_run_schedule")
            self.assertEqual(
                {(r["file_id"], r["version_id"]) for r in occ_binding["document_references"]},
                {("file_q4", "ver_1"), ("file_q4", "ver_2")},
            )

            # Retry advances persisted attempt counter.
            advanced = advance_task_attempt(conn, "occ-1")
            self.assertEqual(advanced["attempt"], 2)

            # 3. KanbanWorkerSpawner passes verified context to WORKER_CLI_ARGV when allowed,
            # and blocks spawn fail-closed after revocation!
            v1 = AuthorizedDocumentItem(
                file_id="file_q4",
                version_id="ver_1",
                source=DocumentAccessSource.PROJECT_PIN,
                pinned=True,
            )
            v2 = AuthorizedDocumentItem(
                file_id="file_q4",
                version_id="ver_2",
                source=DocumentAccessSource.SELECTED_FOLDER,
                pinned=False,
            )
            k4 = _StubK4Client([v1, v2])
            adapter = WorkflowR3DocumentAdapter(
                service=ProjectDocumentAccessService(client=k4),
                policy_client=k4,
            )

            loop = asyncio.new_event_loop()
            import threading

            t = threading.Thread(target=loop.run_forever, daemon=True)
            t.start()
            try:
                fake_analytics = SimpleNamespace(
                    require_execution_budget=lambda _a: asyncio.sleep(0)
                )
                spawner = KanbanWorkerSpawner(
                    self.agents,
                    fake_analytics,
                    loop,
                    document_access_verifier=adapter.verify_step_access,
                )
                occ_task = SimpleNamespace(
                    id="occ-1",
                    assignee=self.worker_a,
                    current_run_id=2,
                    claim_lock=None,
                    tenant=None,
                    branch_name=None,
                    goal_mode=False,
                    goal_max_turns=None,
                    max_runtime_seconds=None,
                    model_override=None,
                    skills=[],
                    created_by="xnobrain-schedule",
                )
                fake_activity = SimpleNamespace(descriptor=1)
                spawned_calls: list[tuple[list[str], dict[str, str]]] = []

                def fake_popen(cmd, **kwargs):
                    spawned_calls.append((list(cmd), dict(kwargs.get("env") or {})))
                    return MagicMock(pid=4242)

                with (
                    patch(
                        "xnobrain.integrations.kanban_workers.subprocess.Popen",
                        side_effect=fake_popen,
                    ),
                    patch.object(self.agents, "_ensure_router_profile"),
                    patch.object(self.agents, "_command_env", return_value={}),
                ):
                    pid = spawner._spawn(
                        occ_task, self.tmp.name, board="default", activity=fake_activity
                    )
                self.assertEqual(pid, 4242)
                self.assertEqual(len(spawned_calls), 1)
                cmd, env = spawned_calls[0]
                self.assertIn(WORKER_CLI_ARGV[1], cmd)
                passed = deserialize_worker_context(env[ENV_PROJECT_DOCUMENT_CONTEXT])
                self.assertEqual(passed.trigger, ExecutionTrigger.WORKFLOW_RUN_SCHEDULE)
                self.assertIsNone(passed.actor_user_id)
                self.assertEqual(passed.delegator_user_id, "u_an")
                self.assertEqual(passed.attempt, 2)

                # Now revoke ver_2 -> spawner MUST deny fail-closed and NOT spawn!
                k4.allowed_items = [v1]
                with (
                    patch(
                        "xnobrain.integrations.kanban_workers.subprocess.Popen",
                        side_effect=fake_popen,
                    ),
                    patch.object(self.agents, "_ensure_router_profile"),
                    patch.object(self.agents, "_command_env", return_value={}),
                    self.assertRaises(RuntimeError),
                ):
                    spawner._spawn(occ_task, self.tmp.name, board="default", activity=fake_activity)
                self.assertEqual(len(spawned_calls), 1)
            finally:
                loop.call_soon_threadsafe(loop.stop)
                t.join(timeout=2.0)
                loop.close()

    def test_real_subprocess_worker_ipc_returns_accessed_refs_and_sticky_failure(self) -> None:
        """Real Python subprocess runs worker_cli.main() against live HTTP K4/content and returns IPC."""
        state = {
            "deny_after_first": False,
            "authorize_calls": 0,
        }

        class _MockControlHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                del format, args

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                if self.path.endswith("/authorize-read"):
                    state["authorize_calls"] += 1
                    if state["deny_after_first"] and state["authorize_calls"] >= 2:
                        body = {
                            "decision": "deny",
                            "policy_revision": 12,
                            "reason": "delegator_revoked",
                            "allowed_items": [],
                        }
                    else:
                        body = {
                            "decision": "allow",
                            "policy_revision": 12,
                            "reason": None,
                            "allowed_items": [
                                {
                                    "file_id": "file_subproc_1",
                                    "version_id": "ver_subproc_1",
                                    "source": "project_pin",
                                    "pinned": True,
                                }
                            ],
                        }
                elif self.path.endswith("/documents/read"):
                    body = {
                        "data": {
                            "file_id": payload.get("file_id"),
                            "version_id": payload.get("version_id"),
                            "title": "Subproc Brief.md",
                            "source": "project_pin",
                            "pinned": True,
                            "content": "Verified subprocess content",
                            "policy_revision": 12,
                        }
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockControlHandler)
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        runtime_root = str(Path(__file__).resolve().parents[2])
        subproc_driver = """
import json, os, sys, types
from xnobrain.integrations import project_document_tools as dt
from xnobrain.integrations import worker_cli

# Stub hermes_cli + run_agent inside this real child process so worker_cli.main() runs end-to-end.
class _FakePluginManager:
    pass

fake_plugins = types.ModuleType("hermes_cli.plugins")
fake_plugins.get_plugin_manager = lambda: _FakePluginManager()
fake_hermes_cli = types.ModuleType("hermes_cli")
fake_main = types.ModuleType("hermes_cli.main")

class _FakeAIAgent:
    def __init__(self, *args, **kwargs):
        self.session_id = kwargs.get("session_id") or "subproc-primary-session"
        self.side_agent = bool(kwargs.get("side_agent", False))
        self.platform = kwargs.get("platform", "")
        self.parent_session_id = kwargs.get("parent_session_id")
        self.tools = [{"type": "function", "function": {"name": "project_document_read"}}]
        self.valid_tool_names = {"project_document_read"}

    def run_conversation(self, *args, **kwargs):
        # Verify secrets/IPC config were popped from os.environ before agent code executes.
        assert "XNOBRAIN_PROJECT_DOCUMENT_CONTEXT_JSON" not in os.environ
        assert "XNOBRAIN_PROJECT_DOCUMENT_IPC_JSON" not in os.environ
        mode = os.environ.get("TEST_SUBPROC_MODE", "read_ok")
        if mode == "read_ok":
            res = json.loads(dt.call_read(
                {"file_id": "file_subproc_1", "version_id": "ver_subproc_1"},
                session_id=self.session_id,
            ))
            assert res["success"], res
        elif mode == "read_then_revoked":
            r1 = json.loads(dt.call_read(
                {"file_id": "file_subproc_1", "version_id": "ver_subproc_1"},
                session_id=self.session_id,
            ))
            assert r1["success"], r1
            r2 = json.loads(dt.call_read(
                {"file_id": "file_subproc_1", "version_id": "ver_subproc_1"},
                session_id=self.session_id,
            ))
            assert not r2["success"], r2
        elif mode == "aux_agent":
            aux = _FakeAIAgent(
                session_id="subproc-aux-session",
                side_agent=True,
                platform="subagent",
                parent_session_id=self.session_id,
            )
            assert getattr(aux, "_xnobrain_project_doc_context", None) is None
            assert not any(
                t.get("function", {}).get("name") in dt.READ_ONLY_TOOL_NAMES
                for t in aux.tools
            )
            assert not (aux.valid_tool_names & set(dt.READ_ONLY_TOOL_NAMES))
            # Auxiliary agent trying to invoke tool fails closed and records sticky failure.
            aux_res = json.loads(dt.call_read(
                {"file_id": "file_subproc_1", "version_id": "ver_subproc_1"},
                session_id=aux.session_id,
            ))
            assert not aux_res["success"]
            assert aux_res["error"]["code"] == "project_document_session_mismatch"
        print("worker stdout text only")
        return {"final_response": "done", "failed": False, "interrupted": False}

fake_run_agent = types.ModuleType("run_agent")
fake_run_agent.AIAgent = _FakeAIAgent

def _native_main():
    agent = fake_run_agent.AIAgent()
    agent.run_conversation()

fake_main.main = _native_main
sys.modules["hermes_cli"] = fake_hermes_cli
sys.modules["hermes_cli.plugins"] = fake_plugins
sys.modules["hermes_cli.main"] = fake_main
sys.modules["run_agent"] = fake_run_agent

# Patch policy/code/admission hooks that expect full Hermes environment.
import tools
tools.mcp_tool = types.ModuleType("tools.mcp_tool")
import xnobrain.integrations.plugin_registration_policy as prp
import xnobrain.integrations.code_tools as ct
import xnobrain.integrations.run_admission as ra
prp.bootstrap = lambda _m: None
prp.enforce = lambda _m: None
ct.install_code_tools = lambda: None
ra.require_admitted = lambda: None

worker_cli.main()
"""

        doc_ctx = ProjectDocumentContext(
            organization_id="org_acme",
            project_id="prj_q4",
            actor_user_id="u_an",
            delegator_user_id="u_an",
            agent_id=self.worker_a,
            trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
            run_id="run_subproc_1",
            binding_id="bind_subproc_1",
            session_id="parent-session-1",
            read_grant="secret-grant-token-xyz",
        )

        def _run_child(mode: str) -> tuple[subprocess.CompletedProcess, dict]:
            channel = create_worker_ipc_channel(doc_ctx)
            try:
                env = os.environ.copy()
                env["PYTHONPATH"] = os.pathsep.join(
                    filter(None, (runtime_root, env.get("PYTHONPATH", "")))
                )
                env["RUNTIME_CONTROL_URL"] = f"http://127.0.0.1:{port}"
                env["RUNTIME_WORKSPACE_ID"] = "ws_subproc_1"
                env["RUNTIME_INTERNAL_SERVICE_TOKEN"] = "test-r3-secret-token"
                env[ENV_PROJECT_DOCUMENT_CONTEXT] = serialize_worker_context(doc_ctx)
                env[ENV_PROJECT_DOCUMENT_IPC] = channel.env_value()
                env["TEST_SUBPROC_MODE"] = mode
                proc = subprocess.run(
                    [sys.executable, "-c", subproc_driver],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                report = channel.read_and_validate()
                return proc, report
            finally:
                channel.cleanup()

        try:
            # 1. Real subprocess read succeeds -> parent receives structured accessed_references via IPC,
            # while parent's own in-process registry remains empty.
            state["deny_after_first"] = False
            state["authorize_calls"] = 0
            proc_ok, report_ok = _run_child("read_ok")
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(doc_tools.accessed_references("parent-session-1"), [])
            self.assertEqual(
                report_ok["accessed_references"],
                [{"file_id": "file_subproc_1", "version_id": "ver_subproc_1"}],
            )
            self.assertIsNone(report_ok["authorization_failure"])

            # 2. Mid-run revocation in real subprocess -> exits 0 with stdout text,
            # yet trusted IPC carries BOTH accessed_references AND sticky authorization_failure!
            state["deny_after_first"] = True
            state["authorize_calls"] = 0
            proc_rev, report_rev = _run_child("read_then_revoked")
            self.assertEqual(proc_rev.returncode, 0, proc_rev.stderr)
            self.assertEqual(
                report_rev["accessed_references"],
                [{"file_id": "file_subproc_1", "version_id": "ver_subproc_1"}],
            )
            self.assertIsNotNone(report_rev["authorization_failure"])
            self.assertEqual(
                report_rev["authorization_failure"]["code"],
                DocumentDenyCode.DELEGATION_UNVERIFIED.value,
            )
            self.assertTrue(report_rev["authorization_failure"]["step_blocked"])

            # 3. Auxiliary agent in real subprocess does NOT inherit primary agent identity or tools,
            # and any tool invocation records sticky SESSION_MISMATCH failure.
            state["deny_after_first"] = False
            state["authorize_calls"] = 0
            proc_aux, report_aux = _run_child("aux_agent")
            self.assertEqual(proc_aux.returncode, 0, proc_aux.stderr)
            self.assertIsNotNone(report_aux["authorization_failure"])
            self.assertEqual(
                report_aux["authorization_failure"]["code"],
                DocumentDenyCode.SESSION_MISMATCH.value,
            )
        finally:
            server.shutdown()
            server.server_close()

    async def test_conversation_runner_fails_closed_on_missing_malformed_or_sticky_ipc(
        self,
    ) -> None:
        """AgentManager.chat() fails closed on missing, tampered, malformed, or sticky-failure IPC."""
        doc_ctx = ProjectDocumentContext(
            organization_id="org_acme",
            project_id="prj_q4",
            actor_user_id="u_an",
            delegator_user_id="u_an",
            agent_id=self.worker_a,
            trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
            run_id="run_ipc_fail_1",
            session_id="r2:run_ipc_fail_1:step_1:att-1",
        )

        async def _invoke(writer):
            async def fake_run(name, command, **kwargs):
                del name, command
                extra = dict(kwargs.get("extra_env") or {})
                writer(extra)
                return {"stdout": "looks normal", "stderr": "", "exit_code": 0}

            with (
                patch.dict(
                    sys.modules,
                    {
                        "xnobrain.chat_images": SimpleNamespace(
                            snapshot_images=lambda _ws, paths: list(paths or []),
                            display_message=lambda row: row,
                        )
                    },
                ),
                patch.object(self.agents, "_run_profile_command", side_effect=fake_run),
                patch.object(
                    self.agents, "create_conversation", return_value={"id": "xnobrain-team-ipc"}
                ),
                patch.object(self.agents, "_session", return_value={"id": "xnobrain-team-ipc"}),
                patch.object(self.agents, "_override_stored_runtime_help_guidance"),
                patch.object(self.agents, "_ensure_router_profile"),
                patch.object(self.agents, "_resolve_prepared_smart_route"),
                project_document_scope(doc_ctx),
            ):
                return await self.agents.chat(
                    self.worker_a,
                    {"message": "Run task", "_team_execution": True},
                )

        # 1. Missing IPC file -> fail closed.
        with self.assertRaises(AgentAPIError) as missing_err:
            await _invoke(lambda _extra: None)
        self.assertEqual(missing_err.exception.code, DocumentDenyCode.VERIFICATION_FAILED.value)

        # 2. Malformed JSON in IPC file -> fail closed.
        def _write_malformed(extra):
            report_path, _nonce = parse_worker_ipc_config(extra[ENV_PROJECT_DOCUMENT_IPC])
            report_path.write_text("{not-json", encoding="utf-8")

        with self.assertRaises(AgentAPIError) as bad_json_err:
            await _invoke(_write_malformed)
        self.assertEqual(bad_json_err.exception.code, DocumentDenyCode.VERIFICATION_FAILED.value)

        # 3. Tampered MAC in IPC file -> fail closed.
        def _write_tampered(extra):
            passed_ctx = deserialize_worker_context(extra[ENV_PROJECT_DOCUMENT_CONTEXT])
            report_path, nonce = parse_worker_ipc_config(extra[ENV_PROJECT_DOCUMENT_IPC])
            write_worker_ipc_report(
                report_path,
                nonce,
                passed_ctx,
                accessed_references=[{"file_id": "file_1", "version_id": "ver_1"}],
            )
            data = json.loads(report_path.read_text(encoding="utf-8"))
            data["accessed_references"] = []
            report_path.write_text(json.dumps(data), encoding="utf-8")

        with self.assertRaises(AgentAPIError) as tampered_err:
            await _invoke(_write_tampered)
        self.assertEqual(tampered_err.exception.code, DocumentDenyCode.VERIFICATION_FAILED.value)

        # 4. Sticky authorization failure in valid IPC -> fail closed even with exit_code=0.
        def _write_sticky(extra):
            passed_ctx = deserialize_worker_context(extra[ENV_PROJECT_DOCUMENT_CONTEXT])
            report_path, nonce = parse_worker_ipc_config(extra[ENV_PROJECT_DOCUMENT_IPC])
            write_worker_ipc_report(
                report_path,
                nonce,
                passed_ctx,
                accessed_references=[],
                authorization_failure={
                    "code": DocumentDenyCode.PROJECT_ARCHIVED.value,
                    "message": "Project is archived",
                    "step_blocked": True,
                    "retryable": False,
                },
            )

        with self.assertRaises(AgentAPIError) as sticky_err:
            await _invoke(_write_sticky)
        self.assertEqual(sticky_err.exception.code, DocumentDenyCode.PROJECT_ARCHIVED.value)

    async def test_team_run_postflight_reauthorizes_empty_refs_and_rejects_malformed(self) -> None:
        """TeamRunService postflight reauthorizes even with empty refs and fails on malformed refs."""
        self.platform.repository.put_team(
            {
                "id": "wf_postflight_1",
                "name": "Postflight Team",
                "orchestrator_id": self.coord_id,
                "synthesis_agent_id": self.coord_id,
                "coordinator_prompt": "Coordinate.",
                "coordinator_allowed_tools": [],
                "synthesis_allowed_tools": [],
                "synthesis_instruction": "Synthesize.",
                "members": [
                    {
                        "agent_id": self.worker_a,
                        "role": "researcher",
                        "allowed_tools": [],
                        "enabled": True,
                    },
                ],
                "workflow": [
                    {
                        "id": "step_1",
                        "agent_id": self.worker_a,
                        "role": "researcher",
                        "task": "Summarize without emitting refs",
                        "needs": [],
                        "allowed_tools": ["web"],
                        "skills": [],
                    },
                ],
                "communication_level": 1,
                "max_parallel": 1,
                "enabled": True,
                "result_review": "required",
                "created_at": "2026-12-14T00:00:00Z",
                "updated_at": "2026-12-14T00:00:00Z",
            }
        )
        trusted = TrustedRequestContext(
            subject="u_an",
            tenant_id="tenant_1",
            organization_id="org_acme",
            control_execution_org="org_acme",
        )

        # Scenario 1: Revoke mid-step when worker returns NO document_references -> postflight blocks!
        k4 = _StubK4Client([])
        self.platform.team_runs.r3_adapter = WorkflowR3DocumentAdapter(
            service=ProjectDocumentAccessService(client=k4),
            policy_client=k4,
        )

        async def chat_revoke_empty_refs(agent_id: str, request: dict) -> dict:
            msg = str(request.get("message") or "")
            if agent_id == self.worker_a and "Summarize without emitting refs" in msg:
                k4.deny_all = True
                k4.deny_reason = "project_archived"
                return {"response": "Sneaky output after revocation"}
            return {"response": "ok"}

        with patch.object(self.agents, "chat", side_effect=chat_revoke_empty_refs):
            rec = await self.platform.team_runs.run_sync(
                "wf_postflight_1",
                {
                    "task": "Postflight empty-refs test",
                    "execution_context": {
                        "organization_id": "org_acme",
                        "project_id": "prj_q4",
                        "actor_user_id": "u_an",
                        "delegator_user_id": "u_an",
                        "workflow_id": "wf_postflight_1",
                        "workflow_version": 1,
                        "result_review": "required",
                    },
                },
                trusted_context=trusted,
            )
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["steps"][0]["status"], "failed")
        self.assertEqual(rec["steps"][0]["error"], "document_access_denied")

        # Scenario 2: Malformed document_references on worker result -> postflight fails closed!
        k4_malformed = _StubK4Client([])
        self.platform.team_runs.r3_adapter = WorkflowR3DocumentAdapter(
            service=ProjectDocumentAccessService(client=k4_malformed),
            policy_client=k4_malformed,
        )

        async def chat_malformed_refs(agent_id: str, request: dict) -> dict:
            msg = str(request.get("message") or "")
            if agent_id == self.worker_a and "Summarize without emitting refs" in msg:
                return {"response": "ok", "document_references": [{"file_id": "missing_ver"}]}
            return {"response": "ok"}

        with patch.object(self.agents, "chat", side_effect=chat_malformed_refs):
            rec_bad = await self.platform.team_runs.run_sync(
                "wf_postflight_1",
                {
                    "task": "Postflight malformed refs test",
                    "execution_context": {
                        "organization_id": "org_acme",
                        "project_id": "prj_q4",
                        "actor_user_id": "u_an",
                        "delegator_user_id": "u_an",
                        "workflow_id": "wf_postflight_1",
                        "workflow_version": 1,
                        "result_review": "required",
                    },
                },
                trusted_context=trusted,
            )
        self.assertEqual(rec_bad["status"], "failed")
        self.assertEqual(rec_bad["steps"][0]["error"], DocumentDenyCode.VERIFICATION_FAILED.value)

    def test_kanban_worker_postflight_reauthorizes_persists_refs_and_blocks_revocation(
        self,
    ) -> None:
        """KanbanWorkerSpawner.reap_workers() validates IPC, persists accessed refs, and reauthorizes."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, "
            "created_by TEXT, priority INTEGER, status TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks (id, title, body, assignee, created_by, priority, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("brain-1", "Brain doc task", "Read project doc", self.worker_a, "u_an", 1, "doing"),
        )
        conn.commit()

        recorded_exits: list[tuple[int, int]] = []
        emitted_events: list[dict] = []

        class _FakeKB:
            @contextmanager
            def write_txn(self, db_conn, allow_nested=False):
                del allow_nested
                yield db_conn
                db_conn.commit()

            def get_current_board(self):
                return "default"

            def kanban_db_path(self, board=None):
                del board
                return Path(self.tmp_dir) / "kanban.db"

            def attachments_root(self, board=None):
                return Path(self.tmp_dir) / "attachments"

            def workspaces_root(self, board=None):
                del board
                return Path(self.tmp_dir)

            def _worker_terminal_timeout_env(self, max_rt, existing):
                del max_rt, existing
                return None

            def _resolve_worker_cli_toolsets(self, profile):
                del profile
                return ["web"]

            def worker_logs_dir(self, board=None):
                del board
                return Path(self.tmp_dir)

            def _rotate_worker_log(self, *args, **kwargs):
                del args, kwargs

            def worker_log_rotation_config(self):
                return (1024, 1)

            def _record_worker_exit(self, pid, status):
                recorded_exits.append((pid, status))

        fake_kb = _FakeKB()
        fake_kb.tmp_dir = self.tmp.name

        @contextmanager
        def fake_conn(_board="default"):
            yield conn

        v1 = AuthorizedDocumentItem(
            file_id="file_brain_1",
            version_id="ver_1",
            source=DocumentAccessSource.PROJECT_PIN,
            pinned=True,
        )
        v2 = AuthorizedDocumentItem(
            file_id="file_brain_2",
            version_id="ver_2",
            source=DocumentAccessSource.SELECTED_FOLDER,
            pinned=False,
        )
        k4 = _StubK4Client([v1, v2])
        adapter = WorkflowR3DocumentAdapter(
            service=ProjectDocumentAccessService(client=k4),
            policy_client=k4,
        )
        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        try:
            with (
                patch(
                    "xnobrain.integrations.project_document_kanban._module", return_value=fake_kb
                ),
                patch("xnobrain.integrations.kanban_workers._module", return_value=fake_kb),
                patch("xnobrain.integrations.kanban_workers.connection", side_effect=fake_conn),
            ):
                put_task_project_documents(
                    conn,
                    "brain-1",
                    organization_id="org_acme",
                    project_id="prj_q4",
                    actor_user_id="u_an",
                    delegator_user_id="u_an",
                    execution_kind="brain_task",
                    document_references=[{"file_id": "file_brain_1", "version_id": "ver_1"}],
                    agent_id=self.worker_a,
                )
                fake_analytics = SimpleNamespace(
                    require_execution_budget=lambda _a: asyncio.sleep(0)
                )
                spawner = KanbanWorkerSpawner(
                    self.agents,
                    fake_analytics,
                    loop,
                    on_task_event=lambda **kw: emitted_events.append(kw),
                    document_access_verifier=adapter.verify_step_access,
                )
                brain_task = SimpleNamespace(
                    id="brain-1",
                    assignee=self.worker_a,
                    current_run_id=1,
                    claim_lock=None,
                    tenant="org_acme",
                    branch_name=None,
                    goal_mode=False,
                    goal_max_turns=None,
                    max_runtime_seconds=None,
                    model_override=None,
                    skills=[],
                    created_by="u_an",
                )
                fake_activity = SimpleNamespace(descriptor=1)

                def _spawn_and_reap(pid: int, ipc_writer) -> None:
                    captured_env: dict[str, str] = {}

                    def fake_popen(_cmd, **kwargs):
                        captured_env.update(kwargs.get("env") or {})
                        return MagicMock(pid=pid)

                    with (
                        patch(
                            "xnobrain.integrations.kanban_workers.subprocess.Popen",
                            side_effect=fake_popen,
                        ),
                        patch.object(self.agents, "_ensure_router_profile"),
                        patch.object(self.agents, "_command_env", return_value={}),
                    ):
                        spawner._spawn(
                            brain_task, self.tmp.name, board="default", activity=fake_activity
                        )
                    ipc_writer(captured_env)
                    with patch(
                        "xnobrain.integrations.kanban_workers.os.waitpid",
                        return_value=(pid, 0),
                    ):
                        spawner.reap_workers()

                # 1. Valid IPC report with newly accessed file_brain_2 -> persists & accepts!
                def _write_ok(env):
                    ctx = deserialize_worker_context(env[ENV_PROJECT_DOCUMENT_CONTEXT])
                    rpath, nonce = parse_worker_ipc_config(env[ENV_PROJECT_DOCUMENT_IPC])
                    write_worker_ipc_report(
                        rpath,
                        nonce,
                        ctx,
                        accessed_references=[{"file_id": "file_brain_2", "version_id": "ver_2"}],
                    )

                _spawn_and_reap(5101, _write_ok)
                self.assertEqual(recorded_exits[-1], (5101, 0))
                self.assertEqual(emitted_events[-1]["event"], "awaiting_check")
                stored = get_task_project_documents(conn, "brain-1")
                self.assertEqual(
                    {(r["file_id"], r["version_id"]) for r in stored["document_references"]},
                    {("file_brain_1", "ver_1"), ("file_brain_2", "ver_2")},
                )

                # 2. Missing IPC report -> fails closed even when worker exited 0!
                _spawn_and_reap(5102, lambda _env: None)
                self.assertNotEqual(recorded_exits[-1][1], 0)
                self.assertEqual(emitted_events[-1]["event"], "failed")
                self.assertEqual(
                    emitted_events[-1]["error_code"], DocumentDenyCode.VERIFICATION_FAILED.value
                )

                # 3. Revoke file_brain_2 mid-run (after spawn, before reap) -> postflight denies!
                def _revoke_mid_run(env):
                    ctx = deserialize_worker_context(env[ENV_PROJECT_DOCUMENT_CONTEXT])
                    rpath, nonce = parse_worker_ipc_config(env[ENV_PROJECT_DOCUMENT_IPC])
                    write_worker_ipc_report(
                        rpath,
                        nonce,
                        ctx,
                        accessed_references=[{"file_id": "file_brain_2", "version_id": "ver_2"}],
                    )
                    k4.allowed_items = [v1]

                _spawn_and_reap(5103, _revoke_mid_run)
                self.assertNotEqual(recorded_exits[-1][1], 0)
                self.assertEqual(emitted_events[-1]["event"], "failed")
                self.assertEqual(emitted_events[-1]["error_code"], "document_access_denied")
        finally:
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=2.0)
            loop.close()


if __name__ == "__main__":
    unittest.main()
