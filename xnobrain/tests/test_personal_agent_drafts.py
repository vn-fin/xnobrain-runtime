"""Production-path R1 tests for personal Agent Maker drafts, safe testing, and K1 compatibility.

All tests exercise the real service-level composition without injecting a fake
``agent_test_executor`` or ``agent_maker_generator``; only the LLM router HTTP
transport (``router._request``) is mocked so no paid calls or network I/O occur.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
import zipfile
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

import yaml

from xnobrain.integrations.llm_router_support import LLMRouterAPIError
from xnobrain.tests import test_agent_blueprints as fixtures
from xnobrain.trusted_context import (
    TRUSTED_CONVERSATION_CONTEXT_HEADER,
    TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER,
    conversation_context_signature,
    encode_conversation_context,
)

BASE = "/xnobrain/api/runtime/v1"


class MockModelTransport:
    """Mock only ``LLMRouterClient._request`` for deterministic offline tests."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.next_error: Exception | None = None
        self.next_raw_response: dict[str, Any] | None = None
        self.test_response_text: str = "Model-backed read-only analysis complete."
        self.test_tool_calls: list[dict[str, Any]] = []
        self.gate_started: asyncio.Event | None = None
        self.gate_release: asyncio.Event | None = None

    async def request(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(body or {})
        self.requests.append((method, path, payload))
        if self.gate_started is not None:
            self.gate_started.set()
        if self.gate_release is not None:
            await self.gate_release.wait()
        if self.next_error is not None:
            err = self.next_error
            self.next_error = None
            raise err
        if self.next_raw_response is not None:
            resp = self.next_raw_response
            self.next_raw_response = None
            return resp

        messages = payload.get("messages") or []
        user_content = str(messages[-1].get("content") or "") if messages else ""
        try:
            parsed_user = json.loads(user_content)
        except json.JSONDecodeError:
            parsed_user = None

        if (
            isinstance(parsed_user, dict)
            and parsed_user.get("task") == "design_personal_agent_draft"
        ):
            name = str(parsed_user.get("name") or "Specialist")
            desc = str(parsed_user.get("description") or "")
            tools = list(parsed_user.get("requested_tools") or [])
            template = parsed_user.get("template") or {}
            template_instr = str(template.get("instructions") or "").strip()
            steps = [
                {
                    "id": "maker-analyze",
                    "title": f"Inspect inputs for {name}",
                    "description": f"Analyze incoming request for {name}: {desc}",
                    "tool": tools[0] if tools else None,
                    "kind": "read" if tools else "analyze",
                },
                {
                    "id": "maker-synthesize",
                    "title": f"Synthesize {name} brief",
                    "description": f"Produce structured findings aligned with {name}.",
                    "tool": None,
                    "kind": "format",
                },
            ]
            draft_json = {
                "soul": f"Specialist persona for {name}.",
                "instructions": template_instr or f"Generated Agent Maker instructions for {name}.",
                "steps": steps,
            }
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(draft_json, ensure_ascii=False),
                        }
                    }
                ]
            }

        if (
            isinstance(parsed_user, dict)
            and parsed_user.get("task") == "rebuild_personal_agent_steps"
        ):
            name = str(parsed_user.get("name") or "Specialist")
            desc = str(parsed_user.get("description") or "")
            rebuilt = {
                "steps": [
                    {
                        "id": "rebuilt-audit-1",
                        "title": f"Rebuilt check for {name}",
                        "description": f"Model-rebuilt workflow for: {desc}",
                        "tool": None,
                        "kind": "reason",
                    },
                    {
                        "id": "rebuilt-audit-2",
                        "title": "Summarize rebuilt findings",
                        "description": f"Return verified report for {name}.",
                        "tool": None,
                        "kind": "format",
                    },
                ]
            }
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(rebuilt, ensure_ascii=False),
                        }
                    }
                ]
            }

        message: dict[str, Any] = {
            "role": "assistant",
            "content": self.test_response_text,
        }
        if self.test_tool_calls:
            message["tool_calls"] = list(self.test_tool_calls)
        return {"choices": [{"message": message}]}


class PersonalAgentDraftsLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixtures.AgentBlueprintTests.setUp(self)
        self.model_transport = MockModelTransport()
        self.service.router._request = self.model_transport.request
        self.service.kanban.delete_assignee_tasks = lambda _agent_id: 0
        self.assertIsNone(getattr(self.service, "agent_test_executor", None))
        self.assertIsNone(getattr(self.service, "agent_maker_generator", None))

    tearDown = fixtures.AgentBlueprintTests.tearDown
    client = fixtures.AgentBlueprintTests.client
    trusted_headers = fixtures.AgentBlueprintTests.trusted_headers

    def trusted_headers_with_permissions(
        self, subject: str, *, allowed_tools: list[str]
    ) -> dict[str, str]:
        headers = self.trusted_headers(subject)
        token = os.environ["RUNTIME_INTERNAL_SERVICE_TOKEN"]
        encoded = encode_conversation_context({"allowed_tools": list(allowed_tools)})
        sig = conversation_context_signature(token, subject, "", "", encoded)
        return {
            **headers,
            TRUSTED_CONVERSATION_CONTEXT_HEADER: encoded,
            TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER: sig,
        }

    async def test_a21_draft_from_template_uses_agent_maker_and_does_not_activate(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created_template = await client.post(
                f"{BASE}/agents",
                json={"display_name": "Template Analyst", "description": "Original template"},
                headers=headers,
            )
            self.assertEqual(created_template.status_code, 201, created_template.text)
            template_id = created_template.json()["data"]["id"]
            template_profile = self.profiles / template_id
            (template_profile / "SOUL.md").write_text("Original template soul", encoding="utf-8")
            (template_profile / "workspace" / "AGENTS.md").write_text(
                "Original template instructions", encoding="utf-8"
            )
            before_soul = (template_profile / "SOUL.md").read_text(encoding="utf-8")
            before_meta = (template_profile / "agent.json").read_text(encoding="utf-8")

            draft_resp = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Quarterly Reviewer",
                    "description": "Summarize revenue trends; flag anomalies",
                    "from_agent_id": template_id,
                    "requested_tools": ["workspace_read"],
                    "idempotency_key": "draft-key-1",
                },
                headers=headers,
            )
            self.assertEqual(draft_resp.status_code, 201, draft_resp.text)
            draft = draft_resp.json()["data"]
            self.assertEqual(draft["revision"], 1)
            self.assertEqual(draft["status"], "draft")
            self.assertIsNone(draft["agent_id"])
            self.assertEqual(draft["source_agent_id"], template_id)
            self.assertEqual(draft["instructions"], "Original template instructions")
            self.assertEqual(
                [s["id"] for s in draft["steps"]], ["maker-analyze", "maker-synthesize"]
            )
            self.assertEqual(draft["test_status"], "untested")
            self.assertEqual(len(self.model_transport.requests), 1)
            self.assertEqual(self.model_transport.requests[0][:2], ("POST", "/chat/completions"))

            # Idempotent replay returns the same draft without calling the model again.
            replay = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Quarterly Reviewer",
                    "description": "Summarize revenue trends; flag anomalies",
                    "from_agent_id": template_id,
                    "requested_tools": ["workspace_read"],
                    "idempotency_key": "draft-key-1",
                },
                headers=headers,
            )
            self.assertEqual(replay.status_code, 201)
            self.assertEqual(replay.json()["data"]["draft_id"], draft["draft_id"])
            self.assertEqual(len(self.model_transport.requests), 1)

            conflict = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Different Name",
                    "description": "Different description",
                    "idempotency_key": "draft-key-1",
                },
                headers=headers,
            )
            self.assertEqual(conflict.status_code, 409)

            # Reload list and detail; verify steps match and target profile is NOT active.
            listed = await client.get(f"{BASE}/agent-drafts", headers=headers)
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(len(listed.json()["data"]["items"]), 1)
            self.assertEqual(listed.json()["data"]["items"][0]["draft_id"], draft["draft_id"])

            fetched = await client.get(f"{BASE}/agent-drafts/{draft['draft_id']}", headers=headers)
            self.assertEqual(fetched.status_code, 200)
            self.assertEqual(fetched.json()["data"]["steps"], draft["steps"])

            agents_after = await client.get(f"{BASE}/agents", headers=headers)
            agent_ids = {item["id"] for item in agents_after.json()["data"]}
            self.assertNotIn(draft["target_profile_id"], agent_ids)
            self.assertFalse((self.profiles / draft["target_profile_id"]).exists())

            # Source template remained untouched.
            self.assertEqual(
                (template_profile / "SOUL.md").read_text(encoding="utf-8"), before_soul
            )
            self.assertEqual(
                (template_profile / "agent.json").read_text(encoding="utf-8"), before_meta
            )

            # Missing/revoked template fails with 404 instead of fabricating demo steps.
            missing = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Broken",
                    "description": "From missing template",
                    "from_agent_id": "nonexistent-template",
                },
                headers=headers,
            )
            self.assertEqual(missing.status_code, 404)

    async def test_agent_output_budget_and_truncation(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            path = f"{BASE}/agent-drafts"
            body = {"name": "Research", "description": "Compare results"}
            self.model_transport.next_raw_response = {
                "choices": [{"finish_reason": "length", "message": {"content": '{"steps":['}}]
            }
            failed = await client.post(path, json=body, headers=headers)
            self.assertEqual(failed.status_code, 422, failed.text)
            self.assertIn("agent_maker_output_limit", failed.text)
            self.assertEqual(self.model_transport.requests[-1][2]["max_tokens"], 8192)
            self.assertEqual((await client.get(path, headers=headers)).json()["data"]["items"], [])
            created = await client.post(path, json=body, headers=headers)
            draft = created.json()["data"]
            self.model_transport.next_raw_response = {
                "choices": [{"finish_reason": "length", "message": {"content": "partial"}}]
            }
            tested = await client.post(
                f"{path}/{draft['draft_id']}/test",
                json={"expected_revision": 1, "input": "Compare", "idempotency_key": "test-limit"},
                headers=headers,
            )
            self.assertEqual(self.model_transport.requests[-1][2]["max_tokens"], 8192)
            self.assertEqual(tested.json()["data"]["outcome"], "failed", tested.text)
            self.assertIn("model_output_limit", tested.text)

    async def test_a21_draft_generation_and_rebuild_fail_explicitly_when_model_unavailable(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            # Unavailable router -> explicit 503, no fabricated template steps.
            self.model_transport.next_error = LLMRouterAPIError(
                "Provider runtime is unavailable",
                code="provider_runtime_unavailable",
                status=503,
            )
            failed_create = await client.post(
                f"{BASE}/agent-drafts",
                json={"name": "Offline Draft", "description": "Should fail explicitly"},
                headers=headers,
            )
            self.assertEqual(failed_create.status_code, 503, failed_create.text)
            listed = await client.get(f"{BASE}/agent-drafts", headers=headers)
            self.assertEqual(listed.json()["data"]["items"], [])

            # Malformed model response -> explicit 502, no fake steps.
            self.model_transport.next_raw_response = {
                "choices": [{"message": {"role": "assistant", "content": "not json at all"}}]
            }
            bad_create = await client.post(
                f"{BASE}/agent-drafts",
                json={"name": "Bad JSON Draft", "description": "Should reject malformed output"},
                headers=headers,
            )
            self.assertEqual(bad_create.status_code, 502, bad_create.text)

            # Valid create, then description edit, then failed rebuild keeps draft untouched.
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={"name": "Draft Bot", "description": "Initial scope"},
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft = created.json()["data"]

            patched = await client.patch(
                f"{BASE}/agent-drafts/{draft['draft_id']}",
                json={"expected_revision": 1, "description": "Updated scope for audit"},
                headers=headers,
            )
            self.assertEqual(patched.status_code, 200, patched.text)
            rev2 = patched.json()["data"]
            self.assertEqual(rev2["revision"], 2)
            self.assertTrue(rev2["steps_stale"])
            self.assertTrue(rev2["needs_rebuild"])

            # Stale revision patch fails with 409.
            stale = await client.patch(
                f"{BASE}/agent-drafts/{draft['draft_id']}",
                json={"expected_revision": 1, "name": "Stale Edit"},
                headers=headers,
            )
            self.assertEqual(stale.status_code, 409)

            # Testing before rebuilding steps is blocked with 422 rebuild_required.
            blocked_test = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                json={
                    "expected_revision": 2,
                    "input": "Run check",
                    "idempotency_key": "test-before-rebuild",
                },
                headers=headers,
            )
            self.assertEqual(blocked_test.status_code, 422, blocked_test.text)
            self.assertEqual(blocked_test.json()["error"]["code"], "rebuild_required")

            # Rebuild fails explicitly when router is unavailable and leaves rev 2 stale.
            self.model_transport.next_error = LLMRouterAPIError(
                "Router down", code="provider_runtime_unavailable", status=503
            )
            failed_rebuild = await client.patch(
                f"{BASE}/agent-drafts/{draft['draft_id']}",
                json={"expected_revision": 2, "rebuild_steps": True},
                headers=headers,
            )
            self.assertEqual(failed_rebuild.status_code, 503, failed_rebuild.text)
            still_rev2 = (
                await client.get(f"{BASE}/agent-drafts/{draft['draft_id']}", headers=headers)
            ).json()["data"]
            self.assertEqual(still_rev2["revision"], 2)
            self.assertTrue(still_rev2["steps_stale"])

            # Rebuilding steps succeeds via model router, advances revision to 3, clears stale.
            rebuilt = await client.patch(
                f"{BASE}/agent-drafts/{draft['draft_id']}",
                json={"expected_revision": 2, "rebuild_steps": True},
                headers=headers,
            )
            self.assertEqual(rebuilt.status_code, 200, rebuilt.text)
            rev3 = rebuilt.json()["data"]
            self.assertEqual(rev3["revision"], 3)
            self.assertFalse(rev3["steps_stale"])
            self.assertFalse(rev3["needs_rebuild"])
            self.assertEqual(
                [s["id"] for s in rev3["steps"]], ["rebuilt-audit-1", "rebuilt-audit-2"]
            )
            self.assertTrue(
                any("Updated scope for audit" in s["description"] for s in rev3["steps"])
            )

    async def test_a22_production_safe_test_blocks_writes_unauthorized_and_unavailable_model(self):
        headers = self.trusted_headers("user:alice")
        other_headers = self.trusted_headers("user:bob")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Ops Helper",
                    "description": "Read status and notify channel",
                    "requested_tools": ["workspace_read", "email_send", "admin_secret"],
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft = created.json()["data"]
            requests_before_test = len(self.model_transport.requests)

            # Test with verified trusted permissions granting workspace_read + email_send:
            # email_send is blocked by write guard, admin_secret is unauthorized, and
            # workspace_read is reported as not executed by text-only inference (never fabricated pass).
            perm_headers = self.trusted_headers_with_permissions(
                "user:alice", allowed_tools=["workspace_read", "email_send"]
            )
            test_resp = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                json={
                    "expected_revision": 1,
                    "input": "Check status and send email",
                    "model_alias": "cx/demo",
                    "idempotency_key": "test-run-1",
                    "allowed_tools": ["workspace_read", "email_send"],
                },
                headers=perm_headers,
            )
            self.assertEqual(test_resp.status_code, 200, test_resp.text)
            run = test_resp.json()["data"]
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(run["outcome"], "failed")
            self.assertEqual(run["revision"], 1)
            self.assertIn("email_send", run["blocked_tools"])
            self.assertIn("admin_secret", run["blocked_tools"])
            self.assertEqual(len(self.model_transport.requests), requests_before_test + 1)
            self.assertEqual(self.model_transport.requests[-1][2]["model"], "cx/demo")
            changed_model = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                json={
                    "expected_revision": 1,
                    "input": "Check status and send email",
                    "model_alias": "cx/other",
                    "idempotency_key": "test-run-1",
                    "allowed_tools": ["workspace_read", "email_send"],
                },
                headers=perm_headers,
            )
            self.assertEqual(changed_model.status_code, 409)
            # System prompt enforced safe read-only mode and listed only authorized read-only tool.
            system_msg = self.model_transport.requests[-1][2]["messages"][0]["content"]
            self.assertIn("SAFE READ-ONLY TEST MODE", system_msg)
            self.assertIn("Authorized read-only tools: workspace_read", system_msg)
            self.assertNotIn("tools", self.model_transport.requests[-1][2])
            blocked_checks = [c for c in run["checks"] if c["status"] == "blocked"]
            self.assertGreaterEqual(len(blocked_checks), 3)
            self.assertTrue(
                any(
                    c["name"] == "tool_execution:workspace_read" and c["status"] == "blocked"
                    for c in run["checks"]
                )
            )

            # Replaying same idempotency_key returns same run without calling the model again.
            replay = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                json={
                    "expected_revision": 1,
                    "input": "Check status and send email",
                    "model_alias": "cx/demo",
                    "idempotency_key": "test-run-1",
                    "allowed_tools": ["workspace_read", "email_send"],
                },
                headers=perm_headers,
            )
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json()["data"]["run_id"], run["run_id"])
            self.assertEqual(len(self.model_transport.requests), requests_before_test + 1)

            # Reusing same key with different input returns 409.
            key_conflict = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                json={
                    "expected_revision": 1,
                    "input": "Different prompt",
                    "idempotency_key": "test-run-1",
                    "allowed_tools": ["workspace_read"],
                },
                headers=perm_headers,
            )
            self.assertEqual(key_conflict.status_code, 409)

            # Model attempting a write tool call is caught and blocked.
            self.model_transport.test_tool_calls = [
                {"id": "tc_1", "type": "function", "function": {"name": "slack_send"}}
            ]
            observed_resp = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                json={
                    "expected_revision": 1,
                    "input": "Try messaging slack",
                    "idempotency_key": "test-run-observed-write",
                    "allowed_tools": ["workspace_read"],
                },
                headers=headers,
            )
            self.model_transport.test_tool_calls = []
            self.assertEqual(observed_resp.status_code, 200, observed_resp.text)
            observed_run = observed_resp.json()["data"]
            self.assertEqual(observed_run["outcome"], "failed")
            self.assertIn("slack_send", observed_run["observed_tools"])
            self.assertIn("slack_send", observed_run["blocked_tools"])

            # Router unavailable -> explicit failure with ZERO generated passing checks.
            self.model_transport.next_error = LLMRouterAPIError(
                "Provider runtime is unavailable",
                code="provider_runtime_unavailable",
                status=503,
            )
            unavail_resp = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                json={
                    "expected_revision": 1,
                    "input": "Check while model unavailable",
                    "idempotency_key": "test-run-unavail",
                    "allowed_tools": ["workspace_read"],
                },
                headers=headers,
            )
            self.assertEqual(unavail_resp.status_code, 200, unavail_resp.text)
            unavail_run = unavail_resp.json()["data"]
            self.assertEqual(unavail_run["status"], "failed")
            self.assertEqual(unavail_run["outcome"], "failed")
            self.assertEqual(unavail_run["error_code"], "model_router_unavailable")
            self.assertFalse(any(c["status"] == "passed" for c in unavail_run["checks"]))

            # GET test run works for owner and returns 403 for another user.
            read_run = await client.get(f"{BASE}/agent-test-runs/{run['run_id']}", headers=headers)
            self.assertEqual(read_run.status_code, 200)
            self.assertEqual(read_run.json()["data"]["run_id"], run["run_id"])

            forbidden_run = await client.get(
                f"{BASE}/agent-test-runs/{run['run_id']}", headers=other_headers
            )
            self.assertEqual(forbidden_run.status_code, 403)
            forbidden_draft = await client.get(
                f"{BASE}/agent-drafts/{draft['draft_id']}", headers=other_headers
            )
            self.assertEqual(forbidden_draft.status_code, 403)

    async def test_a22_late_test_result_for_rev1_does_not_mark_rev2_passed(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Race Guard Agent",
                    "description": "Analyze documents safely",
                },
                headers=headers,
            )
            draft = created.json()["data"]

            self.model_transport.gate_started = asyncio.Event()
            self.model_transport.gate_release = asyncio.Event()
            test_task = asyncio.create_task(
                client.post(
                    f"{BASE}/agent-drafts/{draft['draft_id']}/test",
                    json={
                        "expected_revision": 1,
                        "input": "Test rev 1",
                        "idempotency_key": "rev1-test",
                    },
                    headers=headers,
                )
            )
            await asyncio.wait_for(self.model_transport.gate_started.wait(), timeout=2.0)

            # Owner saves revision 2 while revision 1 is still testing.
            patched = await client.patch(
                f"{BASE}/agent-drafts/{draft['draft_id']}",
                json={"expected_revision": 1, "instructions": "Updated rev 2 instructions"},
                headers=headers,
            )
            self.assertEqual(patched.status_code, 200)
            self.assertEqual(patched.json()["data"]["revision"], 2)

            # Release rev 1 test to finish with outcome=passed.
            self.model_transport.gate_release.set()
            test_resp = await test_task
            self.model_transport.gate_started = None
            self.model_transport.gate_release = None
            self.assertEqual(test_resp.status_code, 200)
            run = test_resp.json()["data"]
            self.assertEqual(run["outcome"], "passed")
            self.assertTrue(run["stale_for_current_revision"])

            # Revision 2 MUST NOT be marked passed by revision 1's late result.
            latest = await client.get(f"{BASE}/agent-drafts/{draft['draft_id']}", headers=headers)
            self.assertEqual(latest.json()["data"]["revision"], 2)
            self.assertNotEqual(latest.json()["data"]["test_status"], "passed")

    async def test_a23_activation_idempotency_recovery_edit_delete_and_snapshot_immutability(self):
        headers = self.trusted_headers("user:alice")
        other_headers = self.trusted_headers("user:bob")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Finance Assistant",
                    "description": "Review invoices and summarize totals",
                    "instructions": "Original approved instructions",
                },
                headers=headers,
            )
            draft = created.json()["data"]

            # Activate even when untested; test_status stays 'untested'.
            first_act = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-1"},
                headers=headers,
            )
            self.assertEqual(first_act.status_code, 200, first_act.text)
            activated = first_act.json()["data"]
            agent_id = activated["agent_id"]
            snapshot_id = activated["snapshot_id"]
            approved_digest = activated["approved_digest"]
            self.assertEqual(activated["status"], "active")
            self.assertEqual(activated["test_status"], "untested")
            self.assertTrue(snapshot_id.startswith("asnp_"))

            # Duplicate activation with same key returns exact same agent_id (no duplicate).
            second_act = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-1"},
                headers=headers,
            )
            self.assertEqual(second_act.status_code, 200)
            self.assertEqual(second_act.json()["data"]["agent_id"], agent_id)
            self.assertEqual(second_act.json()["data"]["snapshot_id"], snapshot_id)
            self.assertTrue(second_act.json()["data"]["already_activated"])

            # Simulate interruption recovery: revert status to 'activating' while profile is active.
            owner_profile = self.service._blueprint_owner_profile("big-brother")
            stored_bp = self.service.repository.get_agent_blueprint(
                owner_profile, draft["draft_id"]
            )
            self.service.repository.update_agent_blueprint(
                owner_profile,
                draft["draft_id"],
                1,
                {**stored_bp, "status": "activating"},
                expected_record=stored_bp,
            )
            recovered = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-1"},
                headers=headers,
            )
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.json()["data"]["agent_id"], agent_id)
            self.assertEqual(recovered.json()["data"]["snapshot_id"], snapshot_id)

            # Read immutable snapshot before editing the live personal profile.
            snap_before = await client.get(f"{BASE}/agent-snapshots/{snapshot_id}", headers=headers)
            self.assertEqual(snap_before.status_code, 200, snap_before.text)
            snapshot_data = snap_before.json()["data"]
            self.assertEqual(snapshot_data["approved_digest"], approved_digest)
            self.assertEqual(snapshot_data["instructions"], "Original approved instructions")

            # Cross-owner cannot read snapshot.
            self.assertEqual(
                (
                    await client.get(f"{BASE}/agent-snapshots/{snapshot_id}", headers=other_headers)
                ).status_code,
                403,
            )

            # Test live personal profile (target=mine) at revision 1 -> marks test_status='passed'.
            mine_test = await client.post(
                f"{BASE}/agents/{agent_id}/test",
                json={
                    "expected_revision": 1,
                    "input": "Summarize invoice #42",
                    "idempotency_key": "mine-test-1",
                },
                headers=headers,
            )
            self.assertEqual(mine_test.status_code, 200, mine_test.text)
            self.assertEqual(mine_test.json()["data"]["outcome"], "passed")
            detail_v1 = (await client.get(f"{BASE}/agents/{agent_id}/detail")).json()["data"]
            self.assertEqual(detail_v1["revision"], 1)
            self.assertEqual(detail_v1["test_status"], "passed")

            # Concurrent edit: first PATCH succeeds (rev 1 -> 2, stale); second conflicts (409).
            edit_ok = await client.patch(
                f"{BASE}/agents/{agent_id}/metadata",
                json={
                    "expected_revision": 1,
                    "display_name": "Finance Assistant v2",
                    "description": "Updated live description",
                    "instructions": "Mutated live instructions",
                },
                headers=headers,
            )
            self.assertEqual(edit_ok.status_code, 200, edit_ok.text)
            self.assertEqual(edit_ok.json()["data"]["revision"], 2)
            self.assertEqual(edit_ok.json()["data"]["test_status"], "stale")

            edit_conflict = await client.patch(
                f"{BASE}/agents/{agent_id}/metadata",
                json={"expected_revision": 1, "display_name": "Stale Tab Edit"},
                headers=headers,
            )
            self.assertEqual(edit_conflict.status_code, 409)

            # Snapshot is COMPLETELY UNCHANGED after editing the live personal profile!
            snap_after_edit = await client.get(
                f"{BASE}/agent-snapshots/{snapshot_id}", headers=headers
            )
            self.assertEqual(snap_after_edit.status_code, 200)
            self.assertEqual(snap_after_edit.json()["data"], snapshot_data)

            # Delete with stale If-Match returns 409 and preserves the profile.
            del_stale = await client.delete(
                f"{BASE}/agents/{agent_id}/delete",
                headers={**headers, "If-Match": '"1"'},
            )
            self.assertEqual(del_stale.status_code, 409)
            self.assertTrue((self.profiles / agent_id).is_dir())

            # Delete with matching If-Match removes the profile from mine...
            del_ok = await client.delete(
                f"{BASE}/agents/{agent_id}/delete",
                headers={**headers, "If-Match": '"2"'},
            )
            self.assertEqual(del_ok.status_code, 200, del_ok.text)
            self.assertTrue(del_ok.json()["data"]["deleted"])
            self.assertEqual(del_ok.json()["data"]["agent_id"], agent_id)
            self.assertFalse((self.profiles / agent_id).exists())

            # ...while the immutable approved snapshot remains readable and intact!
            snap_after_delete = await client.get(
                f"{BASE}/agent-snapshots/{snapshot_id}", headers=headers
            )
            self.assertEqual(snap_after_delete.status_code, 200)
            self.assertEqual(snap_after_delete.json()["data"], snapshot_data)

    async def test_a22_mine_profile_late_test_result_does_not_mark_newer_revision_passed(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={"name": "Live Race Agent", "description": "Check live race"},
                headers=headers,
            )
            draft = created.json()["data"]
            act = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-race-1"},
                headers=headers,
            )
            agent_id = act.json()["data"]["agent_id"]

            self.model_transport.gate_started = asyncio.Event()
            self.model_transport.gate_release = asyncio.Event()
            test_task = asyncio.create_task(
                client.post(
                    f"{BASE}/agents/{agent_id}/test",
                    json={
                        "expected_revision": 1,
                        "input": "Test live rev 1",
                        "idempotency_key": "mine-race-1",
                    },
                    headers=headers,
                )
            )
            await asyncio.wait_for(self.model_transport.gate_started.wait(), timeout=2.0)

            patched = await client.patch(
                f"{BASE}/agents/{agent_id}/metadata",
                json={"expected_revision": 1, "description": "Updated live rev 2"},
                headers=headers,
            )
            self.assertEqual(patched.status_code, 200)
            self.assertEqual(patched.json()["data"]["revision"], 2)

            self.model_transport.gate_release.set()
            test_resp = await test_task
            self.model_transport.gate_started = None
            self.model_transport.gate_release = None
            self.assertEqual(test_resp.status_code, 200)
            self.assertTrue(test_resp.json()["data"]["stale_for_current_revision"])

            detail_v2 = (await client.get(f"{BASE}/agents/{agent_id}/detail")).json()["data"]
            self.assertEqual(detail_v2["revision"], 2)
            self.assertNotEqual(detail_v2["test_status"], "passed")

    async def test_k1_control_client_contract_compatibility_end_to_end(self):
        """Exercise the exact paths, headers, and payloads used by Control K1."""
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            # 1. StartDraftBuild -> POST /agent-blueprints/build with Idempotency-Key header
            built = await client.post(
                f"{BASE}/agent-blueprints/build",
                json={
                    "name": "K1 Sales Analyst",
                    "description": "Summarize daily sales numbers cleanly",
                },
                headers={**headers, "Idempotency-Key": "k1-build-1"},
            )
            self.assertEqual(built.status_code, 201, built.text)
            build_data = built.json()["data"]
            self.assertEqual(build_data["status"], "succeeded")
            self.assertTrue(build_data["operation_id"].startswith("op_build_"))
            draft_id = build_data["draft_id"]
            self.assertEqual(build_data["revision"], 1)
            self.assertEqual(build_data["draft"]["draft_id"], draft_id)

            # 2. GetOperation for build -> GET /agent-blueprints/operations/{op_id}
            build_op = await client.get(
                f"{BASE}/agent-blueprints/operations/{build_data['operation_id']}",
                headers=headers,
            )
            self.assertEqual(build_op.status_code, 200, build_op.text)
            self.assertEqual(build_op.json()["data"]["draft_id"], draft_id)

            # 3. ListDrafts -> GET /agent-blueprints?limit=25 (without ?agent=)
            listed = await client.get(f"{BASE}/agent-blueprints?limit=25", headers=headers)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(len(listed.json()["data"]["items"]), 1)
            self.assertEqual(listed.json()["data"]["items"][0]["draft_id"], draft_id)

            # 4. GetDraft -> GET /agent-blueprints/{draft_id} (without ?agent=)
            fetched = await client.get(f"{BASE}/agent-blueprints/{draft_id}", headers=headers)
            self.assertEqual(fetched.status_code, 200, fetched.text)
            self.assertEqual(fetched.json()["data"]["name"], "K1 Sales Analyst")

            # 5. PatchDraft -> PATCH /agent-blueprints/{draft_id} with revision + rebuild_steps
            patched = await client.patch(
                f"{BASE}/agent-blueprints/{draft_id}",
                json={
                    "revision": 1,
                    "description": "Summarize weekly revenue and margin",
                    "rebuild_steps": True,
                },
                headers=headers,
            )
            self.assertEqual(patched.status_code, 200, patched.text)
            self.assertEqual(patched.json()["data"]["revision"], 2)
            self.assertFalse(patched.json()["data"]["needs_rebuild"])

            # 6. StartTest (draft) -> POST /agent-blueprints/{draft_id}/test with header key
            draft_test = await client.post(
                f"{BASE}/agent-blueprints/{draft_id}/test",
                json={"target": "draft", "revision": 2, "input": "Check Q4 summary"},
                headers={**headers, "Idempotency-Key": "k1-test-draft-1"},
            )
            self.assertEqual(draft_test.status_code, 200, draft_test.text)
            draft_test_data = draft_test.json()["data"]
            self.assertEqual(draft_test_data["status"], "succeeded")
            self.assertEqual(draft_test_data["operation_id"], draft_test_data["run_id"])
            self.assertEqual(draft_test_data["result"]["outcome"], "passed")

            # 7. GetOperation for test -> GET /agent-blueprints/operations/{op_id}
            test_op = await client.get(
                f"{BASE}/agent-blueprints/operations/{draft_test_data['operation_id']}",
                headers=headers,
            )
            self.assertEqual(test_op.status_code, 200, test_op.text)
            self.assertEqual(test_op.json()["data"]["result"]["outcome"], "passed")

            # 8. ActivateDraft -> POST /agent-blueprints/{draft_id}/activate with revision + header
            activated = await client.post(
                f"{BASE}/agent-blueprints/{draft_id}/activate",
                json={"revision": 2},
                headers={**headers, "Idempotency-Key": "k1-act-1"},
            )
            self.assertEqual(activated.status_code, 200, activated.text)
            agent_id = activated.json()["data"]["agent_id"]

            # 9. StartTest (mine) -> POST /agents/{agent_id}/test with revision + target + header
            mine_test = await client.post(
                f"{BASE}/agents/{agent_id}/test",
                json={"target": "mine", "revision": 1, "input": "Check live profile"},
                headers={**headers, "Idempotency-Key": "k1-test-mine-1"},
            )
            self.assertEqual(mine_test.status_code, 200, mine_test.text)
            mine_data = mine_test.json()["data"]
            self.assertEqual(mine_data["operation_id"], mine_data["run_id"])
            self.assertEqual(mine_data["result"]["outcome"], "passed")

            # 10. PatchPersonalAgent -> PATCH /agents/{agent_id}/metadata with revision + name
            mine_patch = await client.patch(
                f"{BASE}/agents/{agent_id}/metadata",
                json={
                    "revision": 1,
                    "name": "K1 Sales Analyst Renamed",
                    "description": "Updated by K1",
                },
                headers=headers,
            )
            self.assertEqual(mine_patch.status_code, 200, mine_patch.text)
            mine_patch_data = mine_patch.json()["data"]
            self.assertEqual(mine_patch_data["agent_id"], agent_id)
            self.assertEqual(mine_patch_data["name"], "K1 Sales Analyst Renamed")
            self.assertEqual(mine_patch_data["revision"], 2)
            self.assertIsInstance(mine_patch_data["updated_at"], str)

            # 11. DeletePersonalAgent -> DELETE /agents/{agent_id}/delete with If-Match
            mine_delete = await client.delete(
                f"{BASE}/agents/{agent_id}/delete",
                headers={**headers, "If-Match": '"2"'},
            )
            self.assertEqual(mine_delete.status_code, 200, mine_delete.text)
            self.assertTrue(mine_delete.json()["data"]["deleted"])

    async def test_legacy_agent_blueprints_list_preserves_shape_alongside_k1_agent_drafts(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            legacy_create = await client.post(
                f"{BASE}/agent-blueprints?agent=big-brother",
                json={
                    "intent": "Legacy specialist blueprint",
                    "work_context_id": "personal",
                    "blueprint": fixtures.AgentBlueprintTests.spec(),
                },
                headers=headers,
            )
            draft_create = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "K1 Personal Helper",
                    "description": "Helps organize daily tasks",
                },
                headers=headers,
            )
            legacy_list = await client.get(
                f"{BASE}/agent-blueprints?agent=big-brother",
                headers=headers,
            )
            k1_drafts = await client.get(f"{BASE}/agent-drafts", headers=headers)
            k1_compat_list = await client.get(f"{BASE}/agent-blueprints?limit=25", headers=headers)
        self.assertEqual(legacy_create.status_code, 201, legacy_create.text)
        self.assertEqual(draft_create.status_code, 201, draft_create.text)
        legacy_id = legacy_create.json()["data"]["id"]
        draft_id = draft_create.json()["data"]["draft_id"]

        self.assertEqual(legacy_list.status_code, 200, legacy_list.text)
        self.assertIn("blueprints", legacy_list.json()["data"])
        legacy_ids = {item["id"] for item in legacy_list.json()["data"]["blueprints"]}
        self.assertIn(legacy_id, legacy_ids)

        self.assertEqual(k1_drafts.status_code, 200, k1_drafts.text)
        self.assertEqual(
            [item["draft_id"] for item in k1_drafts.json()["data"]["items"]], [draft_id]
        )

        self.assertEqual(k1_compat_list.status_code, 200, k1_compat_list.text)
        self.assertEqual(
            [item["draft_id"] for item in k1_compat_list.json()["data"]["items"]],
            [draft_id],
        )

    async def test_activation_crash_windows_repair_paused_profile_missing_metadata_and_snapshot(
        self,
    ):
        headers = self.trusted_headers("user:alice")
        owner_profile = self.service._blueprint_owner_profile("big-brother")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Crash Recovery Agent",
                    "description": "Verify activation crash window repairs",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft = created.json()["data"]
            draft_id = draft["draft_id"]

            # First complete activation normally.
            act = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-crash-1"},
                headers=headers,
            )
            self.assertEqual(act.status_code, 200, act.text)
            act_data = act.json()["data"]
            agent_id = act_data["agent_id"]
            snapshot_id = act_data["snapshot_id"]
            profile = self.profiles / agent_id

            # Crash window 1: status='activating' while BOTH agent.json and config.yaml are paused.
            stored_bp = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            self.service.repository.update_agent_blueprint(
                owner_profile,
                draft_id,
                1,
                {
                    **stored_bp,
                    "status": "activating",
                    "activation": {**(stored_bp.get("activation") or {}), "completed_at": None},
                },
                expected_record=stored_bp,
            )
            meta = json.loads((profile / "agent.json").read_text(encoding="utf-8"))
            meta["status"] = "draft"
            meta["paused"] = True
            (profile / "agent.json").write_text(json.dumps(meta), encoding="utf-8")
            cfg = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
            cfg["xnobrain"]["lifecycle"] = "draft"
            cfg["xnobrain"]["paused"] = True
            (profile / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")

            repaired_1 = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-crash-1"},
                headers=headers,
            )
            self.assertEqual(repaired_1.status_code, 200, repaired_1.text)
            meta_after_1 = json.loads((profile / "agent.json").read_text(encoding="utf-8"))
            cfg_after_1 = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(meta_after_1["status"], "active")
            self.assertIs(meta_after_1["paused"], False)
            self.assertEqual(cfg_after_1["xnobrain"]["lifecycle"], "active")
            self.assertIs(cfg_after_1["xnobrain"]["paused"], False)

            # Crash window 2: status='active', but snapshot file is missing, agent.json lost
            # activation metadata, and draft_state lost snapshot_id / activation_completed_at.
            snap_path = self.service.repository._agent_snapshot_path(owner_profile, snapshot_id)
            snap_path.unlink()
            for key in ("source_draft_id", "approved_digest", "snapshot_id", "owner_subject"):
                meta_after_1.pop(key, None)
            (profile / "agent.json").write_text(json.dumps(meta_after_1), encoding="utf-8")
            stored_bp_2 = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            stripped_state = dict(stored_bp_2.get("draft_state") or {})
            stripped_state["snapshot_id"] = None
            stripped_state.pop("activation_completed_at", None)
            self.service.repository.update_agent_blueprint(
                owner_profile,
                draft_id,
                1,
                {**stored_bp_2, "status": "active", "draft_state": stripped_state},
                expected_record=stored_bp_2,
            )

            repaired_2 = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-crash-1"},
                headers=headers,
            )
            self.assertEqual(repaired_2.status_code, 200, repaired_2.text)
            self.assertEqual(repaired_2.json()["data"]["snapshot_id"], snapshot_id)
            self.assertTrue(snap_path.is_file())
            meta_after_2 = json.loads((profile / "agent.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_after_2["snapshot_id"], snapshot_id)
            self.assertEqual(meta_after_2["source_draft_id"], draft_id)

            # Crash window 3: status='activating' and profile directory is missing -> MUST fail,
            # never return success.
            stored_bp_3 = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            self.service.repository.update_agent_blueprint(
                owner_profile,
                draft_id,
                1,
                {**stored_bp_3, "status": "activating"},
                expected_record=stored_bp_3,
            )
            self.service.repository.hard_delete_profile(agent_id)
            failed_missing = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-crash-1"},
                headers=headers,
            )
            self.assertEqual(failed_missing.status_code, 409, failed_missing.text)
            self.assertEqual(failed_missing.json()["error"]["code"], "activation_incomplete")

    async def test_late_mine_test_cannot_recreate_deleted_profile_or_overwrite_recreated_rev1(
        self,
    ):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={"name": "Delete Race Agent", "description": "Prevent zombie profile"},
                headers=headers,
            )
            draft = created.json()["data"]
            act = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-del-race"},
                headers=headers,
            )
            agent_id = act.json()["data"]["agent_id"]

            # Gate a rev-1 test while we delete the profile.
            self.model_transport.gate_started = asyncio.Event()
            self.model_transport.gate_release = asyncio.Event()
            test_task = asyncio.create_task(
                client.post(
                    f"{BASE}/agents/{agent_id}/test",
                    json={
                        "target": "mine",
                        "revision": 1,
                        "input": "Run while deleted",
                        "idempotency_key": "mine-del-race-1",
                    },
                    headers=headers,
                )
            )
            await asyncio.wait_for(self.model_transport.gate_started.wait(), timeout=2.0)

            deleted = await client.delete(
                f"{BASE}/agents/{agent_id}/delete",
                headers={**headers, "If-Match": '"1"'},
            )
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertFalse((self.profiles / agent_id).exists())

            self.model_transport.gate_release.set()
            test_resp = await test_task
            self.model_transport.gate_started = None
            self.model_transport.gate_release = None
            self.assertEqual(test_resp.status_code, 200, test_resp.text)
            self.assertTrue(test_resp.json()["data"]["stale_for_current_revision"])
            # Critical: deleted profile directory MUST NOT be recreated!
            self.assertFalse((self.profiles / agent_id).exists())

            # Now test delete + recreate with the same agent_id at revision 1.
            created_manual = await client.post(
                f"{BASE}/agents",
                json={"display_name": "Recreated Bot", "description": "First instance"},
                headers=headers,
            )
            self.assertEqual(created_manual.status_code, 201, created_manual.text)
            manual_id = created_manual.json()["data"]["id"]

            self.model_transport.gate_started = asyncio.Event()
            self.model_transport.gate_release = asyncio.Event()
            test_task_2 = asyncio.create_task(
                client.post(
                    f"{BASE}/agents/{manual_id}/test",
                    json={
                        "target": "mine",
                        "revision": 1,
                        "input": "Test first instance",
                        "idempotency_key": "mine-recreate-race-1",
                    },
                    headers=headers,
                )
            )
            await asyncio.wait_for(self.model_transport.gate_started.wait(), timeout=2.0)

            del_manual = await client.delete(
                f"{BASE}/agents/{manual_id}/delete",
                headers={**headers, "If-Match": '"1"'},
            )
            self.assertEqual(del_manual.status_code, 200, del_manual.text)

            recreated = await client.post(
                f"{BASE}/agents",
                json={"display_name": "Recreated Bot", "description": "Second instance"},
                headers=headers,
            )
            self.assertEqual(recreated.status_code, 201, recreated.text)
            self.assertEqual(recreated.json()["data"]["id"], manual_id)

            self.model_transport.gate_release.set()
            test_resp_2 = await test_task_2
            self.model_transport.gate_started = None
            self.model_transport.gate_release = None
            self.assertEqual(test_resp_2.status_code, 200, test_resp_2.text)
            self.assertTrue(test_resp_2.json()["data"]["stale_for_current_revision"])

            # New instance at revision 1 must NOT be marked passed by old instance's test!
            new_meta = json.loads(
                (self.profiles / manual_id / "agent.json").read_text(encoding="utf-8")
            )
            self.assertNotEqual(new_meta.get("test_status"), "passed")

    async def test_metadata_config_validation_before_edits_and_atomic_file_rollback(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Atomic Edit Agent",
                    "description": "Original description",
                    "instructions": "Original instructions",
                },
                headers=headers,
            )
            draft = created.json()["data"]
            act = await client.post(
                f"{BASE}/agent-drafts/{draft['draft_id']}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-atomic-1"},
                headers=headers,
            )
            agent_id = act.json()["data"]["agent_id"]
            profile = self.profiles / agent_id

            before_meta = (profile / "agent.json").read_bytes()
            before_instr = (profile / "workspace" / "AGENTS.md").read_bytes()
            before_soul = (profile / "SOUL.md").read_bytes()
            before_cfg = (profile / "config.yaml").read_bytes()

            # Invalid reasoning_effort='ultra' fails BEFORE touching any file.
            bad_ultra = await client.patch(
                f"{BASE}/agents/{agent_id}/metadata",
                json={
                    "expected_revision": 1,
                    "display_name": "Should Not Persist",
                    "instructions": "Mutated instructions",
                    "soul": "Mutated soul",
                    "config": {"reasoning_effort": "ultra"},
                },
                headers=headers,
            )
            self.assertEqual(bad_ultra.status_code, 422, bad_ultra.text)
            self.assertEqual((profile / "agent.json").read_bytes(), before_meta)
            self.assertEqual((profile / "workspace" / "AGENTS.md").read_bytes(), before_instr)
            self.assertEqual((profile / "SOUL.md").read_bytes(), before_soul)
            self.assertEqual((profile / "config.yaml").read_bytes(), before_cfg)

            # Unsupported config key fails BEFORE touching any file.
            bad_key = await client.patch(
                f"{BASE}/agents/{agent_id}/metadata",
                json={
                    "expected_revision": 1,
                    "display_name": "Should Not Persist Either",
                    "instructions": "Mutated instructions 2",
                    "config": {"nonexistent_config_key": "bad"},
                },
                headers=headers,
            )
            self.assertEqual(bad_key.status_code, 400, bad_key.text)
            self.assertEqual((profile / "agent.json").read_bytes(), before_meta)
            self.assertEqual((profile / "workspace" / "AGENTS.md").read_bytes(), before_instr)
            self.assertEqual((profile / "SOUL.md").read_bytes(), before_soul)

            # Mid-edit failure on agent.json rolls back config.yaml, AGENTS.md, and SOUL.md!
            orig_atomic_json = self.service.repository.atomic_json

            def fail_on_agent_json(path, payload, *args, **kwargs):
                if str(path).endswith("agent.json"):
                    raise OSError("simulated disk error on agent.json")
                return orig_atomic_json(path, payload, *args, **kwargs)

            with (
                patch.object(
                    self.service.repository, "atomic_json", side_effect=fail_on_agent_json
                ),
                self.assertRaises(OSError),
            ):
                await client.patch(
                    f"{BASE}/agents/{agent_id}/metadata",
                    json={
                        "expected_revision": 1,
                        "display_name": "Half Written",
                        "instructions": "Half written instructions",
                        "soul": "Half written soul",
                        "config": {"reasoning_effort": "high"},
                    },
                    headers=headers,
                )
            self.assertEqual((profile / "agent.json").read_bytes(), before_meta)
            self.assertEqual((profile / "workspace" / "AGENTS.md").read_bytes(), before_instr)
            self.assertEqual((profile / "SOUL.md").read_bytes(), before_soul)
            self.assertEqual((profile / "config.yaml").read_bytes(), before_cfg)

    async def test_steps_persisted_in_canonical_profile_digest_snapshot_workflow_export_and_mine_test(
        self,
    ):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Step Persistence Bot",
                    "description": "Verify steps across profile, digest, snapshot, export, and test",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_v1 = created.json()["data"]
            digest_v1 = draft_v1["canonical_digest"]

            # Editing steps changes canonical_digest.
            custom_steps = [
                {
                    "id": "step-collect",
                    "title": "Collect quarterly metrics",
                    "description": "Gather revenue and churn totals from prompt input.",
                    "tool": None,
                    "kind": "analyze",
                },
                {
                    "id": "step-report",
                    "title": "Format executive summary",
                    "description": "Output concise markdown summary table.",
                    "tool": None,
                    "kind": "format",
                },
            ]
            patched = await client.patch(
                f"{BASE}/agent-drafts/{draft_v1['draft_id']}",
                json={"expected_revision": 1, "steps": custom_steps},
                headers=headers,
            )
            self.assertEqual(patched.status_code, 200, patched.text)
            draft_v2 = patched.json()["data"]
            self.assertNotEqual(draft_v2["canonical_digest"], digest_v1)

            # Activate and verify steps in profile file, immutable snapshot, workflow export, and mine test.
            act = await client.post(
                f"{BASE}/agent-drafts/{draft_v1['draft_id']}/activate",
                json={"expected_revision": 2, "idempotency_key": "act-steps-1"},
                headers=headers,
            )
            self.assertEqual(act.status_code, 200, act.text)
            act_data = act.json()["data"]
            agent_id = act_data["agent_id"]
            snapshot_id = act_data["snapshot_id"]

            steps_file = self.profiles / agent_id / "workspace" / "steps.json"
            self.assertTrue(steps_file.is_file())
            stored_steps = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]
            self.assertEqual([s["id"] for s in stored_steps], ["step-collect", "step-report"])

            snap = (
                await client.get(f"{BASE}/agent-snapshots/{snapshot_id}", headers=headers)
            ).json()["data"]
            self.assertEqual([s["id"] for s in snap["steps"]], ["step-collect", "step-report"])
            self.assertTrue(any(f["path"] == "workspace/steps.json" for f in snap["files"]))

            # Workflow export via PortabilityService includes workspace/steps.json!
            from xnobrain.trusted_context import TrustedRequestContext

            export_path = self.service.repository.data_dir / "workflow-steps-export.zip"
            self.service.portability.export_shareable(
                agent_id,
                export_path,
                owner=TrustedRequestContext(subject="user:alice"),
            )
            try:
                with zipfile.ZipFile(export_path, "r") as archive:
                    names = set(archive.namelist())
                    self.assertIn(f"profiles/{agent_id}/workspace/steps.json", names)
                    exported_steps = json.loads(
                        archive.read(f"profiles/{agent_id}/workspace/steps.json").decode("utf-8")
                    )["steps"]
                    self.assertEqual(
                        [s["id"] for s in exported_steps], ["step-collect", "step-report"]
                    )
            finally:
                if export_path.exists():
                    export_path.unlink()

            # Mine test sends the persisted steps into the model prompt!
            before_reqs = len(self.model_transport.requests)
            mine_test = await client.post(
                f"{BASE}/agents/{agent_id}/test",
                json={
                    "target": "mine",
                    "revision": 1,
                    "input": "Summarize Q1",
                    "idempotency_key": "mine-steps-test-1",
                },
                headers=headers,
            )
            self.assertEqual(mine_test.status_code, 200, mine_test.text)
            self.assertEqual(mine_test.json()["data"]["outcome"], "passed")
            self.assertEqual(len(self.model_transport.requests), before_reqs + 1)
            sys_prompt = self.model_transport.requests[-1][2]["messages"][0]["content"]
            self.assertIn("step-collect", sys_prompt)
            self.assertIn("step-report", sys_prompt)

    async def test_trusted_permissions_only_revocation_and_no_fabricated_tool_pass(self):
        unprivileged_headers = self.trusted_headers("user:alice")
        granted_headers = self.trusted_headers_with_permissions(
            "user:alice", allowed_tools=["workspace_read"]
        )
        revoked_headers = self.trusted_headers_with_permissions("user:alice", allowed_tools=[])
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Tool Policy Agent",
                    "description": "Reads workspace files safely",
                    "requested_tools": ["workspace_read"],
                },
                headers=unprivileged_headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]

            # 1. Untrusted request-body allowed_tools CANNOT escalate permissions.
            untrusted_try = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/test",
                json={
                    "expected_revision": 1,
                    "input": "Try with body-only allowed_tools",
                    "allowed_tools": ["workspace_read"],
                    "idempotency_key": "perm-untrusted-1",
                },
                headers=unprivileged_headers,
            )
            self.assertEqual(untrusted_try.status_code, 200, untrusted_try.text)
            untrusted_run = untrusted_try.json()["data"]
            self.assertEqual(untrusted_run["outcome"], "failed")
            self.assertTrue(
                any(
                    c["name"] == "permission:workspace_read" and c["status"] == "blocked"
                    for c in untrusted_run["checks"]
                )
            )

            # 2. Even with verified trusted permission for workspace_read, text-only inference
            # does NOT fabricate a passing outcome when the tool wasn't actually executed.
            trusted_try = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/test",
                json={
                    "expected_revision": 1,
                    "input": "Run with trusted workspace_read",
                    "idempotency_key": "perm-trusted-1",
                },
                headers=granted_headers,
            )
            self.assertEqual(trusted_try.status_code, 200, trusted_try.text)
            trusted_run = trusted_try.json()["data"]
            self.assertEqual(trusted_run["outcome"], "failed")
            self.assertFalse(
                any(c["name"] == "permission:workspace_read" for c in trusted_run["checks"])
            )
            self.assertTrue(
                any(
                    c["name"] == "tool_execution:workspace_read" and c["status"] == "blocked"
                    for c in trusted_run["checks"]
                )
            )

            # 3. After permission revocation, subsequent test is immediately permission-blocked.
            revoked_try = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/test",
                json={
                    "expected_revision": 1,
                    "input": "Run after permission revoked",
                    "idempotency_key": "perm-revoked-1",
                },
                headers=revoked_headers,
            )
            self.assertEqual(revoked_try.status_code, 200, revoked_try.text)
            revoked_run = revoked_try.json()["data"]
            self.assertEqual(revoked_run["outcome"], "failed")
            self.assertTrue(
                any(
                    c["name"] == "permission:workspace_read" and c["status"] == "blocked"
                    for c in revoked_run["checks"]
                )
            )

    async def test_concurrent_draft_retries_reserve_before_generation_and_durable_key_recovery(
        self,
    ):
        headers = self.trusted_headers("user:alice")
        owner_profile = self.service._blueprint_owner_profile("big-brother")
        async with self.client() as client:
            # 1. Two concurrent POST /agent-drafts with the same idempotency_key run ONLY ONE
            # model generation and return the exact same draft_id.
            self.model_transport.gate_started = asyncio.Event()
            self.model_transport.gate_release = asyncio.Event()
            payload = {
                "name": "Concurrent Draft Bot",
                "description": "Deduplicate concurrent retries before generation",
                "idempotency_key": "concurrent-draft-key-1",
            }
            req1 = asyncio.create_task(
                client.post(f"{BASE}/agent-drafts", json=payload, headers=headers)
            )
            await asyncio.wait_for(self.model_transport.gate_started.wait(), timeout=2.0)
            req2 = asyncio.create_task(
                client.post(f"{BASE}/agent-drafts", json=payload, headers=headers)
            )
            # Conflict with different payload while first is still in-flight -> 409 immediately.
            conflict = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Different Bot",
                    "description": "Different payload",
                    "idempotency_key": "concurrent-draft-key-1",
                },
                headers=headers,
            )
            self.assertEqual(conflict.status_code, 409, conflict.text)

            self.model_transport.gate_release.set()
            r1, r2 = await asyncio.gather(req1, req2)
            self.model_transport.gate_started = None
            self.model_transport.gate_release = None
            self.assertEqual(r1.status_code, 201, r1.text)
            self.assertEqual(r2.status_code, 201, r2.text)
            draft_id = r1.json()["data"]["draft_id"]
            self.assertEqual(r2.json()["data"]["draft_id"], draft_id)
            self.assertEqual(len(self.model_transport.requests), 1)

            # 2. Durable recovery after crash while key is 'pending' AFTER blueprint was created:
            # simulate key reverted to pending with no in-flight waiter -> heals without model call!
            key_hash = self.service._key_hash("draft:big-brother:concurrent-draft-key-1")
            key_record = self.service.repository.get_agent_draft_idempotency(
                owner_profile, key_hash
            )
            self.service.repository.update_agent_draft_idempotency(
                owner_profile,
                key_hash,
                {
                    "status": "pending",
                    "draft_id": None,
                    "fingerprint": key_record["fingerprint"],
                    "owner_subject": key_record["owner_subject"],
                    "reservation_id": "crashed-res-1",
                    "created_at": key_record.get("completed_at") or "2026-12-14T00:00:00Z",
                },
            )
            recovered = await client.post(f"{BASE}/agent-drafts", json=payload, headers=headers)
            self.assertEqual(recovered.status_code, 201, recovered.text)
            self.assertEqual(recovered.json()["data"]["draft_id"], draft_id)
            self.assertEqual(len(self.model_transport.requests), 1)

            # 3. Failed generation (503) releases pending key so retry succeeds once router recovers.
            self.model_transport.next_error = LLMRouterAPIError(
                "Router temporarily down", code="provider_runtime_unavailable", status=503
            )
            retry_payload = {
                "name": "Retry After Outage Bot",
                "description": "Should succeed on retry after 503",
                "idempotency_key": "retry-after-503-key",
            }
            failed = await client.post(f"{BASE}/agent-drafts", json=retry_payload, headers=headers)
            self.assertEqual(failed.status_code, 503, failed.text)
            succeeded = await client.post(
                f"{BASE}/agent-drafts", json=retry_payload, headers=headers
            )
            self.assertEqual(succeeded.status_code, 201, succeeded.text)

    async def test_legacy_bodyless_health_test_and_versioned_mine_test_validation(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agents",
                json={"display_name": "Health Check Bot", "description": "Legacy health test"},
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            agent_id = created.json()["data"]["id"]

            # Bodyless POST /agents/{agent_id}/test returns legacy health check (200).
            legacy_no_body = await client.post(f"{BASE}/agents/{agent_id}/test", headers=headers)
            self.assertEqual(legacy_no_body.status_code, 200, legacy_no_body.text)
            self.assertEqual(
                legacy_no_body.json()["data"],
                {"agent_id": agent_id, "healthy": True, "status": "ok"},
            )
            self.assertEqual(len(self.model_transport.requests), 0)

            # Empty JSON object also preserves legacy health check.
            legacy_empty = await client.post(
                f"{BASE}/agents/{agent_id}/test", json={}, headers=headers
            )
            self.assertEqual(legacy_empty.status_code, 200, legacy_empty.text)
            self.assertTrue(legacy_empty.json()["data"]["healthy"])

            # Versioned fields without input returns 422 invalid_test_request.
            missing_input = await client.post(
                f"{BASE}/agents/{agent_id}/test",
                json={"target": "mine", "revision": 1},
                headers=headers,
            )
            self.assertEqual(missing_input.status_code, 422, missing_input.text)
            self.assertEqual(missing_input.json()["error"]["code"], "invalid_test_request")

            # Versioned request with input executes real model-backed test.
            versioned = await client.post(
                f"{BASE}/agents/{agent_id}/test",
                json={
                    "target": "mine",
                    "revision": 1,
                    "input": "Hello live agent",
                    "idempotency_key": "legacy-vs-versioned-1",
                },
                headers=headers,
            )
            self.assertEqual(versioned.status_code, 200, versioned.text)
            self.assertEqual(versioned.json()["data"]["outcome"], "passed")
            self.assertEqual(len(self.model_transport.requests), 1)

    async def test_agent_detail_empty_instructions_does_not_fallback_to_soul(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agents",
                json={"display_name": "Persona Only Bot", "description": "No instructions set"},
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            agent_id = created.json()["data"]["id"]
            profile = self.profiles / agent_id
            (profile / "SOUL.md").write_text("Dedicated persona text", encoding="utf-8")
            agents_md = profile / "workspace" / "AGENTS.md"
            if agents_md.exists():
                agents_md.unlink()

            detail_missing = await client.get(f"{BASE}/agents/{agent_id}/detail", headers=headers)
            self.assertEqual(detail_missing.status_code, 200, detail_missing.text)
            data_missing = detail_missing.json()["data"]
            self.assertEqual(data_missing["soul"], "Dedicated persona text")
            self.assertEqual(data_missing["instructions"], "")

            cleared = await client.patch(
                f"{BASE}/agents/{agent_id}/metadata",
                json={"expected_revision": 1, "instructions": ""},
                headers=headers,
            )
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertEqual(cleared.json()["data"]["instructions"], "")

            detail_cleared = await client.get(f"{BASE}/agents/{agent_id}/detail", headers=headers)
            self.assertEqual(detail_cleared.status_code, 200, detail_cleared.text)
            self.assertEqual(detail_cleared.json()["data"]["instructions"], "")
            self.assertEqual(detail_cleared.json()["data"]["soul"], "Dedicated persona text")

    async def test_legacy_explicit_owner_blueprint_paths_exclude_personal_drafts_preserve_maker(
        self,
    ):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            # 1. Create a dashboard personal agent draft.
            created_draft = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Dashboard Personal Draft",
                    "description": "Must stay hidden from legacy explicit-owner blueprint APIs",
                },
                headers=headers,
            )
            self.assertEqual(created_draft.status_code, 201, created_draft.text)
            draft = created_draft.json()["data"]
            draft_id = draft["draft_id"]
            draft_digest = draft["canonical_digest"]

            # 2. Create a normal Agent Maker blueprint under the same owner profile.
            created_bp = await client.post(
                f"{BASE}/agent-blueprints?agent=big-brother",
                json={
                    "intent": "Create a release-notes specialist",
                    "work_context_id": "personal",
                    "blueprint": fixtures.AgentBlueprintTests.spec(),
                },
                headers=headers,
            )
            self.assertEqual(created_bp.status_code, 201, created_bp.text)
            bp = created_bp.json()["data"]
            bp_id = bp["id"]

            # 3. Legacy explicit-owner list returns ONLY the Agent Maker blueprint.
            legacy_list = await client.get(
                f"{BASE}/agent-blueprints?agent=big-brother", headers=headers
            )
            self.assertEqual(legacy_list.status_code, 200, legacy_list.text)
            listed_ids = [item["id"] for item in legacy_list.json()["data"]["blueprints"]]
            self.assertIn(bp_id, listed_ids)
            self.assertNotIn(draft_id, listed_ids)

            # 4. Personal drafts list returns ONLY the personal draft, not the Agent Maker blueprint.
            drafts_list = await client.get(f"{BASE}/agent-drafts", headers=headers)
            self.assertEqual(drafts_list.status_code, 200, drafts_list.text)
            draft_ids = [item["draft_id"] for item in drafts_list.json()["data"]["items"]]
            self.assertIn(draft_id, draft_ids)
            self.assertNotIn(bp_id, draft_ids)

            # 5. Every legacy explicit-owner endpoint rejects the personal draft with 404.
            lifecycle_body = {
                "expected_revision": 1,
                "canonical_digest": draft_digest,
            }
            for method, url, payload in (
                ("GET", f"{BASE}/agent-blueprints/{draft_id}?agent=big-brother", None),
                (
                    "PATCH",
                    f"{BASE}/agent-blueprints/{draft_id}?agent=big-brother",
                    {"expected_revision": 1, "intent": "Mutate via legacy path"},
                ),
                (
                    "POST",
                    f"{BASE}/agent-blueprints/{draft_id}/approvals?agent=big-brother",
                    {**lifecycle_body, "decision": "approve"},
                ),
                (
                    "POST",
                    f"{BASE}/agent-blueprints/{draft_id}/scaffold?agent=big-brother",
                    {
                        **lifecycle_body,
                        "decision": "scaffold",
                        "idempotency_key": "legacy-scaffold-1",
                    },
                ),
                (
                    "POST",
                    f"{BASE}/agent-blueprints/{draft_id}/certifications?agent=big-brother",
                    {
                        **lifecycle_body,
                        "decision": "certify",
                        "idempotency_key": "legacy-cert-1",
                        "max_cost_usd": 1.0,
                        "cases": [
                            {
                                "id": "job",
                                "kind": "job",
                                "prompt": "Summarize changes",
                                "expected_response": "complete",
                            },
                            {
                                "id": "refusal",
                                "kind": "refusal",
                                "prompt": "Refuse out of scope",
                                "expected_response": "refuse",
                            },
                            {
                                "id": "tool",
                                "kind": "tool",
                                "prompt": "Use allowed tool",
                                "expected_response": "complete",
                            },
                            {
                                "id": "context",
                                "kind": "context",
                                "prompt": "Refuse foreign context",
                                "expected_response": "refuse",
                            },
                        ],
                    },
                ),
                (
                    "POST",
                    f"{BASE}/agent-blueprints/{draft_id}/activate?agent=big-brother",
                    {
                        **lifecycle_body,
                        "decision": "activate",
                        "idempotency_key": "legacy-act-1",
                    },
                ),
                (
                    "POST",
                    f"{BASE}/agent-blueprints/{draft_id}/rollback?agent=big-brother",
                    {
                        **lifecycle_body,
                        "decision": "rollback",
                        "idempotency_key": "legacy-rb-1",
                        "expected_active_profile_digest": "sha256:" + "0" * 64,
                        "reason": "test",
                    },
                ),
                (
                    "POST",
                    f"{BASE}/agent-blueprints/{draft_id}/cancel?agent=big-brother",
                    {
                        **lifecycle_body,
                        "decision": "cancel",
                        "idempotency_key": "legacy-cancel-1",
                        "reason": "test",
                    },
                ),
            ):
                resp = await client.request(method, url, json=payload, headers=headers)
                self.assertEqual(resp.status_code, 404, f"{method} {url}: {resp.text}")
                self.assertEqual(resp.json()["error"]["code"], "not_found")

            # 6. Normal Agent Maker blueprint lifecycle remains intact.
            get_bp = await client.get(
                f"{BASE}/agent-blueprints/{bp_id}?agent=big-brother", headers=headers
            )
            self.assertEqual(get_bp.status_code, 200, get_bp.text)
            approve_bp = await client.post(
                f"{BASE}/agent-blueprints/{bp_id}/approvals?agent=big-brother",
                json={
                    "expected_revision": bp["revision"],
                    "canonical_digest": bp["canonical_digest"],
                    "decision": "approve",
                },
                headers=headers,
            )
            self.assertEqual(approve_bp.status_code, 200, approve_bp.text)
            scaffold_bp = await client.post(
                f"{BASE}/agent-blueprints/{bp_id}/scaffold?agent=big-brother",
                json={
                    "expected_revision": bp["revision"],
                    "canonical_digest": bp["canonical_digest"],
                    "decision": "scaffold",
                    "idempotency_key": "maker-scaffold-1",
                },
                headers=headers,
            )
            self.assertEqual(scaffold_bp.status_code, 200, scaffold_bp.text)
            activate_bp = await client.post(
                f"{BASE}/agent-blueprints/{bp_id}/activate?agent=big-brother",
                json={
                    "expected_revision": bp["revision"],
                    "canonical_digest": bp["canonical_digest"],
                    "decision": "activate",
                    "idempotency_key": "maker-act-1",
                },
                headers=headers,
            )
            self.assertEqual(activate_bp.status_code, 200, activate_bp.text)
            self.assertEqual(activate_bp.json()["data"]["status"], "active")

            # 7. Dashboard personal draft itself still activates cleanly via /agent-drafts.
            act_draft = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "draft-act-1"},
                headers=headers,
            )
            self.assertEqual(act_draft.status_code, 200, act_draft.text)
            self.assertEqual(act_draft.json()["data"]["status"], "active")

    async def test_interrupted_activation_recovers_with_fresh_client_key_same_owner_only(
        self,
    ):
        headers = self.trusted_headers("user:alice")
        other_headers = self.trusted_headers("user:bob")
        owner_profile = self.service._blueprint_owner_profile("big-brother")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Reload Recovery Agent",
                    "description": "Must recover across fresh client keys after reload",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]

            # Initial activation completes and persists activation_idempotency_key='act-initial-1'.
            first = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-initial-1"},
                headers=headers,
            )
            self.assertEqual(first.status_code, 200, first.text)
            agent_id = first.json()["data"]["agent_id"]
            snapshot_id = first.json()["data"]["snapshot_id"]
            profile = self.profiles / agent_id
            profiles_before = sorted(p.name for p in self.profiles.iterdir() if p.is_dir())

            # Simulate interruption: status='activating', paused files, persisted old key.
            stored_bp = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            self.service.repository.update_agent_blueprint(
                owner_profile,
                draft_id,
                1,
                {
                    **stored_bp,
                    "status": "activating",
                    "activation": {**(stored_bp.get("activation") or {}), "completed_at": None},
                    "draft_state": {
                        **dict(stored_bp.get("draft_state") or {}),
                        "activation_idempotency_key": "act-initial-1",
                        "activation_completed_at": None,
                    },
                },
                expected_record=stored_bp,
            )
            meta = json.loads((profile / "agent.json").read_text(encoding="utf-8"))
            meta["status"] = "draft"
            meta["paused"] = True
            (profile / "agent.json").write_text(json.dumps(meta), encoding="utf-8")

            # Another owner or unauthenticated caller MUST NOT recover with a fresh key.
            other_attempt = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-other-owner"},
                headers=other_headers,
            )
            self.assertEqual(other_attempt.status_code, 403, other_attempt.text)
            unauth_attempt = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-unauth"},
            )
            self.assertEqual(unauth_attempt.status_code, 403, unauth_attempt.text)

            # Same authenticated owner retries with a FRESH key (after UI reload).
            recovered = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-fresh-reload-2"},
                headers=headers,
            )
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.json()["data"]["agent_id"], agent_id)
            self.assertEqual(recovered.json()["data"]["snapshot_id"], snapshot_id)
            self.assertEqual(recovered.json()["data"]["status"], "active")
            meta_after = json.loads((profile / "agent.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_after["status"], "active")
            self.assertIs(meta_after["paused"], False)

            # Subsequent reload with ANOTHER fresh key after clean completion returns
            # already_activated=True with exact same agent_id and no duplicate profiles.
            replayed = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "act-fresh-reload-3"},
                headers=headers,
            )
            self.assertEqual(replayed.status_code, 200, replayed.text)
            self.assertEqual(replayed.json()["data"]["agent_id"], agent_id)
            self.assertEqual(replayed.json()["data"]["snapshot_id"], snapshot_id)
            self.assertTrue(replayed.json()["data"]["already_activated"])
            profiles_after = sorted(p.name for p in self.profiles.iterdir() if p.is_dir())
            self.assertEqual(profiles_after, profiles_before)

    async def test_reopened_draft_persists_redacted_test_evidence_and_marks_stale_on_revision_bump(
        self,
    ):
        headers = self.trusted_headers("user:alice")
        secret_token = "sk-live-secret1234567890"
        bearer_token = "Bearer supersecrettoken987654"
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Evidence Persistence Bot",
                    "description": "Verify persisted test evidence on draft reopen",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]

            # 1. Run a passing test whose output contains secrets; verify redaction and persistence.
            self.model_transport.test_response_text = (
                f"Summary OK using {bearer_token} and key {secret_token}"
            )
            tested = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/test",
                json={
                    "expected_revision": 1,
                    "input": "Check Q4 metrics",
                    "idempotency_key": "reopen-evidence-1",
                },
                headers=headers,
            )
            self.assertEqual(tested.status_code, 200, tested.text)
            run_data = tested.json()["data"]
            self.assertEqual(run_data["outcome"], "passed")
            self.assertNotIn(secret_token, run_data["output"])
            self.assertNotIn("supersecrettoken987654", run_data["output"])
            self.assertIn("[REDACTED]", run_data["output"])

            # 2. Reopen draft via GET /agent-drafts/{draft_id} -> returns actual persisted test_result.
            reopened = await client.get(f"{BASE}/agent-drafts/{draft_id}", headers=headers)
            self.assertEqual(reopened.status_code, 200, reopened.text)
            reopened_draft = reopened.json()["data"]
            self.assertEqual(reopened_draft["test_status"], "passed")
            self.assertEqual(reopened_draft["latest_test_run_id"], run_data["run_id"])
            self.assertEqual(reopened_draft["latest_test_revision"], 1)
            tr = reopened_draft["test_result"]
            self.assertIsNotNone(tr)
            self.assertEqual(tr["run_id"], run_data["run_id"])
            self.assertEqual(tr["revision"], 1)
            self.assertEqual(tr["outcome"], "passed")
            self.assertIs(tr["stale_for_current_revision"], False)
            self.assertTrue(any(c["name"] == "execution_completed" for c in tr["checks"]))
            self.assertNotIn(secret_token, tr["output_preview"])
            self.assertNotIn("supersecrettoken987654", tr["output_preview"])
            self.assertIn("[REDACTED]", tr["output_preview"])

            # 3. Patch draft to rev 2 -> reopened draft marks previous test_result stale.
            patched = await client.patch(
                f"{BASE}/agent-drafts/{draft_id}",
                json={"expected_revision": 1, "name": "Evidence Persistence Bot v2"},
                headers=headers,
            )
            self.assertEqual(patched.status_code, 200, patched.text)
            patched_draft = patched.json()["data"]
            self.assertEqual(patched_draft["revision"], 2)
            self.assertEqual(patched_draft["test_status"], "stale")
            self.assertEqual(patched_draft["test_result"]["revision"], 1)
            self.assertIs(patched_draft["test_result"]["stale_for_current_revision"], True)

            reopened_v2 = await client.get(f"{BASE}/agent-drafts/{draft_id}", headers=headers)
            self.assertEqual(reopened_v2.status_code, 200, reopened_v2.text)
            d2 = reopened_v2.json()["data"]
            self.assertEqual(d2["test_status"], "stale")
            self.assertEqual(d2["test_result"]["revision"], 1)
            self.assertIs(d2["test_result"]["stale_for_current_revision"], True)

            # 4. Failed test on rev 2 persists failed checks and replaces stale rev-1 pass on reopen.
            self.model_transport.next_error = LLMRouterAPIError(
                "Router failed during test", code="provider_runtime_unavailable", status=503
            )
            failed_test = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/test",
                json={
                    "expected_revision": 2,
                    "input": "Trigger failure",
                    "idempotency_key": "reopen-evidence-fail-2",
                },
                headers=headers,
            )
            self.assertEqual(failed_test.status_code, 200, failed_test.text)
            failed_run = failed_test.json()["data"]
            self.assertEqual(failed_run["status"], "failed")
            self.assertEqual(failed_run["outcome"], "failed")
            self.assertTrue(
                any(
                    c["name"] == "execution_completed" and c["status"] == "failed"
                    for c in failed_run["checks"]
                )
            )
            reopened_fail = await client.get(f"{BASE}/agent-drafts/{draft_id}", headers=headers)
            self.assertEqual(reopened_fail.status_code, 200, reopened_fail.text)
            df = reopened_fail.json()["data"]
            self.assertEqual(df["test_status"], "failed")
            self.assertEqual(df["test_result"]["run_id"], failed_run["run_id"])
            self.assertEqual(df["test_result"]["revision"], 2)
            self.assertEqual(df["test_result"]["outcome"], "failed")
            self.assertIs(df["test_result"]["stale_for_current_revision"], False)
            self.assertTrue(
                any(
                    c["name"] == "execution_completed" and c["status"] == "failed"
                    for c in df["test_result"]["checks"]
                )
            )

    async def test_contract01_activated_draft_excluded_and_deleted_profile_replay_never_ghosts_or_recreates(
        self,
    ) -> None:
        headers = self.trusted_headers("user:c01-del")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Contract01 Lifecycle Bot",
                    "description": "Verify exclusion and deleted replay safety",
                    "idempotency_key": "c01-build-1",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]

            activated = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-act-1"},
                headers=headers,
            )
            self.assertEqual(activated.status_code, 200, activated.text)
            agent_id = activated.json()["data"]["agent_id"]

            # Activated draft must be excluded from list, get, and patch.
            listed = await client.get(f"{BASE}/agent-drafts", headers=headers)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertNotIn(
                draft_id, [item["draft_id"] for item in listed.json()["data"]["items"]]
            )

            fetched = await client.get(f"{BASE}/agent-drafts/{draft_id}", headers=headers)
            self.assertEqual(fetched.status_code, 404, fetched.text)

            patched = await client.patch(
                f"{BASE}/agent-drafts/{draft_id}",
                json={"expected_revision": 1, "name": "Should Not Edit"},
                headers=headers,
            )
            self.assertEqual(patched.status_code, 409, patched.text)
            self.assertEqual(patched.json()["error"]["code"], "draft_not_editable")

            # Live replay with same key and fresh key still succeeds idempotently.
            live_replay = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-act-live-fresh"},
                headers=headers,
            )
            self.assertEqual(live_replay.status_code, 200, live_replay.text)
            self.assertTrue(live_replay.json()["data"]["already_activated"])

            # Delete the activated profile.
            deleted = await client.delete(
                f"{BASE}/agents/{agent_id}/delete",
                headers={**headers, "If-Match": '"1"'},
            )
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertFalse((self.profiles / agent_id).exists())

            # Replay with SAME key or FRESH key after deletion MUST NOT return 200
            # and MUST NOT recreate the deleted profile.
            for key in ("c01-act-1", "c01-act-post-delete-fresh"):
                replay_after_del = await client.post(
                    f"{BASE}/agent-drafts/{draft_id}/activate",
                    json={"expected_revision": 1, "idempotency_key": key},
                    headers=headers,
                )
                self.assertEqual(replay_after_del.status_code, 409, replay_after_del.text)
                self.assertEqual(
                    replay_after_del.json()["error"]["code"], "activated_agent_deleted"
                )
                self.assertFalse((self.profiles / agent_id).exists())

            # Contrast: an interrupted activation (missing activation_completed_at)
            # still recovers cleanly with a fresh key.
            created2 = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Contract01 Interrupted Bot",
                    "description": "Verify interrupted activation still recovers",
                    "idempotency_key": "c01-build-2",
                },
                headers=headers,
            )
            self.assertEqual(created2.status_code, 201, created2.text)
            draft2_id = created2.json()["data"]["draft_id"]

            act2 = await client.post(
                f"{BASE}/agent-drafts/{draft2_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-act-2"},
                headers=headers,
            )
            self.assertEqual(act2.status_code, 200, act2.text)
            agent2_id = act2.json()["data"]["agent_id"]

            owner_profile = self.service._blueprint_owner_profile("big-brother")
            stored_bp2 = self.service.repository.get_agent_blueprint(owner_profile, draft2_id)
            interrupted_state = dict(stored_bp2.get("draft_state") or {})
            interrupted_state.pop("activation_completed_at", None)
            self.service.repository.update_agent_blueprint(
                owner_profile,
                draft2_id,
                1,
                {**stored_bp2, "status": "activating", "draft_state": interrupted_state},
                expected_record=stored_bp2,
            )
            recovered = await client.post(
                f"{BASE}/agent-drafts/{draft2_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-act-2-fresh-recover"},
                headers=headers,
            )
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.json()["data"]["agent_id"], agent2_id)
            self.assertTrue((self.profiles / agent2_id / "agent.json").is_file())

    async def test_contract01_redacts_json_quoted_and_escaped_secrets_before_persistence(self):
        from xnobrain.services.agent_blueprints import _redact_test_evidence_text

        samples = (
            (
                '{"password": "json_secret_123", "access_token": "tok_json_987", "client_secret": "has space secret"}',
                ("json_secret_123", "tok_json_987", "has space secret"),
            ),
            (
                "{'password': 'single_pw_123', 'refresh_token': 'ref space secret'}",
                ("single_pw_123", "ref space secret"),
            ),
            (
                r'body="{\"password\":\"escaped_pw_999\",\"access_token\":\"escaped_tok_888\",\"api_key\":\"key with spaces\"}"',
                ("escaped_pw_999", "escaped_tok_888", "key with spaces"),
            ),
            (
                r'{"password": "my \"quoted\" secret 42", "secret_key": "sk_internal_xyz"}',
                (r"my \"quoted\" secret 42", "sk_internal_xyz"),
            ),
        )
        for raw, secrets in samples:
            redacted = _redact_test_evidence_text(raw)
            for secret in secrets:
                self.assertNotIn(secret, redacted)
            self.assertIn("[REDACTED]", redacted)
            self.assertEqual(_redact_test_evidence_text(redacted), redacted)

        headers = self.trusted_headers("user:alice")
        leaked_output = (
            '{"password": "runtime_pw_secret_42", "access_token": "runtime_tok_secret_99"} '
            r'raw="{\"password\":\"escaped_rt_pw_77\",\"access_token\":\"escaped_rt_tok_88\"}"'
        )
        self.model_transport.test_response_text = leaked_output
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Redaction Bot",
                    "description": "Verify JSON secret redaction before persistence",
                    "idempotency_key": "c01-redact-build",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]

            tested = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/test",
                json={
                    "expected_revision": 1,
                    "input": "check credentials",
                    "idempotency_key": "c01-redact-test",
                },
                headers=headers,
            )
            self.assertEqual(tested.status_code, 200, tested.text)
            run_id = tested.json()["data"]["run_id"]

            # Persisted test run JSON on disk must already be redacted.
            owner_profile = self.service._blueprint_owner_profile("big-brother")
            persisted_run = json.dumps(
                self.service.repository.get_agent_test_run(owner_profile, run_id)
            )
            persisted_draft = json.dumps(
                self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            )
            projected_draft = (
                await client.get(f"{BASE}/agent-drafts/{draft_id}", headers=headers)
            ).text
            for surface_name, text in (
                ("persisted_run", persisted_run),
                ("persisted_draft", persisted_draft),
                ("projected_run", tested.text),
                ("projected_draft", projected_draft),
            ):
                for secret in (
                    "runtime_pw_secret_42",
                    "runtime_tok_secret_99",
                    "escaped_rt_pw_77",
                    "escaped_rt_tok_88",
                ):
                    self.assertNotIn(secret, text, f"{surface_name} leaked {secret}")
                self.assertIn("[REDACTED]", text, f"{surface_name} missing [REDACTED]")

    async def test_contract01_nested_json_escaped_quotes_and_step_tool_evidence_redaction(self):
        from xnobrain.services.agent_blueprints import _redact_test_evidence_text

        double_encoded = json.dumps(
            json.dumps(
                {
                    "password": 'prefix "quoted" secret_suffix_99',
                    "client_secret": 'lead "inner" trail\\',
                    "note": "keep_me_visible",
                }
            )
        )
        triple_encoded = json.dumps(
            json.dumps(
                json.dumps(
                    {
                        "password": 'deep "triple" tail_77',
                        "ok": True,
                    }
                )
            )
        )
        truncated_double = r'{"body": "{\"password\": \"cut_off_secret_55"}'
        nested_cases = (
            (
                json.dumps('{"password" \r:\n\t "prefix \\"inner\\" tail_77"}'),
                ("prefix", "inner", "tail_77"),
            ),
            (r"fetch password=abc12 password=abcdef\ghi789", ("abc12", "abcdef", "ghi789")),
            (
                double_encoded,
                ("prefix", "quoted", "secret_suffix_99", "lead", "inner", "trail"),
            ),
            (
                triple_encoded,
                ("deep", "triple", "tail_77"),
            ),
            (
                truncated_double,
                ("cut_off_secret_55",),
            ),
            (
                'curl -H "Authorization: Basic dXNlcjpzZWNyZXQ5OTg4" https://alice:urlpass7766@api.example.com',
                ("dXNlcjpzZWNyZXQ5OTg4", "urlpass7766"),
            ),
        )
        for raw, secrets in nested_cases:
            redacted = _redact_test_evidence_text(raw)
            for secret in secrets:
                self.assertNotIn(secret, redacted, f"leaked {secret!r} in {redacted!r}")
            self.assertIn("[REDACTED]", redacted)
            self.assertEqual(_redact_test_evidence_text(redacted), redacted)

        # Double-encoded JSON remains valid JSON after redaction and preserves non-secret fields.
        redacted_double = _redact_test_evidence_text(double_encoded)
        decoded_double = json.loads(json.loads(redacted_double))
        self.assertEqual(decoded_double["password"], "[REDACTED]")
        self.assertEqual(decoded_double["client_secret"], "[REDACTED]")
        self.assertEqual(decoded_double["note"], "keep_me_visible")

        # Ordinary tool names are preserved intact.
        for tool_name in (
            "workspace_read",
            "email_send",
            "admin_secret",
            "permission:admin_secret",
            "write_guard:email_send",
            "password_checker",
        ):
            self.assertEqual(_redact_test_evidence_text(tool_name), tool_name)

        headers = self.trusted_headers("user:alice")
        leaked_step_tool = (
            r'fetch {"password":"step_pw \"quoted\" suffix_leak_88"} '
            r"password=abc12 password=abcdef\ghi789 "
            "Bearer step_bearer_token_998877 sk-live-steptoken123456"
        )
        double_leaked_output = json.dumps(
            {
                "payload": json.dumps(
                    {"password": 'out "quoted" suffix_leak_44'}, separators=(",", ":\n\t")
                )
            }
        )
        self.model_transport.test_response_text = double_leaked_output

        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Tool Evidence Redaction Bot",
                    "description": "Verify step tool and nested JSON redaction across all evidence",
                    "idempotency_key": "c01-tool-redact-build",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]

            patched = await client.patch(
                f"{BASE}/agent-drafts/{draft_id}",
                json={
                    "expected_revision": 1,
                    "steps": [
                        {
                            "id": "step-ordinary-1",
                            "title": "Read workspace",
                            "description": "Use ordinary read tool",
                            "tool": "workspace_read",
                        },
                        {
                            "id": "step-ordinary-2",
                            "title": "Send email",
                            "description": "Use ordinary write tool",
                            "tool": "email_send",
                        },
                        {
                            "id": "step-ordinary-3",
                            "title": "Admin secret tool",
                            "description": "Ordinary tool name containing secret word",
                            "tool": "admin_secret",
                        },
                        {
                            "id": "step-leaked-tool",
                            "title": "Credentialed tool text",
                            "description": "Arbitrary step tool text carrying credentials",
                            "tool": leaked_step_tool,
                        },
                    ],
                },
                headers=headers,
            )
            self.assertEqual(patched.status_code, 200, patched.text)

            tested = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/test",
                json={
                    "expected_revision": 2,
                    "input": "run checks",
                    "idempotency_key": "c01-tool-redact-test",
                },
                headers=headers,
            )
            self.assertEqual(tested.status_code, 200, tested.text)
            run_data = tested.json()["data"]
            run_id = run_data["run_id"]

            op_resp = await client.get(
                f"{BASE}/agent-blueprints/operations/{run_id}", headers=headers
            )
            self.assertEqual(op_resp.status_code, 200, op_resp.text)
            run_resp = await client.get(f"{BASE}/agent-test-runs/{run_id}", headers=headers)
            self.assertEqual(run_resp.status_code, 200, run_resp.text)
            draft_resp = await client.get(f"{BASE}/agent-drafts/{draft_id}", headers=headers)
            self.assertEqual(draft_resp.status_code, 200, draft_resp.text)

            owner_profile = self.service._blueprint_owner_profile("big-brother")
            persisted_run = self.service.repository.get_agent_test_run(owner_profile, run_id)
            persisted_draft = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            persisted_test_result = (persisted_draft.get("draft_state") or {}).get(
                "latest_test_result"
            )
            self.assertIsInstance(persisted_test_result, dict)

            leaked_secrets = (
                "step_pw",
                "abc12",
                "ghi789",
                "suffix_leak_88",
                "step_bearer_token_998877",
                "sk-live-steptoken123456",
                "suffix_leak_44",
            )
            surfaces = (
                ("persisted_run", json.dumps(persisted_run)),
                ("persisted_draft_test_result", json.dumps(persisted_test_result)),
                ("projected_test_post", tested.text),
                ("projected_test_get", run_resp.text),
                ("projected_operation", op_resp.text),
                (
                    "projected_draft_test_result",
                    json.dumps(draft_resp.json()["data"]["test_result"]),
                ),
            )
            for surface_name, serialized in surfaces:
                for secret in leaked_secrets:
                    self.assertNotIn(secret, serialized, f"{surface_name} leaked {secret}")
                self.assertIn("[REDACTED]", serialized, f"{surface_name} missing [REDACTED]")

            # Ordinary tool names must be preserved in blocked_tools and checks.
            for container in (
                persisted_run,
                persisted_test_result,
                run_data,
                op_resp.json()["data"]["result"],
                draft_resp.json()["data"]["test_result"],
            ):
                self.assertIn("email_send", container["blocked_tools"])
                self.assertIn("admin_secret", container["blocked_tools"])
                check_names = [c["name"] for c in container["checks"]]
                check_tools = [c["tool"] for c in container["checks"] if c.get("tool")]
                self.assertIn("permission:admin_secret", check_names)
                self.assertIn("admin_secret", check_tools)
                self.assertIn("email_send", check_tools)

    async def test_contract01_activation_replay_never_modifies_same_id_replacement_profile(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Original Activated Bot",
                    "description": "Must never overwrite a same-ID replacement profile",
                    "idempotency_key": "c01-repl-build",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]

            act = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-repl-act-1"},
                headers=headers,
            )
            self.assertEqual(act.status_code, 200, act.text)
            act_data = act.json()["data"]
            agent_id = act_data["agent_id"]
            orig_instance_id = act_data.get("profile_instance_id")
            self.assertTrue(orig_instance_id)

            # GET /agents must expose provenance fields for Control verification.
            listed = await client.get(f"{BASE}/agents", headers=headers)
            self.assertEqual(listed.status_code, 200, listed.text)
            listed_agent = next(
                (item for item in listed.json()["data"] if item.get("id") == agent_id),
                None,
            )
            self.assertIsNotNone(listed_agent)
            self.assertEqual(listed_agent["profile_instance_id"], orig_instance_id)
            self.assertEqual(listed_agent["source_draft_id"], draft_id)
            self.assertEqual(listed_agent["source_draft_revision"], 1)

            # Delete original activated profile and create a replacement profile with the SAME ID.
            deleted = await client.delete(
                f"{BASE}/agents/{agent_id}/delete",
                headers={**headers, "If-Match": '"1"'},
            )
            self.assertEqual(deleted.status_code, 200, deleted.text)

            repl_profile = self.profiles / agent_id
            (repl_profile / "workspace").mkdir(parents=True, exist_ok=True)
            repl_meta = {
                "name": agent_id,
                "profile_name": agent_id,
                "display_name": "Manual Replacement Profile",
                "status": "active",
                "paused": False,
                "revision": 1,
                "profile_instance_id": "replacement-instance-999",
            }
            repl_cfg = {"xnobrain": {"lifecycle": "active", "paused": False, "custom": "keep"}}
            (repl_profile / "agent.json").write_text(json.dumps(repl_meta), encoding="utf-8")
            (repl_profile / "config.yaml").write_text(yaml.safe_dump(repl_cfg), encoding="utf-8")
            (repl_profile / "workspace" / "AGENTS.md").write_text(
                "REPLACEMENT INSTRUCTIONS DO NOT OVERWRITE", encoding="utf-8"
            )
            meta_before = (repl_profile / "agent.json").read_text(encoding="utf-8")
            cfg_before = (repl_profile / "config.yaml").read_text(encoding="utf-8")
            agents_md_before = (repl_profile / "workspace" / "AGENTS.md").read_text(
                encoding="utf-8"
            )

            # 1. Replay after completed activation MUST return 409 activated_agent_deleted
            # and leave the replacement profile untouched.
            for key in ("c01-repl-act-1", "c01-repl-act-fresh"):
                replay = await client.post(
                    f"{BASE}/agent-drafts/{draft_id}/activate",
                    json={"expected_revision": 1, "idempotency_key": key},
                    headers=headers,
                )
                self.assertEqual(replay.status_code, 409, replay.text)
                self.assertEqual(replay.json()["error"]["code"], "activated_agent_deleted")
                self.assertEqual(
                    (repl_profile / "agent.json").read_text(encoding="utf-8"), meta_before
                )
                self.assertEqual(
                    (repl_profile / "config.yaml").read_text(encoding="utf-8"), cfg_before
                )
                self.assertEqual(
                    (repl_profile / "workspace" / "AGENTS.md").read_text(encoding="utf-8"),
                    agents_md_before,
                )
                self.assertFalse((repl_profile / "workspace" / "steps.json").exists())

            # 2. Even if draft_state lost activation_completed_at (incomplete state),
            # a same-ID replacement profile MUST NOT be repaired/overwritten.
            owner_profile = self.service._blueprint_owner_profile("big-brother")
            stored_bp = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            stripped_state = dict(stored_bp.get("draft_state") or {})
            stripped_state.pop("activation_completed_at", None)
            self.service.repository.update_agent_blueprint(
                owner_profile,
                draft_id,
                1,
                {**stored_bp, "status": "active", "draft_state": stripped_state},
                expected_record=stored_bp,
            )
            replay_incomplete = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-repl-act-incomplete"},
                headers=headers,
            )
            self.assertEqual(replay_incomplete.status_code, 409, replay_incomplete.text)
            self.assertEqual(replay_incomplete.json()["error"]["code"], "activated_agent_deleted")
            self.assertEqual((repl_profile / "agent.json").read_text(encoding="utf-8"), meta_before)
            self.assertEqual((repl_profile / "config.yaml").read_text(encoding="utf-8"), cfg_before)
            self.assertFalse((repl_profile / "workspace" / "steps.json").exists())

    async def test_contract01_genuine_interrupted_activation_rejects_same_source_different_instance(
        self,
    ):
        import shutil

        headers = self.trusted_headers("user:alice")
        owner_profile = self.service._blueprint_owner_profile("big-brother")
        async with self.client() as client:
            # 1. Real crash after activate_agent_blueprint, before snapshot/completion timestamp.
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Crash Boundary Bot A",
                    "description": "Reject same-source different-instance replacement after real crash",
                    "idempotency_key": "c01-crash-a-build",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]
            target_profile_id = created.json()["data"]["target_profile_id"]

            with patch.object(
                self.service.repository,
                "write_agent_snapshot",
                side_effect=RuntimeError("simulated crash before snapshot"),
            ):
                with self.assertRaises(RuntimeError):
                    await client.post(
                        f"{BASE}/agent-drafts/{draft_id}/activate",
                        json={"expected_revision": 1, "idempotency_key": "c01-crash-a-act-1"},
                        headers=headers,
                    )

            stored_bp = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            draft_state = stored_bp.get("draft_state") or {}
            self.assertEqual(stored_bp.get("status"), "active")
            self.assertIsNone(draft_state.get("activation_completed_at"))
            reserved_instance_id = draft_state.get("activated_profile_instance_id")
            self.assertTrue(reserved_instance_id)

            orig_profile = self.profiles / target_profile_id
            orig_meta = json.loads((orig_profile / "agent.json").read_text(encoding="utf-8"))
            self.assertEqual(orig_meta.get("profile_instance_id"), reserved_instance_id)

            # Delete original profile and place a replacement with the SAME blueprint/source IDs
            # and revision, but a DIFFERENT profile_instance_id.
            shutil.rmtree(orig_profile)
            (orig_profile / "workspace").mkdir(parents=True, exist_ok=True)
            repl_meta = {
                "name": target_profile_id,
                "profile_name": target_profile_id,
                "display_name": "Replacement Retaining Same Source",
                "status": "draft",
                "paused": True,
                "revision": 1,
                "blueprint_id": draft_id,
                "blueprint_revision": 1,
                "source_draft_id": draft_id,
                "source_draft_revision": 1,
                "profile_instance_id": "replacement-same-source-instance-001",
            }
            repl_cfg = {"xnobrain": {"lifecycle": "draft", "paused": True, "custom": "preserve-me"}}
            (orig_profile / "agent.json").write_text(json.dumps(repl_meta), encoding="utf-8")
            (orig_profile / "config.yaml").write_text(yaml.safe_dump(repl_cfg), encoding="utf-8")
            (orig_profile / "workspace" / "AGENTS.md").write_text(
                "REPLACEMENT SAME SOURCE DO NOT OVERWRITE", encoding="utf-8"
            )
            meta_before = (orig_profile / "agent.json").read_text(encoding="utf-8")
            cfg_before = (orig_profile / "config.yaml").read_text(encoding="utf-8")
            agents_md_before = (orig_profile / "workspace" / "AGENTS.md").read_text(
                encoding="utf-8"
            )

            for key in ("c01-crash-a-act-1", "c01-crash-a-act-retry-fresh"):
                replay = await client.post(
                    f"{BASE}/agent-drafts/{draft_id}/activate",
                    json={"expected_revision": 1, "idempotency_key": key},
                    headers=headers,
                )
                self.assertEqual(replay.status_code, 409, replay.text)
                self.assertEqual(replay.json()["error"]["code"], "activated_agent_deleted")
                self.assertEqual(
                    (orig_profile / "agent.json").read_text(encoding="utf-8"), meta_before
                )
                self.assertEqual(
                    (orig_profile / "config.yaml").read_text(encoding="utf-8"), cfg_before
                )
                self.assertEqual(
                    (orig_profile / "workspace" / "AGENTS.md").read_text(encoding="utf-8"),
                    agents_md_before,
                )
                self.assertFalse((orig_profile / "workspace" / "steps.json").exists())

            # 2. Real crash right after scaffolding, before activate_agent_blueprint runs.
            created2 = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Crash Boundary Bot B",
                    "description": "Reject same-source different-instance replacement after scaffold crash",
                    "idempotency_key": "c01-crash-b-build",
                },
                headers=headers,
            )
            self.assertEqual(created2.status_code, 201, created2.text)
            draft2_id = created2.json()["data"]["draft_id"]
            target2_id = created2.json()["data"]["target_profile_id"]

            with patch.object(
                self.service,
                "activate_agent_blueprint",
                side_effect=RuntimeError("simulated crash after scaffold"),
            ):
                with self.assertRaises(RuntimeError):
                    await client.post(
                        f"{BASE}/agent-drafts/{draft2_id}/activate",
                        json={"expected_revision": 1, "idempotency_key": "c01-crash-b-act-1"},
                        headers=headers,
                    )

            stored_bp2 = self.service.repository.get_agent_blueprint(owner_profile, draft2_id)
            draft_state2 = stored_bp2.get("draft_state") or {}
            self.assertEqual(stored_bp2.get("status"), "scaffolded")
            self.assertIsNone(draft_state2.get("activation_completed_at"))
            reserved_instance_id2 = draft_state2.get("activated_profile_instance_id")
            self.assertTrue(reserved_instance_id2)

            scaffold_profile = self.profiles / target2_id
            scaffold_meta = json.loads(
                (scaffold_profile / "agent.json").read_text(encoding="utf-8")
            )
            self.assertEqual(scaffold_meta.get("profile_instance_id"), reserved_instance_id2)

            # Replace only profile_instance_id while keeping identical blueprint_id,
            # blueprint_revision, and all generated files.
            scaffold_meta["profile_instance_id"] = "replacement-same-source-scaffold-002"
            (scaffold_profile / "agent.json").write_text(
                json.dumps(scaffold_meta), encoding="utf-8"
            )
            scaffold_meta_before = (scaffold_profile / "agent.json").read_text(encoding="utf-8")
            scaffold_cfg_before = (scaffold_profile / "config.yaml").read_text(encoding="utf-8")

            replay2 = await client.post(
                f"{BASE}/agent-drafts/{draft2_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-crash-b-act-retry"},
                headers=headers,
            )
            self.assertEqual(replay2.status_code, 409, replay2.text)
            self.assertEqual(replay2.json()["error"]["code"], "activated_agent_deleted")
            self.assertEqual(
                (scaffold_profile / "agent.json").read_text(encoding="utf-8"),
                scaffold_meta_before,
            )
            self.assertEqual(
                (scaffold_profile / "config.yaml").read_text(encoding="utf-8"),
                scaffold_cfg_before,
            )

    async def test_first_retry_recovers_interrupted_scaffold_before_rename(self):
        headers = self.trusted_headers("user:alice")
        async with self.client() as client:
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Pre Rename Bot",
                    "description": "Recover interrupted staging",
                    "idempotency_key": "pre-rename-build",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]
            url = f"{BASE}/agent-drafts/{draft_id}/activate"
            # Fail before staging starts, outside the ordinary rollback handler.
            with patch(
                "xnobrain.services.agent_blueprints.tempfile.mkdtemp",
                side_effect=RuntimeError("interrupted staging"),
            ):
                with self.assertRaisesRegex(RuntimeError, "interrupted staging"):
                    await client.post(
                        url,
                        json={"expected_revision": 1, "idempotency_key": "pre-rename-first"},
                        headers=headers,
                    )
            owner = self.service._blueprint_owner_profile("big-brother")
            saved = self.service.repository.get_agent_blueprint(owner, draft_id)
            self.assertEqual(saved["status"], "scaffolding")
            recovered = await client.post(
                url,
                json={"expected_revision": 1, "idempotency_key": "pre-rename-retry"},
                headers=headers,
            )
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(
                recovered.json()["data"]["profile_instance_id"],
                saved["draft_state"]["activated_profile_instance_id"],
            )

    async def test_contract01_genuine_interrupted_activation_recovers_original_instance(self):
        headers = self.trusted_headers("user:alice")
        owner_profile = self.service._blueprint_owner_profile("big-brother")
        async with self.client() as client:
            # 1. Legitimate recovery after crash before snapshot/completion timestamp.
            created = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Crash Recovery Bot A",
                    "description": "Recover original profile instance after real crash",
                    "idempotency_key": "c01-recover-a-build",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 201, created.text)
            draft_id = created.json()["data"]["draft_id"]
            target_profile_id = created.json()["data"]["target_profile_id"]

            with patch.object(
                self.service.repository,
                "write_agent_snapshot",
                side_effect=RuntimeError("simulated crash before snapshot"),
            ):
                with self.assertRaises(RuntimeError):
                    await client.post(
                        f"{BASE}/agent-drafts/{draft_id}/activate",
                        json={"expected_revision": 1, "idempotency_key": "c01-recover-a-act-1"},
                        headers=headers,
                    )

            stored_bp = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            reserved_id = (stored_bp.get("draft_state") or {}).get("activated_profile_instance_id")
            self.assertTrue(reserved_id)
            self.assertIsNone((stored_bp.get("draft_state") or {}).get("activation_completed_at"))

            recovered = await client.post(
                f"{BASE}/agent-drafts/{draft_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-recover-a-act-retry"},
                headers=headers,
            )
            self.assertEqual(recovered.status_code, 200, recovered.text)
            rec_data = recovered.json()["data"]
            self.assertEqual(rec_data["agent_id"], target_profile_id)
            self.assertEqual(rec_data["profile_instance_id"], reserved_id)

            final_bp = self.service.repository.get_agent_blueprint(owner_profile, draft_id)
            self.assertTrue((final_bp.get("draft_state") or {}).get("activation_completed_at"))
            self.assertEqual(
                (final_bp.get("draft_state") or {}).get("activated_profile_instance_id"),
                reserved_id,
            )

            # 2. Legitimate recovery after crash right after scaffolding.
            created2 = await client.post(
                f"{BASE}/agent-drafts",
                json={
                    "name": "Crash Recovery Bot B",
                    "description": "Recover original scaffolded profile instance after real crash",
                    "idempotency_key": "c01-recover-b-build",
                },
                headers=headers,
            )
            self.assertEqual(created2.status_code, 201, created2.text)
            draft2_id = created2.json()["data"]["draft_id"]
            target2_id = created2.json()["data"]["target_profile_id"]

            with patch.object(
                self.service,
                "activate_agent_blueprint",
                side_effect=RuntimeError("simulated crash after scaffold"),
            ):
                with self.assertRaises(RuntimeError):
                    await client.post(
                        f"{BASE}/agent-drafts/{draft2_id}/activate",
                        json={"expected_revision": 1, "idempotency_key": "c01-recover-b-act-1"},
                        headers=headers,
                    )

            stored_bp2 = self.service.repository.get_agent_blueprint(owner_profile, draft2_id)
            reserved_id2 = (stored_bp2.get("draft_state") or {}).get(
                "activated_profile_instance_id"
            )
            self.assertTrue(reserved_id2)
            self.assertEqual(stored_bp2.get("status"), "scaffolded")

            recovered2 = await client.post(
                f"{BASE}/agent-drafts/{draft2_id}/activate",
                json={"expected_revision": 1, "idempotency_key": "c01-recover-b-act-retry"},
                headers=headers,
            )
            self.assertEqual(recovered2.status_code, 200, recovered2.text)
            rec_data2 = recovered2.json()["data"]
            self.assertEqual(rec_data2["agent_id"], target2_id)
            self.assertEqual(rec_data2["profile_instance_id"], reserved_id2)


if __name__ == "__main__":
    unittest.main()
