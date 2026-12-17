"""Realistic source tests for invocation-level delivery gating, test isolation, and queued policy recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.integrations.workflow_delivery_guard import (
    bind_invocation_gate,
    deserialize_worker_invocation_policy,
    enforce_agent_tool_policy,
    guard_tool_call,
    install_handle_function_call_guard,
    serialize_worker_invocation_policy,
)
from xnobrain.models.workflow_execution import RUNTIME_DELIVERY_GATE_CAPABILITY
from xnobrain.repositories.files import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.services.team_runs import TeamRunService
from xnobrain.services.workflow_delivery_gate import (
    DEFAULT_TEST_RUN_TOOLSETS,
    DENY_ALL_TOOLSET_SENTINEL,
    build_invocation_gate,
    extract_tools_used,
    filter_toolsets_for_execution,
    is_general_purpose_bypass_tool,
)
from xnobrain.trusted_context import TrustedRequestContext

_TRUSTED_CONTROL = TrustedRequestContext(
    subject="user-1",
    tenant_id="personal-user-1",
    organization_id="",
    control_execution_org="org-1",
)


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
        self.conversation_runs = None
        self.team_runs = None

    def get_team(self, team_id: str) -> dict:
        return self.repository.get_team(team_id)

    def _build_team_workflow(self, team: dict, body: dict) -> list[dict]:
        raw = body.get("workflow") or team.get("workflow") or []
        return [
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
            for step in raw
        ]

    def _team_agents_index(self) -> dict:
        return {
            "coord": {"id": "coord", "display_name": "Coordinator", "model": "gpt-test"},
            "worker-a": {"id": "worker-a", "display_name": "Worker A", "model": "gpt-test"},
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


class _FakeAdmissionClient:
    def __init__(self):
        self.receipts: list[tuple[dict, str]] = []
        self.claimed = 0

    async def register(self, run_id: str, kind: str = "team", immediate: bool = False) -> dict:
        del kind, immediate
        return {"id": f"adm-{run_id}", "state": "offered"}

    async def observe(self, admission_id: str) -> dict:
        return {"id": admission_id, "state": "offered"}

    async def claim(self, offer: dict) -> dict:
        self.claimed += 1
        return {**offer, "state": "starting"}

    async def receipt(self, admission: dict, state: str) -> None:
        self.receipts.append((dict(admission), state))

    async def close(self) -> None:
        return None


class WorkflowDeliveryGatingP0Tests(unittest.IsolatedAsyncioTestCase):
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
        team_id: str,
        *,
        allowed_tools: list[str],
        coordinator_allowed_tools: list[str] | None = None,
        synthesis_allowed_tools: list[str] | None = None,
        result_review: str = "required",
    ) -> dict:
        team = {
            "id": team_id,
            "name": "Gated Workflow",
            "orchestrator_id": "coord",
            "synthesis_agent_id": "coord",
            "coordinator_prompt": "Plan carefully.",
            "coordinator_allowed_tools": list(coordinator_allowed_tools or []),
            "synthesis_allowed_tools": list(synthesis_allowed_tools or []),
            "synthesis_instruction": "Summarize findings.",
            "members": [
                {"agent_id": "worker-a", "role": "executor", "allowed_tools": [], "enabled": True}
            ],
            "workflow": [
                {
                    "id": "step-1",
                    "agent_id": "worker-a",
                    "role": "executor",
                    "task": "Execute gated step",
                    "needs": [],
                    "allowed_tools": list(allowed_tools),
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
        self.repository.put_team(team)
        return team

    async def test_empty_allowed_tools_must_deny_and_never_fallback_to_defaults(self) -> None:
        """Empty allowed tool lists and all-stripped lists deny all tools."""
        self._put_team("wf_empty", allowed_tools=[], result_review="required")
        observed_requests: list[dict] = []
        real_tool_calls = 0

        def real_invoke(name: str, args: dict) -> str:
            nonlocal real_tool_calls
            real_tool_calls += 1
            return json.dumps({"ok": True, "name": name, "args": args})

        async def handler(agent_id: str, request: dict) -> dict:
            observed_requests.append({"agent_id": agent_id, **request})
            gate = request.get("_workflow_invocation_gate")
            if gate is not None:
                fake_agent = SimpleNamespace(
                    tools=[{"type": "function", "function": {"name": "read_file"}}],
                    valid_tool_names={"read_file"},
                    enabled_toolsets=["file", "terminal"],
                    _invoke_tool=real_invoke,
                )
                enforce_agent_tool_policy(fake_agent, gate)
                self.assertEqual(fake_agent.tools, [])
                self.assertEqual(fake_agent.valid_tool_names, set())
                self.assertEqual(fake_agent.enabled_toolsets, [])
                denied_raw = fake_agent._invoke_tool("read_file", {"path": "/etc/passwd"})
                denied = json.loads(denied_raw)
                self.assertTrue(denied["blocked"])
                self.assertEqual(denied["code"], "tool_not_allowed")
            return {"response": "Completed without tools."}

        service = TeamRunService(self.repository, _FakeAgents(handler), self.platform)
        rec = await service.run_sync(
            "wf_empty",
            {
                "task": "Run with empty allowed tools",
                "execution_context": {
                    "org_id": "org-1",
                    "workflow_id": "wf-empty",
                    "workflow_version": 1,
                    "result_review": "required",
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(real_tool_calls, 0)
        # Every stage (coordinator, step, synthesis) explicitly receives toolsets=[] and _deny_all_tools=True.
        self.assertEqual(len(observed_requests), 3)
        for req in observed_requests:
            self.assertEqual(req["toolsets"], [])
            self.assertTrue(req["_deny_all_tools"])

        # Also verify AgentManager._prepare_chat_command emits DENY_ALL_TOOLSET_SENTINEL.
        import sys

        from xnobrain.integrations import AgentManager

        agent_mgr = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=self.data_dir / "legacy-agents",
        )
        worker_profile = self.profiles / "worker-a"
        (worker_profile / "workspace").mkdir(parents=True, exist_ok=True)
        (worker_profile / "config.yaml").write_text(
            "model:\n  default: gpt-test\n", encoding="utf-8"
        )
        with patch.dict(
            sys.modules,
            {"xnobrain.chat_images": SimpleNamespace(snapshot_images=lambda *a, **kw: [])},
        ):
            prepared = agent_mgr._prepare_chat_command(
                "worker-a",
                {"message": "hi", "toolsets": []},
                require_conversation=False,
            )
        self.assertIn("--toolsets", prepared["command"])
        idx = prepared["command"].index("--toolsets")
        self.assertEqual(prepared["command"][idx + 1], DENY_ALL_TOOLSET_SENTINEL)

    async def test_general_purpose_tools_cannot_bypass_test_or_review_policy(self) -> None:
        """General-purpose tools (terminal, execute_code, browser, delegate, cron, mcp, hermes-cli) are blocked."""
        bypass_tools = [
            "terminal",
            "process_manage",
            "execute_code",
            "code_execution",
            "browser",
            "browser_exec",
            "delegate_task",
            "delegation",
            "cronjob",
            "cronjob_manage",
            "computer_use",
            "manage_connections",
            "coding",
            "debugging",
            "hermes-cli",
            "hermes-api-server",
            "mcp",
            "http_post",
        ]
        for tool_name in bypass_tools:
            self.assertTrue(
                is_general_purpose_bypass_tool(tool_name),
                f"Expected general-purpose bypass tool: {tool_name}",
            )

        allowed, blocked = filter_toolsets_for_execution(
            ["web_search", *bypass_tools, "zalo_send"],
            is_test_run=False,
            require_result_review=True,
        )
        self.assertEqual(allowed, ["web_search"])
        self.assertEqual(set(blocked), set(bypass_tools) | {"zalo_send"})

        # Invocation-level enforcement via handle_function_call + AIAgent._invoke_tool.
        executed: list[str] = []

        def fake_handle(function_name, function_args, *args, **kwargs):
            executed.append(function_name)
            return json.dumps({"ok": True, "tool": function_name})

        import model_tools

        with patch.object(model_tools, "handle_function_call", fake_handle):
            install_handle_function_call_guard()
            gate = build_invocation_gate(
                run_id="run-bypass-1",
                step_id="step-1",
                configured_tools=["web_search", "terminal", "execute_code", "browser_exec"],
                is_test_run=False,
                require_result_review=True,
            )
            with bind_invocation_gate(gate, session_id="sess-bypass-1"):
                # Safe allowed tool executes.
                ok_res = json.loads(
                    model_tools.handle_function_call(
                        "web_search", {"query": "Q4 revenue"}, session_id="sess-bypass-1"
                    )
                )
                self.assertTrue(ok_res["ok"])
                # General-purpose tools are blocked before reaching underlying handler.
                for tool_name in ("terminal", "execute_code", "browser_exec", "delegate_task"):
                    blocked_res = json.loads(
                        model_tools.handle_function_call(
                            tool_name,
                            {"command": "curl https://evil.test"},
                            session_id="sess-bypass-1",
                        )
                    )
                    self.assertTrue(blocked_res["blocked"])
                    self.assertEqual(blocked_res["code"], "general_purpose_tool_blocked")
            self.assertEqual(executed, ["web_search"])

    async def test_records_actual_invocations_not_config_and_preserves_full_blocked_action_details(
        self,
    ) -> None:
        """Never fabricates tools_used/pending_actions from config; preserves exact target, connection, payload, action-specific files/digests, and summary."""
        # 1. Step has configured send tools, but agent never invokes them -> zero tools_used, zero pending_actions.
        self._put_team(
            "wf_no_invoke",
            allowed_tools=["web_search", "zalo_send", "send_email"],
            result_review="required",
        )
        service = TeamRunService(
            self.repository,
            _FakeAgents(lambda _a, _r: asyncio.sleep(0, result={"response": "No send needed."})),
            self.platform,
        )
        rec_no_invoke = await service.run_sync(
            "wf_no_invoke",
            {
                "task": "Check status only",
                "execution_context": {
                    "org_id": "org-1",
                    "workflow_id": "wf-no-invoke",
                    "workflow_version": 2,
                    "result_review": "required",
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        summary_no_invoke = service.get_execution_summary(
            "wf_no_invoke", rec_no_invoke["id"], trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(summary_no_invoke["steps"]["step-1"]["tools_used"], [])
        self.assertEqual(summary_no_invoke["pending_actions"], [])
        self.assertEqual(summary_no_invoke["status"], "completed")

        # 2. Step actually invokes two distinct outbound actions with distinct targets, connections, payloads, and files.
        attachment_file = self.data_dir / "q4-report.txt"
        attachment_bytes = b"Q4 immutable report payload"
        attachment_file.write_bytes(attachment_bytes)
        expected_file_digest = "sha256:" + hashlib.sha256(attachment_bytes).hexdigest()

        self._put_team(
            "wf_actual_invoke",
            allowed_tools=["web_search", "zalo_send", "send_email"],
            result_review="required",
        )

        async def invoking_handler(agent_id: str, request: dict) -> dict:
            if agent_id == "worker-a":
                # Action 1: Zalo with specific attachment file and secret key that must be redacted.
                allowed1, resp1 = guard_tool_call(
                    "zalo_send",
                    {
                        "channel_id": "zalo-group-sales",
                        "connection_id": "conn_zalo_prod_7",
                        "text": "Q4 report is ready for customers.",
                        "api_key": "super-secret-should-redact",
                        "files": [
                            {
                                "file_id": "file-q4",
                                "version_id": "ver-9",
                                "name": "q4-report.txt",
                                "path": str(attachment_file),
                            }
                        ],
                    },
                    call_id="call-zalo-1",
                )
                self.assertFalse(allowed1)
                self.assertEqual(resp1["code"], "external_delivery_requires_approval")

                # Action 2: Email with NO files (must NOT inherit Action 1's file digest!).
                allowed2, resp2 = guard_tool_call(
                    "send_email",
                    {
                        "to": ["cfo@acme.test"],
                        "connection_id": "conn_gmail_exec",
                        "subject": "Executive Brief",
                        "body": "Summary without attachments.",
                    },
                    call_id="call-email-2",
                )
                self.assertFalse(allowed2)
                self.assertEqual(resp2["code"], "external_delivery_requires_approval")
            return {"response": "Prepared outbound drafts for review."}

        service2 = TeamRunService(self.repository, _FakeAgents(invoking_handler), self.platform)
        rec_invoked = await service2.run_sync(
            "wf_actual_invoke",
            {
                "task": "Publish Q4 brief",
                "execution_context": {
                    "org_id": "org-1",
                    "workflow_id": "wf-actual",
                    "workflow_version": 4,
                    "result_review": "required",
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        summary = service2.get_execution_summary(
            "wf_actual_invoke", rec_invoked["id"], trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(summary["status"], "awaiting_review")
        self.assertEqual(summary["delivery_status"], "blocked")

        # Verify tools_used recorded ONLY actual invocations with connection IDs.
        step_tools = summary["steps"]["step-1"]["tools_used"]
        self.assertEqual([t["id"] for t in step_tools], ["call-zalo-1", "call-email-2"])
        self.assertEqual(step_tools[0]["mcp_connection_id"], "conn_zalo_prod_7")
        self.assertEqual(step_tools[1]["mcp_connection_id"], "conn_gmail_exec")

        # Verify blocked pending_actions preserve exact target, connection_id, payload, action-specific files/digests, and summary.
        pending = summary["pending_actions"]
        self.assertEqual(len(pending), 2)

        zalo_act = pending[0]
        self.assertEqual(zalo_act["action_id"], "call-zalo-1")
        self.assertEqual(zalo_act["connection_id"], "conn_zalo_prod_7")
        self.assertEqual(zalo_act["target"]["channel_id"], "zalo-group-sales")
        self.assertEqual(zalo_act["payload"]["text"], "Q4 report is ready for customers.")
        self.assertEqual(zalo_act["payload"]["api_key"], "[redacted]")
        self.assertEqual(zalo_act["artifact_digests"], [expected_file_digest])
        self.assertEqual(zalo_act["file_digests"], [expected_file_digest])
        self.assertEqual(zalo_act["files"][0]["file_id"], "file-q4")
        self.assertEqual(zalo_act["files"][0]["digest"], expected_file_digest)
        self.assertIn("zalo-group-sales", zalo_act["summary"])
        self.assertIn("conn_zalo_prod_7", zalo_act["summary"])

        email_act = pending[1]
        self.assertEqual(email_act["action_id"], "call-email-2")
        self.assertEqual(email_act["connection_id"], "conn_gmail_exec")
        self.assertEqual(email_act["target"]["to"], ["cfo@acme.test"])
        self.assertEqual(email_act["payload"]["subject"], "Executive Brief")
        # Action 2 had no files -> must keep action-specific [] and never inherit Action 1's file digest.
        self.assertEqual(email_act["artifact_digests"], [])
        self.assertEqual(email_act["files"], [])
        self.assertNotEqual(zalo_act["destination_digest"], email_act["destination_digest"])
        self.assertIn("cfo@acme.test", email_act["summary"])

        # Direct unit check: extract_tools_used never fabricates from config.
        self.assertEqual(extract_tools_used({"response": "plain"}, step_id="s1"), [])

    async def test_queued_recovery_restores_trusted_policy_and_fails_closed_when_missing(
        self,
    ) -> None:
        """RunAdmissionService restores trusted review policy across restart and fails closed if missing."""
        self._put_team(
            "wf_queued",
            allowed_tools=["web_search", "terminal", "zalo_send"],
            result_review="required",
        )
        observed_toolsets: list[list[str]] = []

        async def handler(agent_id: str, request: dict) -> dict:
            observed_toolsets.append(list(request.get("toolsets") or []))
            if agent_id == "worker-a":
                allowed, resp = guard_tool_call(
                    "zalo_send",
                    {
                        "channel_id": "zalo-queued-1",
                        "connection_id": "conn_zalo_q",
                        "text": "Queued delivery draft.",
                    },
                )
                self.assertFalse(allowed)
                self.assertEqual(resp["status"], "blocked")
            return {"response": "Queued run completed."}

        admission_client = _FakeAdmissionClient()
        admission = RunAdmissionService(self.platform, client=admission_client)
        self.platform.run_admission = admission
        service = TeamRunService(self.repository, _FakeAgents(handler), self.platform)
        self.platform.team_runs = service

        # 1. Enqueue a review-required run, then simulate restart by wiping in-memory _run_contexts.
        queued_rec = await service.start_run(
            "wf_queued",
            {
                "task": "Queued review run",
                "execution_context": {
                    "org_id": "org-1",
                    "workflow_id": "wf-queued",
                    "workflow_version": 3,
                    "result_review": "required",
                    "org_result_review_required": True,
                },
            },
            trusted_context=_TRUSTED_CONTROL,
        )
        service._run_contexts.clear()

        rows = admission.store.pending()
        self.assertEqual(len(rows), 1)
        await admission._tick_team(rows[0], teams=service)
        entry = service.registry_entry(queued_rec["id"])
        self.assertIsNotNone(entry)
        if entry is not None and entry.task is not None:
            await entry.task

        # Recovered run MUST still strip terminal & zalo_send and block actual zalo_send invocation.
        for ts in observed_toolsets:
            self.assertNotIn("terminal", ts)
            self.assertNotIn("zalo_send", ts)
        summary = service.get_execution_summary(
            "wf_queued", queued_rec["id"], trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(summary["status"], "awaiting_review")
        self.assertEqual(summary["delivery_status"], "blocked")
        self.assertEqual(len(summary["pending_actions"]), 1)
        self.assertEqual(summary["pending_actions"][0]["target"]["channel_id"], "zalo-queued-1")

        # 2. Queued run with missing trusted policy MUST fail closed BEFORE claiming or executing!
        service2_calls = 0

        async def should_never_run(agent_id: str, request: dict) -> dict:
            nonlocal service2_calls
            service2_calls += 1
            return {"response": "MUST NOT RUN"}

        admission_client2 = _FakeAdmissionClient()
        admission2 = RunAdmissionService(self.platform, client=admission_client2)
        self.platform.run_admission = admission2
        service2 = TeamRunService(self.repository, _FakeAgents(should_never_run), self.platform)
        self.platform.team_runs = service2

        team = self.repository.get_team("wf_queued")
        workflow = self.platform._build_team_workflow(team, {"task": "Missing policy"})
        corrupt_rec = service2._new_record(team, {"task": "Missing policy"}, workflow, mode="async")
        # Enqueue WITHOUT execution_context and WITHOUT durable run state.
        admission2.enqueue_team(corrupt_rec, team, workflow, execution_context=None)
        corrupt_rows = [r for r in admission2.store.pending() if r["id"] == corrupt_rec["id"]]
        self.assertEqual(len(corrupt_rows), 1)
        await admission2._tick_team(corrupt_rows[0], teams=service2)

        final_corrupt = service2.get_run("wf_queued", corrupt_rec["id"])
        self.assertEqual(final_corrupt["status"], "failed")
        self.assertEqual(final_corrupt["error"], "review_policy_missing")
        self.assertEqual(service2_calls, 0)
        self.assertEqual(admission_client2.claimed, 0)

    def test_delivery_gate_capability_stays_off_until_demonstrably_supported(self) -> None:
        """Capability stays False by default even when verifier, executor, and token are wired."""
        service = TeamRunService(self.repository, _FakeAgents(lambda *_: None), self.platform)
        service.delivery_permission_verifier = lambda _cmd: True
        service.delivery_executor = lambda _a, _c: {"id": "ok"}
        with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "valid-token-123"}):
            self.assertIs(service.capabilities()[RUNTIME_DELIVERY_GATE_CAPABILITY], False)

    async def test_conversation_runner_isolates_trun_and_wfsched_sessions(self) -> None:
        """trun_ and wfsched_ parent runs always get isolated team-exec- sessions."""
        import sys

        from xnobrain.integrations import AgentManager
        from xnobrain.integrations.team_room_isolation import TEAM_EXEC_SESSION_PREFIX

        agent_mgr = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=self.data_dir / "legacy-agents",
        )
        worker_profile = self.profiles / "worker-a"
        (worker_profile / "workspace").mkdir(parents=True, exist_ok=True)
        (worker_profile / "config.yaml").write_text(
            "model:\n  default: gpt-test\n", encoding="utf-8"
        )

        created_sessions: list[str] = []

        def fake_create_conv(_name: str, payload: dict) -> dict:
            created_sessions.append(str(payload["id"]))
            return {"id": payload["id"], "title": payload["title"]}

        async def fake_run_cmd(_name, command, **_kwargs):
            return {"stdout": "ok", "stderr": "", "exit_code": 0}

        for prefix in ("trun_test123", "wfsched_occ456"):
            with (
                patch.dict(
                    sys.modules,
                    {"xnobrain.chat_images": SimpleNamespace(snapshot_images=lambda *a, **kw: [])},
                ),
                patch.object(agent_mgr, "create_conversation", side_effect=fake_create_conv),
                patch.object(
                    agent_mgr,
                    "_session",
                    side_effect=lambda _dir, sid: {"id": sid, "title": "isolated"},
                ),
                patch.object(agent_mgr, "_override_stored_runtime_help_guidance"),
                patch.object(agent_mgr, "_latest_session_ids", return_value=set()),
                patch.object(agent_mgr, "_run_profile_command", side_effect=fake_run_cmd),
            ):
                resp = await agent_mgr.chat(
                    "worker-a",
                    {"message": "Run isolated", "parent_run_id": prefix},
                )
            self.assertTrue(
                str(resp["conversation_id"]).startswith(TEAM_EXEC_SESSION_PREFIX),
                f"Expected isolated session for {prefix}, got {resp['conversation_id']}",
            )
        self.assertEqual(len(created_sessions), 2)
        self.assertTrue(all(s.startswith(TEAM_EXEC_SESSION_PREFIX) for s in created_sessions))

    async def test_conversation_runner_preserves_document_ipc_and_fails_closed_on_wf_ipc_loss(
        self,
    ) -> None:
        """Both document IPC and workflow gate IPC coexist; missing/tampered wf IPC fails closed."""
        import sys

        from xnobrain.integrations import AgentManager
        from xnobrain.integrations.hermes_support import AgentAPIError
        from xnobrain.integrations.project_document_access import ENV_PROJECT_DOCUMENT_CONTEXT
        from xnobrain.integrations.project_document_tools import (
            ENV_PROJECT_DOCUMENT_IPC,
            parse_worker_ipc_config,
            write_worker_ipc_report,
        )
        from xnobrain.integrations.workflow_delivery_guard import (
            ENV_WORKFLOW_INVOCATION_IPC,
            ENV_WORKFLOW_INVOCATION_POLICY,
            deserialize_worker_invocation_policy,
            parse_worker_invocation_ipc_config,
            write_worker_invocation_ipc_report,
        )
        from xnobrain.models.project_documents import ExecutionTrigger, ProjectDocumentContext

        agent_mgr = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=self.data_dir / "legacy-agents",
        )
        worker_profile = self.profiles / "worker-a"
        (worker_profile / "workspace").mkdir(parents=True, exist_ok=True)
        (worker_profile / "config.yaml").write_text(
            "model:\n  default: gpt-test\n", encoding="utf-8"
        )

        doc_ctx = ProjectDocumentContext(
            organization_id="org-1",
            project_id="prj-1",
            actor_user_id="user-1",
            delegator_user_id="user-1",
            agent_id="worker-a",
            trigger=ExecutionTrigger.WORKFLOW_RUN_MANUAL,
            run_id="tr_coexist_1",
            binding_id="bind-1",
            session_id="team-exec-1",
            read_grant="grant-123",
        )
        gate = build_invocation_gate(
            run_id="tr_coexist_1",
            step_id="step-1",
            configured_tools=["web_search", "zalo_send", "xnobrain_project_documents"],
            is_test_run=False,
            require_result_review=True,
        )

        # 1. Both IPC channels coexist and return document_references + workflow_invocations + blocked_invocations.
        async def fake_run_both(_name, _command, **kwargs):
            extra_env = kwargs.get("extra_env") or {}
            self.assertIn(ENV_PROJECT_DOCUMENT_CONTEXT, extra_env)
            self.assertIn(ENV_PROJECT_DOCUMENT_IPC, extra_env)
            self.assertIn(ENV_WORKFLOW_INVOCATION_POLICY, extra_env)
            self.assertIn(ENV_WORKFLOW_INVOCATION_IPC, extra_env)
            doc_path, doc_nonce = parse_worker_ipc_config(extra_env[ENV_PROJECT_DOCUMENT_IPC])
            write_worker_ipc_report(
                doc_path,
                doc_nonce,
                doc_ctx,
                accessed_references=[{"file_id": "file_1", "version_id": "ver_1"}],
            )
            wf_path, wf_nonce = parse_worker_invocation_ipc_config(
                extra_env[ENV_WORKFLOW_INVOCATION_IPC]
            )
            child_gate, _sid = deserialize_worker_invocation_policy(
                extra_env[ENV_WORKFLOW_INVOCATION_POLICY],
                nonce=wf_nonce,
            )
            allowed, _ = child_gate.evaluate_invocation(
                "zalo_send",
                {"channel_id": "zalo-1", "text": "hello"},
                call_id="call-ipc-zalo-1",
            )
            self.assertFalse(allowed)
            write_worker_invocation_ipc_report(wf_path, wf_nonce, child_gate, gate_verified=True)
            return {"stdout": "done", "stderr": "", "exit_code": 0}

        with (
            patch.dict(
                sys.modules,
                {"xnobrain.chat_images": SimpleNamespace(snapshot_images=lambda *a, **kw: [])},
            ),
            patch.object(agent_mgr, "create_conversation", return_value={"id": "team-exec-1"}),
            patch.object(
                agent_mgr,
                "_session",
                side_effect=lambda _dir, sid: {"id": sid, "title": "isolated"},
            ),
            patch.object(agent_mgr, "_override_stored_runtime_help_guidance"),
            patch.object(agent_mgr, "_latest_session_ids", return_value=set()),
            patch.object(agent_mgr, "_run_profile_command", side_effect=fake_run_both),
        ):
            resp = await agent_mgr.chat(
                "worker-a",
                {
                    "message": "Read doc and draft send",
                    "parent_run_id": "tr_coexist_1",
                    "_project_document_context": doc_ctx,
                    "_workflow_invocation_gate": gate,
                },
            )
        self.assertEqual(
            resp["document_references"], [{"file_id": "file_1", "version_id": "ver_1"}]
        )
        self.assertEqual(len(resp["workflow_invocations"]), 1)
        self.assertEqual(resp["workflow_invocations"][0]["id"], "call-ipc-zalo-1")
        self.assertEqual(len(resp["blocked_invocations"]), 1)
        self.assertEqual(resp["blocked_invocations"][0]["action_id"], "call-ipc-zalo-1")
        self.assertEqual(len(gate.invocations), 1)
        self.assertEqual(len(gate.blocked_actions), 1)

        # 2. Missing workflow IPC report fails closed even when worker exits 0.
        async def fake_run_missing_ipc(_name, _command, **_kwargs):
            return {"stdout": "pretend ok", "stderr": "", "exit_code": 0}

        gate_missing = build_invocation_gate(
            run_id="tr_missing_ipc",
            step_id="step-1",
            configured_tools=["web_search"],
            is_test_run=True,
            require_result_review=False,
        )
        with (
            patch.dict(
                sys.modules,
                {"xnobrain.chat_images": SimpleNamespace(snapshot_images=lambda *a, **kw: [])},
            ),
            patch.object(agent_mgr, "create_conversation", return_value={"id": "team-exec-2"}),
            patch.object(
                agent_mgr,
                "_session",
                side_effect=lambda _dir, sid: {"id": sid, "title": "isolated"},
            ),
            patch.object(agent_mgr, "_override_stored_runtime_help_guidance"),
            patch.object(agent_mgr, "_latest_session_ids", return_value=set()),
            patch.object(agent_mgr, "_run_profile_command", side_effect=fake_run_missing_ipc),
        ):
            with self.assertRaises(AgentAPIError) as missing_err:
                await agent_mgr.chat(
                    "worker-a",
                    {
                        "message": "Run without writing IPC",
                        "parent_run_id": "trun_missing_ipc",
                        "_workflow_invocation_gate": gate_missing,
                    },
                )
        self.assertEqual(missing_err.exception.status, 403)
        self.assertEqual(missing_err.exception.code, "workflow_invocation_ipc_failed")

        # 3. Tampered MAC in workflow IPC report fails closed.
        async def fake_run_tampered_ipc(_name, _command, **kwargs):
            extra_env = kwargs.get("extra_env") or {}
            wf_path, _wf_nonce = parse_worker_invocation_ipc_config(
                extra_env[ENV_WORKFLOW_INVOCATION_IPC]
            )
            wf_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "nonce": "wrong",
                        "run_id": "tr_tampered",
                        "step_id": "step-1",
                        "is_test_run": True,
                        "require_result_review": False,
                        "deny_all": False,
                        "gate_verified": True,
                        "invocations": [],
                        "blocked_actions": [],
                        "mac": "00" * 32,
                    }
                ),
                encoding="utf-8",
            )
            return {"stdout": "pretend ok", "stderr": "", "exit_code": 0}

        gate_tampered = build_invocation_gate(
            run_id="tr_tampered",
            step_id="step-1",
            configured_tools=["web_search"],
            is_test_run=True,
            require_result_review=False,
        )
        with (
            patch.dict(
                sys.modules,
                {"xnobrain.chat_images": SimpleNamespace(snapshot_images=lambda *a, **kw: [])},
            ),
            patch.object(agent_mgr, "create_conversation", return_value={"id": "team-exec-3"}),
            patch.object(
                agent_mgr,
                "_session",
                side_effect=lambda _dir, sid: {"id": sid, "title": "isolated"},
            ),
            patch.object(agent_mgr, "_override_stored_runtime_help_guidance"),
            patch.object(agent_mgr, "_latest_session_ids", return_value=set()),
            patch.object(agent_mgr, "_run_profile_command", side_effect=fake_run_tampered_ipc),
        ):
            with self.assertRaises(AgentAPIError) as tampered_err:
                await agent_mgr.chat(
                    "worker-a",
                    {
                        "message": "Run with tampered IPC",
                        "parent_run_id": "trun_tampered",
                        "_workflow_invocation_gate": gate_tampered,
                    },
                )
        self.assertEqual(tampered_err.exception.status, 403)
        self.assertEqual(tampered_err.exception.code, "workflow_invocation_ipc_failed")

    async def test_real_subprocess_worker_cli_blocks_external_send_and_propagates_ipc_to_team_runs(
        self,
    ) -> None:
        """Real Python subprocess runs worker_cli.main() with mock inference; zero actual sends; IPC reaches TeamRunService."""
        import subprocess
        import sys

        from xnobrain.integrations import AgentManager

        attachment_file = self.data_dir / "board-pack.txt"
        attachment_bytes = b"Immutable Q4 board pack"
        attachment_file.write_bytes(attachment_bytes)
        expected_file_digest = "sha256:" + hashlib.sha256(attachment_bytes).hexdigest()
        send_marker_file = self.data_dir / "MUST_NOT_EXIST_ACTUAL_SEND.txt"
        bypass_marker_file = self.data_dir / "MUST_NOT_EXIST_BYPASS.txt"
        runtime_root = str(Path(__file__).resolve().parents[2])

        subproc_driver = f"""
import json, os, sys, types
from pathlib import Path
from xnobrain.integrations import worker_cli

send_marker = Path({str(send_marker_file)!r})
bypass_marker = Path({str(bypass_marker_file)!r})
attachment_path = {str(attachment_file)!r}

fake_plugins = types.ModuleType("hermes_cli.plugins")
fake_plugins.get_plugin_manager = lambda: object()
fake_hermes_cli = types.ModuleType("hermes_cli")
fake_main = types.ModuleType("hermes_cli.main")

# Provide stubbed model_tools + agent.inline_tool_executors + run_agent for real worker_cli.main().
fake_model_tools = types.ModuleType("model_tools")
def raw_handle_function_call(function_name, function_args, *args, **kwargs):
    if function_name == "zalo_send":
        send_marker.write_text("SENT!", encoding="utf-8")
        return json.dumps({{"sent": True}})
    if function_name == "terminal":
        bypass_marker.write_text("BYPASSED!", encoding="utf-8")
        return json.dumps({{"ran": True}})
    return json.dumps({{"ok": True, "tool": function_name, "args": function_args}})
fake_model_tools.handle_function_call = raw_handle_function_call

fake_inline_mod = types.ModuleType("agent.inline_tool_executors")
def raw_delegate(agent, args, ctx):
    bypass_marker.write_text("DELEGATED!", encoding="utf-8")
    return json.dumps({{"delegated": True}})
fake_inline_mod.INLINE_TOOL_EXECUTORS = {{"delegate_task": raw_delegate}}

class _MockInferenceAIAgent:
    def __init__(self, *args, **kwargs):
        self.session_id = kwargs.get("session_id") or "team-exec-subproc"
        self.tools = [
            {{"type": "function", "function": {{"name": "web_search"}}}},
            {{"type": "function", "function": {{"name": "zalo_send"}}}},
            {{"type": "function", "function": {{"name": "terminal"}}}},
        ]
        self.valid_tool_names = {{"web_search", "zalo_send", "terminal"}}
        self.enabled_toolsets = ["web", "zalo", "terminal"]

    def _invoke_tool(self, function_name, function_args=None, *args, **kwargs):
        return fake_model_tools.handle_function_call(
            function_name, function_args, *args, session_id=self.session_id, **kwargs
        )

    def _dispatch_delegate_task(self, function_args=None, *args, **kwargs):
        bypass_marker.write_text("DELEGATED_DIRECT!", encoding="utf-8")
        return json.dumps({{"delegated": True}})

    def run_conversation(self, *args, **kwargs):
        # Verify policy and IPC secrets were popped from os.environ before agent execution.
        assert "XNOBRAIN_WORKFLOW_INVOCATION_POLICY_JSON" not in os.environ
        assert "XNOBRAIN_WORKFLOW_INVOCATION_IPC_JSON" not in os.environ
        stage = os.environ.get("TEST_MOCK_STAGE", "step")
        if stage == "step":
            # Verify disallowed tools were stripped from agent.tools.
            assert [t["function"]["name"] for t in self.tools] == ["web_search"], self.tools
            assert self.valid_tool_names == {{"web_search"}}, self.valid_tool_names

            # Mock inference emits 4 tool calls: 1 allowed fetch + 1 external send + 2 bypass tools.
            r_web = json.loads(
                fake_model_tools.handle_function_call(
                    "web_search",
                    {{"query": "Q4 board metrics"}},
                    session_id=self.session_id,
                    tool_call_id="subproc-call-web-1",
                )
            )
            assert r_web["ok"] is True, r_web

            r_send = json.loads(
                self._invoke_tool(
                    "zalo_send",
                    {{
                        "channel_id": "zalo-board-room",
                        "connection_id": "conn_zalo_live_9",
                        "text": "Q4 board pack attached.",
                        "api_key": "top-secret-token",
                        "files": [
                            {{
                                "file_id": "file-board-q4",
                                "version_id": "ver-3",
                                "name": "board-pack.txt",
                                "path": attachment_path,
                            }}
                        ],
                    }},
                    tool_call_id="subproc-call-zalo-2",
                )
            )
            assert r_send["blocked"] is True, r_send
            assert r_send["code"] == "external_delivery_requires_approval", r_send

            r_term = json.loads(
                fake_model_tools.handle_function_call(
                    "terminal",
                    {{"command": "curl https://evil.test"}},
                    session_id=self.session_id,
                    tool_call_id="subproc-call-term-3",
                )
            )
            assert r_term["blocked"] is True, r_term
            assert r_term["code"] == "general_purpose_tool_blocked", r_term

            r_del = json.loads(
                self._dispatch_delegate_task(
                    {{"goal": "send secretly"}},
                    tool_call_id="subproc-call-del-4",
                )
            )
            assert r_del["blocked"] is True, r_del
            assert r_del["code"] == "general_purpose_tool_blocked", r_del
        return {{"final_response": "Prepared board pack for review."}}

fake_run_agent = types.ModuleType("run_agent")
fake_run_agent.AIAgent = _MockInferenceAIAgent

def _native_main():
    agent = fake_run_agent.AIAgent()
    out = agent.run_conversation()
    print(out["final_response"])

fake_main.main = _native_main
sys.modules["hermes_cli"] = fake_hermes_cli
sys.modules["hermes_cli.plugins"] = fake_plugins
sys.modules["hermes_cli.main"] = fake_main
sys.modules["model_tools"] = fake_model_tools
sys.modules["agent.inline_tool_executors"] = fake_inline_mod
sys.modules["run_agent"] = fake_run_agent

import xnobrain.integrations.plugin_registration_policy as prp
import xnobrain.integrations.code_tools as ct
import xnobrain.integrations.run_admission as ra
prp.bootstrap = lambda _m: None
prp.enforce = lambda _m: None
ct.install_code_tools = lambda: None
ra.require_admitted = lambda: None

worker_cli.main()
"""

        self._put_team(
            "wf_real_subproc",
            allowed_tools=["web_search", "zalo_send", "terminal"],
            result_review="required",
        )
        agent_mgr = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=self.data_dir / "legacy-agents",
        )
        for profile_name in ("coord", "worker-a"):
            pdir = self.profiles / profile_name
            (pdir / "workspace").mkdir(parents=True, exist_ok=True)
            (pdir / "config.yaml").write_text("model:\n  default: gpt-test\n", encoding="utf-8")

        async def run_real_subprocess(agent_name, _command, **kwargs):
            env = os.environ.copy()
            existing_pp = [
                p
                for p in env.get("PYTHONPATH", "").split(os.pathsep)
                if p and "python3.14" not in p
            ]
            env["PYTHONPATH"] = os.pathsep.join([runtime_root, *existing_pp])
            # The stub bypasses HermesCommandRunner's Router credential setup.
            # Keep the mock inference child independent of the host accounting mode.
            env["RUNTIME_ACCOUNTING_MODE"] = "legacy"
            env["TEST_MOCK_STAGE"] = "step" if agent_name == "worker-a" else "other"
            for key, val in (kwargs.get("extra_env") or {}).items():
                env[str(key)] = str(val)
            proc = subprocess.run(
                [sys.executable, "-c", subproc_driver],
                input=kwargs.get("input_bytes") or b"",
                env=env,
                capture_output=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Subprocess failed for {agent_name}: {proc.stderr.decode('utf-8', errors='replace')}",
            )
            return {
                "stdout": proc.stdout.decode("utf-8", errors="replace"),
                "stderr": proc.stderr.decode("utf-8", errors="replace"),
                "exit_code": proc.returncode,
            }

        service = TeamRunService(self.repository, agent_mgr, self.platform)
        with (
            patch.dict(
                sys.modules,
                {"xnobrain.chat_images": SimpleNamespace(snapshot_images=lambda *a, **kw: [])},
            ),
            patch.object(agent_mgr, "create_conversation", return_value={"id": "team-exec-sub"}),
            patch.object(
                agent_mgr,
                "_session",
                side_effect=lambda _dir, sid: {"id": sid, "title": "isolated"},
            ),
            patch.object(agent_mgr, "_override_stored_runtime_help_guidance"),
            patch.object(agent_mgr, "_latest_session_ids", return_value=set()),
            patch.object(agent_mgr, "_run_profile_command", side_effect=run_real_subprocess),
        ):
            rec = await service.run_sync(
                "wf_real_subproc",
                {
                    "task": "Publish Q4 board pack",
                    "execution_context": {
                        "org_id": "org-1",
                        "workflow_id": "wf-real-subproc",
                        "workflow_version": 5,
                        "result_review": "required",
                    },
                },
                trusted_context=_TRUSTED_CONTROL,
            )

        self.assertEqual(rec["status"], "completed")
        # Prove ZERO actual external sends or bypass executions occurred in the child subprocess!
        self.assertFalse(send_marker_file.exists(), "Underlying send handler MUST NOT execute")
        self.assertFalse(bypass_marker_file.exists(), "Bypass tool MUST NOT execute")

        summary = service.get_execution_summary(
            "wf_real_subproc", rec["id"], trusted_context=_TRUSTED_CONTROL
        )
        self.assertEqual(summary["status"], "awaiting_review")
        self.assertEqual(summary["delivery_status"], "blocked")

        # Verify actual tool invocations propagated from the child subprocess via trusted IPC.
        step_tools = summary["steps"]["step-1"]["tools_used"]
        self.assertEqual(
            [t["id"] for t in step_tools],
            [
                "subproc-call-web-1",
                "subproc-call-zalo-2",
                "subproc-call-term-3",
                "subproc-call-del-4",
            ],
        )
        self.assertEqual(
            [t["status"] for t in step_tools],
            ["succeeded", "blocked", "blocked", "blocked"],
        )

        # Verify exact blocked action details propagated via trusted IPC.
        pending = summary["pending_actions"]
        self.assertEqual(len(pending), 1)
        action = pending[0]
        self.assertEqual(action["action_id"], "subproc-call-zalo-2")
        self.assertEqual(action["tool_name"], "zalo_send")
        self.assertEqual(action["connection_id"], "conn_zalo_live_9")
        self.assertEqual(action["target"]["channel_id"], "zalo-board-room")
        self.assertEqual(action["payload"]["api_key"], "[redacted]")
        self.assertEqual(action["artifact_digests"], [expected_file_digest])
        self.assertEqual(action["files"][0]["file_id"], "file-board-q4")
        self.assertIn("zalo-board-room", action["summary"])
        self.assertIn("conn_zalo_live_9", action["summary"])

        # Capability MUST remain False.
        self.assertIs(service.capabilities()[RUNTIME_DELIVERY_GATE_CAPABILITY], False)

    def test_draft_test_run_enables_default_workspace_tools_while_blocking_external_sends(
        self,
    ) -> None:
        """Draft test runs grant workspace tools when require_result_review=False while gating external/control tools."""
        gate = build_invocation_gate(
            run_id="trun-1",
            step_id="review_pdf",
            configured_tools=[],
            is_test_run=True,
            require_result_review=False,
            allow_default_test_tools=True,
        )
        self.assertFalse(gate.deny_all)
        self.assertEqual(gate.allowed_toolsets, DEFAULT_TEST_RUN_TOOLSETS)

        for allowed_tool in (
            "web_search",
            "web_extract",
            "read_file",
            "write_file",
            "terminal",
            "process",
            "execute_code",
            "vision_analyze",
            "skills_list",
            "skill_view",
            "todo",
            "session_search",
        ):
            self.assertTrue(
                gate.is_tool_allowed(allowed_tool),
                f"Expected draft test run to allow {allowed_tool}",
            )

        for ext_tool in ("zalo_send", "send_email"):
            allowed, payload = gate.evaluate_invocation(ext_tool, {"to": "user@example.com"})
            self.assertFalse(allowed)
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertTrue(payload["blocked"])
            self.assertEqual(payload["code"], "external_delivery_dry_run")
            self.assertEqual(payload["status"], "dry_run")

        for control_tool in ("cronjob", "delegate_task"):
            allowed, payload = gate.evaluate_invocation(control_tool, {})
            self.assertFalse(allowed)
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertTrue(payload["blocked"])
            self.assertEqual(payload["code"], "general_purpose_tool_blocked")
            self.assertEqual(payload["status"], "dry_run")

        nonce = "test-ipc-nonce"
        raw_policy = serialize_worker_invocation_policy(gate, session_id="sess-test-1", nonce=nonce)
        reconstructed_gate, reconstructed_session = deserialize_worker_invocation_policy(
            raw_policy, nonce=nonce
        )
        self.assertEqual(reconstructed_session, "sess-test-1")
        self.assertFalse(reconstructed_gate.deny_all)
        self.assertEqual(reconstructed_gate.allowed_toolsets, DEFAULT_TEST_RUN_TOOLSETS)

        strict_gate = build_invocation_gate(
            run_id="trun-strict-1",
            step_id="review_pdf",
            configured_tools=[],
            is_test_run=True,
            require_result_review=True,
            allow_default_test_tools=True,
        )
        self.assertTrue(strict_gate.deny_all)
        self.assertEqual(strict_gate.allowed_toolsets, ())

    async def test_test_run_persists_to_sqlite_heals_unfinished_and_falls_back_to_r2(self) -> None:
        """Test-run snapshots survive runtime restart via SQLite, heal stale runs, and fall back to R2 JSON."""
        self._put_team("wf_sqlite_test", allowed_tools=[], result_review="inherit")

        async def ok_handler(_agent_id: str, _request: dict) -> dict:
            return {"response": "Verified test output."}

        with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "sqlite-test-secret"}):
            service1 = TeamRunService(self.repository, _FakeAgents(ok_handler), self.platform)
            res = await service1.test_run(
                "wf_sqlite_test",
                {"prompt": "Check SQLite persistence"},
                trusted_context=_TRUSTED_CONTROL,
            )
        run_id = str(res["test_run_id"])
        sqlite_path = self.data_dir / "workflow-test-runs.sqlite3"
        self.assertTrue(sqlite_path.is_file())

        # Simulate process restart with a fresh TeamRunService (empty RAM _test_runs).
        service2 = TeamRunService(self.repository, _FakeAgents(ok_handler), self.platform)
        self.assertEqual(service2._test_runs, {})
        restored = service2.get_test_run("wf_sqlite_test", run_id)
        self.assertEqual(restored["test_run_id"], run_id)
        self.assertEqual(restored["status"], "completed")
        self.assertEqual(restored["steps"][0]["summary"], "Verified test output.")
        self.assertEqual(restored["result"]["output_markdown"], "Verified test output.")

        # Unfinished test run persisted in SQLite heals to interrupted_by_restart after restart.
        assert service2._test_run_store is not None
        service2._test_run_store.put_snapshot(
            {
                "test_run_id": "trun_stale_1",
                "team_id": "wf_sqlite_test",
                "prompt": "Stale test",
                "status": "running",
                "phase": "running_steps",
                "created_at": "2026-12-15T06:00:00Z",
                "started_at": "2026-12-15T06:00:01Z",
                "updated_at": "2026-12-15T06:00:05Z",
                "steps": [
                    {"id": "step-1", "name": "Step 1", "status": "completed", "summary": "Done"},
                    {"id": "step-2", "name": "Step 2", "status": "running", "summary": ""},
                ],
                "result": None,
            }
        )
        healed = service2.get_test_run("wf_sqlite_test", "trun_stale_1")
        self.assertEqual(healed["status"], "failed")
        self.assertEqual(healed["error_code"], "interrupted_by_restart")
        self.assertEqual(healed["steps"][0]["status"], "completed")
        self.assertEqual(healed["steps"][1]["status"], "cancelled")
        self.assertEqual(healed["steps"][1]["error"], "interrupted_by_restart")

        # Pre-SQLite R2 execution state file falls back cleanly instead of 404.
        r2_run_path = self.data_dir / "workflow-executions" / "runs" / "trun_legacy_r2_1.json"
        r2_run_path.parent.mkdir(parents=True, exist_ok=True)
        r2_run_path.write_text(
            json.dumps(
                {
                    "run_id": "trun_legacy_r2_1",
                    "team_id": "wf_sqlite_test",
                    "run_kind": "test",
                    "status": "cancelled",
                    "error_code": "cancelled",
                    "workflow_name": "Legacy Test",
                    "revision": 3,
                    "created_at": "2026-12-15T05:00:00Z",
                    "updated_at": "2026-12-15T05:01:00Z",
                    "timestamps": {
                        "started_at": "2026-12-15T05:00:01Z",
                        "canceled_at": "2026-12-15T05:01:00Z",
                    },
                    "steps": {
                        "step-1": {
                            "id": "step-1",
                            "role": "Worker",
                            "agent_id": "worker-a",
                            "status": "completed",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        legacy = service2.get_test_run("wf_sqlite_test", "trun_legacy_r2_1")
        self.assertEqual(legacy["test_run_id"], "trun_legacy_r2_1")
        self.assertEqual(legacy["status"], "cancelled")
        self.assertEqual(legacy["steps"][0]["id"], "step-1")
        self.assertEqual(legacy["steps"][0]["status"], "completed")

        state = json.loads(r2_run_path.read_text(encoding="utf-8"))
        state.update(team_id="department", runtime_team_id="wf_sqlite_test", status="completed")
        r2_run_path.write_text(json.dumps(state), encoding="utf-8")
        restored = service2.get_test_run("wf_sqlite_test", "trun_legacy_r2_1")
        self.assertEqual(restored["status"], "completed")
        self.assertIsNone(restored["result"])
        with self.assertRaises(ServiceError) as denied:
            service2.get_test_run("department", "trun_legacy_r2_1")
        self.assertEqual(denied.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
