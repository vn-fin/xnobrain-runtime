"""Private room dispatch, runner compatibility, and exact paid stage authority."""

import asyncio
import hashlib
import hmac
import io
import json
import os
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from xnobrain.integrations import organization_funding
from xnobrain.integrations.organization_team_executions import OrganizationTeamExecutionClient
from xnobrain.repositories.team_room_workspace import ROOM_TEXT_BYTES
from xnobrain.services.base import ServiceError
from xnobrain.services.organization_artifacts import OrganizationArtifactsServiceMixin
from xnobrain.services.organization_connector import OrganizationLink, runner_poll_request
from xnobrain.services.organization_room_workspace import LEASE_HEADER, request_room_workspace
from xnobrain.services.organization_team_executions import OrganizationTeamExecutions
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.tests.test_conversation_runs import sse
from xnobrain.tests.test_team_runs import _TeamRunBase

PRIVATE = "/xnobrain/api/runtime/v1/organization-team-executions/org_test"


def signed(method, path, payload=None):
    raw = json.dumps(payload).encode()
    digest = hashlib.sha256(raw).hexdigest()
    signature = hmac.new(
        b"room-control-test", f"{method}\n{path}\n{digest}".encode(), hashlib.sha256
    )
    return {
        "content": raw,
        "headers": {
            "Content-Type": "application/json",
            "X-XNOBrain-Team-Signature": signature.hexdigest(),
        },
    }


class OrganizationRoomDispatchTests(_TeamRunBase):
    async def asyncSetUp(self):
        self.room_environment = patch.dict(
            os.environ,
            {
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "room-control-test",
                "RUNTIME_CONTROL_URL": "http://control",
                "RUNTIME_ACCOUNTING_MODE": "router",
                "RUNTIME_WORKSPACE_ID": "",
                "FT_ENABLE_TEAM_ROOM_CONVERSATIONS": "true",
            },
        )
        self.room_environment.start()
        self.service = self.composition.service
        seed_skills = patch.object(self.service.agents, "_seed_bundled_skills")
        seed_skills.start()
        self.addCleanup(seed_skills.stop)
        self.service.analytics.require_execution_budget = AsyncMock()
        self.runner_calls = []
        self.agent_calls = []
        self.revoked = False
        self.service.agents.chat_stream = self.inference

    async def asyncTearDown(self):
        await self.service.organization_team_executions.shutdown()
        await self.service.conversation_runs.shutdown()
        self.room_environment.stop()

    def payload(self, marker="ORCHARD", target="worker_registration"):
        return {
            "team": {
                "name": "Shared name",
                "orchestrator_id": "big-brother",
                "coordinator_model": "cc/managed",
                "synthesis_model": "cc/managed",
                "members": [{"agent_id": "worker_registration", "role": "researcher"}],
            },
            "capability": "a" * 64,
            "coordinator_tokens": {"cc/managed": "xno-org-run.test-token"},
            "room": {
                "turn_id": "turn_a",
                "mode": "direct",
                "target_agent_id": target,
                "input": {"task": "Use the previously approved result"},
                "messages": [
                    {
                        "id": "prior",
                        "role": "agent",
                        "text": marker,
                        "agent_id": "worker_registration",
                        "created_at": "2026-11-01T00:00:00Z",
                        "artifact_ref": {"id": "fil_test", "version": "fver_old"},
                    }
                ],
                "pinned_message_ids": [],
                "reply_to_message_id": "prior",
                "artifact_ref": {"id": "fil_test", "version": "fver_old"},
            },
        }

    def member_led_payload(self):
        payload = self.payload(target="lead_registration")
        payload.pop("coordinator_tokens")
        payload["team"].update(
            orchestrator_id="lead_registration",
            synthesis_agent_id="final_registration",
            coordinator_model="lead/model",
            synthesis_model="final/model",
            coordinator_allowed_tools=["todo"],
            synthesis_allowed_tools=["file"],
            members=[
                {"agent_id": "lead_registration", "role": "lead"},
                {"agent_id": "worker_registration", "role": "researcher"},
                {"agent_id": "final_registration", "role": "writer"},
            ],
        )
        return payload

    async def inference(self, agent_id, body):
        self.agent_calls.append((agent_id, body["input"]))
        self.assertEqual(
            organization_funding.router_token_for(body["conversation_id"]), "xno-org-run.test-token"
        )
        self.assertTrue(body["_room_isolated"])
        yield sse({"event": "run.started", "run_id": body["run_id"]})
        yield sse(
            {"event": "run.completed", "run_id": body["run_id"], "output": "local room answer"}
        )

    async def await_result(self, client, path, payload):
        response = await client.post(path, **signed("POST", path, payload))
        self.assertEqual(response.status_code, 200, response.text)
        async with asyncio.timeout(150):
            while True:
                response = await client.request("GET", path, **signed("GET", path))
                self.assertEqual(response.status_code, 200, response.text)
                record = response.json()["data"]
                if record["status"] in {"completed", "failed", "cancelled"}:
                    return record
                await asyncio.sleep(0.03)

    async def test_direct_dispatch_idempotency_scope_and_no_product_runs(self):
        async def worker(agent_id, request, *, room_isolated, on_started):
            self.assertTrue(room_isolated)
            await on_started()
            self.runner_calls.append((agent_id, request["message"]))
            return {
                "response": "reviewed",
                "artifact_ref": {"id": "fil_out", "version": "fver_out"},
            }

        record = AsyncMock()
        with (
            patch.object(
                OrganizationTeamExecutionClient, "chat", new=AsyncMock(side_effect=worker)
            ),
            patch.object(OrganizationTeamExecutionClient, "record", new=record),
        ):
            async with self.client() as client:
                a = f"{PRIVATE}/team_a/execution_a"
                b = f"{PRIVATE}/team_b/execution_b"
                left, right = await asyncio.gather(
                    self.await_result(client, a, self.payload("ORCHARD")),
                    self.await_result(client, b, self.payload("DESERT")),
                )
                retry = await self.await_result(client, a, self.payload("ORCHARD"))
                self.assertEqual(retry, left)
                self.assertEqual(len(self.runner_calls), 2)
                self.assertEqual(self.agent_calls, [])
                self.assertEqual(self.service.repository.list_teams(), [])
                self.assertEqual(list(self.service.repository.team_runs_root.rglob("*.json")), [])
                for row in (left, right):
                    self.assertEqual(row["status"], "completed", row)
                    self.assertEqual(row["steps"], [])
                    self.assertNotIn("synthesis_agent_id", row)
                    self.assertEqual(
                        row["room_reply"],
                        {
                            "agent_id": "worker_registration",
                            "text": "reviewed",
                            "artifact_ref": {"id": "fil_out", "version": "fver_out"},
                        },
                    )
                    self.assertEqual(row["active_agent_ids"], [])
                for _, prompt in self.runner_calls:
                    self.assertNotEqual("ORCHARD" in prompt, "DESERT" in prompt)
                    self.assertIn("fver_old", prompt)
                for call in record.await_args_list:
                    rendered = json.dumps(call.args[0])
                    self.assertNotIn("ORCHARD", rendered)
                    self.assertNotIn("DESERT", rendered)
                    self.assertNotIn("xno-org-run", rendered)

    async def test_local_authorization_rechecked_before_inference(self):
        async def authorize(agent_id, *, stage):
            self.assertEqual(agent_id, "big-brother")
            self.assertEqual(stage, "direct")
            if self.revoked:
                raise ServiceError(
                    "Agent grant revoked", status=403, code="room_agent_not_runnable"
                )

        authorize = AsyncMock(side_effect=authorize)
        with (
            patch.object(OrganizationTeamExecutionClient, "authorize", new=authorize),
            patch.object(OrganizationTeamExecutionClient, "record", new=AsyncMock()),
        ):
            async with self.client() as client:
                payload = self.payload(target="big-brother")
                payload["room"].pop("artifact_ref")
                payload["room"].pop("reply_to_message_id")
                succeeded = await self.await_result(client, f"{PRIVATE}/team/execution_ok", payload)
                self.assertEqual(succeeded["room_reply"]["text"], "local room answer")
                self.revoked = True
                denied = await self.await_result(
                    client, f"{PRIVATE}/team/execution_revoked", payload
                )
                self.assertEqual(denied["status"], "failed", denied)
                self.assertEqual(denied["error"], "room_agent_not_runnable")
                self.assertNotIn("room_reply", denied)
                self.assertEqual(len(self.agent_calls), 1)
                self.assertEqual(authorize.await_count, 2)

    async def test_remote_greeting_and_workflow_use_the_actual_roles_without_native_funding(self):
        calls = {}
        active_agents = []
        polled = set()

        async def callback(_execution, method, endpoint, body=None):
            if endpoint == "/record":
                active_agents.append(deepcopy(body["active_agent_ids"]))
                return {}
            if method == "POST" and endpoint == "/workers":
                call_id = body["call_id"]
                calls[call_id] = body
                return {"id": call_id}
            self.assertEqual(method, "GET")
            call_id = endpoint.removeprefix("/workers/")
            call = calls[call_id]
            if call_id not in polled:
                polled.add(call_id)
                return {"status": "running", "steps": [{"status": "running"}]}
            step = {
                "status": "completed",
                "safe_summary": {"output": f"Completed by {call['agent_id']}"},
            }
            if call["stage"] == "synthesis":
                step["artifact_refs"] = [{"artifact_id": "fil_final", "version_id": "fver_final"}]
            return {"status": "completed", "steps": [step]}

        with (
            patch.object(OrganizationTeamExecutionClient, "request", new=callback),
            patch.object(self.service.agents, "list_skills") as list_skills,
        ):
            async with self.client() as client:
                direct = self.member_led_payload()
                direct["room"]["input"]["task"] = "Hi"
                direct["room"].pop("reply_to_message_id")
                direct["room"].pop("artifact_ref")
                greeting = await self.await_result(client, f"{PRIVATE}/team/greeting", direct)
                self.assertEqual(greeting["status"], "completed", greeting)
                self.assertEqual(greeting["room_reply"]["agent_id"], "lead_registration")
                self.assertEqual(greeting["steps"], [])
                payload = self.member_led_payload()
                payload["room"].update(mode="team")
                payload["room"].pop("target_agent_id")
                payload["team"]["workflow"] = [
                    {"id": "survey", "agent_id": "worker_registration", "task": "Survey the team"}
                ]
                result = await self.await_result(client, f"{PRIVATE}/team/workflow", payload)

        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["orchestrator_id"], "lead_registration")
        self.assertEqual(result["synthesis_agent_id"], "final_registration")
        self.assertEqual(result["steps"][0]["agent_id"], "worker_registration")
        self.assertEqual(
            result["room_reply"],
            {
                "agent_id": "final_registration",
                "text": "Completed by final_registration",
                "artifact_ref": {"id": "fil_final", "version": "fver_final"},
            },
        )
        self.assertEqual(
            [
                (
                    call["stage"],
                    call["agent_id"],
                    call["model"],
                    call["toolsets"],
                    call.get("step_id"),
                )
                for call in calls.values()
            ],
            [
                ("direct", "lead_registration", "lead/model", ["todo"], None),
                ("plan", "lead_registration", "lead/model", ["todo"], None),
                ("step", "worker_registration", None, [], "survey"),
                ("synthesis", "final_registration", "final/model", ["file"], None),
            ],
        )
        self.assertTrue(all(call["room_isolated"] for call in calls.values()))
        self.assertTrue(all("ORCHARD" in call["message"] for call in calls.values()))
        self.assertIn(["lead_registration"], active_agents)
        self.assertIn(["worker_registration"], active_agents)
        self.assertIn(["final_registration"], active_agents)
        self.assertEqual(active_agents[-1], [])
        self.assertEqual(self.agent_calls, [])
        list_skills.assert_not_called()
        self.service.analytics.require_execution_budget.assert_not_awaited()

    async def test_native_ordinary_member_uses_its_policy_and_funding(self):
        payload = self.member_led_payload()
        payload["team"]["members"].append(
            {"agent_id": "big-brother", "role": "reviewer", "allowed_tools": ["todo"]}
        )
        payload["room"].update(mode="team")
        payload["room"].pop("target_agent_id")
        payload["team"]["workflow"] = [
            {
                "id": "review",
                "agent_id": "big-brother",
                "model": "cc/native-step",
                "task": "Check the result",
            }
        ]
        payload["coordinator_tokens"] = {"cc/native-step": "xno-org-run.test-token"}
        room_calls = []

        async def inference(agent_id, body):
            room_calls.append((agent_id, body["model"], body["toolsets"]))
            async for event in self.inference(agent_id, body):
                yield event

        self.service.agents.chat_stream = inference
        with (
            patch.object(OrganizationTeamExecutionClient, "authorize", new=AsyncMock()) as auth,
            patch.object(
                OrganizationTeamExecutionClient,
                "chat",
                new=AsyncMock(return_value={"response": "remote room answer"}),
            ) as worker,
            patch.object(OrganizationTeamExecutionClient, "record", new=AsyncMock()),
        ):
            async with self.client() as client:
                result = await self.await_result(client, f"{PRIVATE}/team/native_step", payload)
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(result["synthesis_agent_id"], "final_registration")
                auth.assert_awaited_once_with("big-brother", stage="step", step_id="review")
                self.assertEqual(room_calls, [("big-brother", "cc/native-step", ["todo"])])
                self.assertEqual(
                    [call.args[0] for call in worker.await_args_list],
                    ["lead_registration", "final_registration"],
                )
                auth.reset_mock()
                worker.reset_mock()
                payload.pop("coordinator_tokens")
                denied = await self.await_result(client, f"{PRIVATE}/team/no_funding", payload)
                self.assertEqual(denied["error"], "room_funding_unavailable")
                auth.assert_not_awaited()
                worker.assert_not_awaited()
                self.assertEqual(len(room_calls), 1)

                payload["room"].update(
                    mode="direct", target_agent_id="big-brother", input={"task": "Hi Brain"}
                )
                payload["room"].pop("reply_to_message_id")
                payload["room"].pop("artifact_ref")
                payload["native_default_model"] = "cc/native-member"
                payload["coordinator_tokens"] = {"cc/native-member": "xno-org-run.test-token"}
                direct = await self.await_result(client, f"{PRIVATE}/team/native_member", payload)
                self.assertEqual(direct["status"], "completed", direct)
                self.assertEqual(direct["room_reply"]["agent_id"], "big-brother")
                auth.assert_awaited_once_with("big-brother", stage="direct")
                worker.assert_not_awaited()
                self.assertEqual(room_calls[-1], ("big-brother", "cc/native-member", ["todo"]))

    async def test_native_mention_and_ineligible_registered_roles_are_denied(self):
        path = f"{PRIVATE}/team/denied"
        async with self.client() as client:
            payload = self.member_led_payload()
            payload["room"]["target_agent_id"] = "big-brother"
            response = await client.post(path, **signed("POST", path, payload))
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json()["error"]["code"], "room_agent_not_runnable")

            for member in (None, {"agent_id": "foreign", "role": "lead", "enabled": False}):
                payload = self.member_led_payload()
                payload["team"]["orchestrator_id"] = "foreign"
                if member:
                    payload["team"]["members"].append(member)
                response = await client.post(path, **signed("POST", path, payload))
                self.assertEqual(response.status_code, 400, response.text)

            payload = self.member_led_payload()
            payload["team"]["synthesis_agent_id"] = "big-brother"
            payload["team"]["members"].append(
                {"agent_id": "big-brother", "role": "reviewer", "enabled": False}
            )
            response = await client.post(path, **signed("POST", path, payload))
            self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.agent_calls, [])
        self.assertFalse(self.service.organization_team_executions.executions)

    async def test_native_shared_workspace_is_lazy_versioned_and_rechecks_writes(self):
        contents = {"fver_1": b"original quote"}
        current = "fver_1"
        upload_data = b""
        calls = []
        transfer_methods = []

        def control(request):
            nonlocal current
            suffix = request.url.path.split("/agent-team-executions/", 1)[1].split("/", 1)[1]
            body = json.loads(request.content)
            calls.append(suffix)
            self.assertEqual(request.headers["Authorization"], f"Bearer {'a' * 64}")
            self.assertEqual(body["stage"], "direct")
            if suffix == "workspace/manifest":
                self.assertEqual(
                    body,
                    {"agent_id": "big-brother", "stage": "direct", "path": "", "limit": 100},
                )
                data = {
                    "can_write": True,
                    "entries": [
                        {
                            "path": "quote.txt",
                            "type": "file",
                            "can_write": True,
                            "artifact_id": "fil_quote",
                            "version_id": current,
                            "size_bytes": len(contents[current]),
                        },
                    ],
                }
            elif suffix == "workspace/read":
                version = body.get("version_id", current)
                self.assertEqual(body["agent_id"], "big-brother")
                name = body["path"]
                data = {
                    "artifact_id": "fil_quote",
                    "version_id": version,
                    "purpose": "input",
                    "name": name,
                    "digest": hashlib.sha256(contents[version]).hexdigest(),
                    "media_type": "text/plain",
                    "size_bytes": ROOM_TEXT_BYTES + 1
                    if name == "large.txt"
                    else len(contents[version]),
                    "transfer": {"method": "GET", "url": "http://synthetic.invalid/" + version},
                }
            elif suffix == "output-uploads":
                self.assertEqual(body["workspace_path"], "quote.txt")
                self.assertEqual(body["agent_id"], "big-brother")
                self.assertTrue(request.headers["idempotency-key"].endswith(":create"))
                if body["base_version_id"] != current:
                    return httpx.Response(409, json={"success": False})
                self.assertEqual(body["sha256"], hashlib.sha256(b"edited quote").hexdigest())
                data = {
                    "upload_id": "upl_edit",
                    "file": {"id": "fil_quote"},
                    "version": {"id": "fver_2"},
                    "transfer": {"method": "PUT", "url": "http://synthetic.invalid/put"},
                }
            else:
                self.assertEqual(suffix, "output-uploads/upl_edit/complete")
                self.assertTrue(request.headers["idempotency-key"].endswith(":complete"))
                self.assertEqual(upload_data, b"edited quote")
                contents["fver_2"] = upload_data
                current = "fver_2"
                data = {"artifact_id": "fil_quote", "version_id": current, "purpose": "output"}
            return httpx.Response(200, json={"success": True, "data": data})

        def storage(transfer, *, data=None):
            nonlocal upload_data
            transfer_methods.append(transfer["method"])
            if transfer["method"] == "PUT":
                upload_data = data
                response = io.BytesIO()
                response.status = 200
                return response
            return io.BytesIO(contents[transfer["url"].rsplit("/", 1)[1]])

        async def inference(agent_id, body):
            operation = body["_room_workspace_operation"]
            task = body["input"].split("Current room request:\n", 1)[1]
            output = "no files requested"
            yield sse({"event": "run.started", "run_id": body["run_id"]})
            if task.startswith("Edit workspace quote"):
                listing = await operation("list_files", {"path": ""})
                self.assertEqual(listing["entries"][0]["name"], "quote.txt")
                self.assertNotIn("version_id", listing["entries"][0])
                old = await operation("read_file", {"path": "quote.txt"})
                self.assertEqual(old["content"], "1|original quote\n")
                await operation("write_file", {"path": "quote.txt", "content": "edited quote"})
                output = "edited in Room"
            if task.startswith("Read workspace quote"):
                with self.assertRaises(ServiceError) as oversized:
                    await operation("read_file", {"path": "large.txt"})
                self.assertEqual(oversized.exception.code, "workspace_file_too_large")
                reply = await operation("read_file", {"path": "quote.txt"})
                output = reply["content"]
            if task.startswith("Try blind overwrite"):
                with self.assertRaises(ServiceError) as collision:
                    await operation(
                        "write_file", {"path": "quote.txt", "content": "unread overwrite"}
                    )
                self.assertEqual(collision.exception.code, "workspace_conflict")
                output = "conflict"  # No base version: the existing file is protected by CAS.
            yield sse({"event": "run.completed", "run_id": body["run_id"], "output": output})

        self.service.agents.chat_stream = inference
        async with httpx.AsyncClient(transport=httpx.MockTransport(control)) as http:

            async def request(execution, suffix, body, *, idempotency_key=None):
                return await request_room_workspace(
                    http,
                    execution.url,
                    execution.headers,
                    suffix,
                    body,
                    idempotency_key=idempotency_key,
                )

            with (
                patch.object(OrganizationTeamExecutionClient, "record", new=AsyncMock()),
                patch.object(OrganizationTeamExecutionClient, "authorize", new=AsyncMock()),
                patch.object(OrganizationTeamExecutionClient, "workspace_request", new=request),
                patch("xnobrain.services.organization_artifacts._open", side_effect=storage),
            ):
                async with self.client() as client:
                    payload = self.payload(target="big-brother")
                    payload["team"]["coordinator_allowed_tools"] = ["file"]
                    payload["room"] = {
                        "turn_id": "turn_a",
                        "mode": "direct",
                        "target_agent_id": "big-brother",
                        "messages": [],
                        "pinned_message_ids": [],
                        "workspace": True,
                    }

                    async def run(key, task):
                        payload["room"]["input"] = {"task": task}
                        return await self.await_result(client, f"{PRIVATE}/team/{key}", payload)

                    idle = await run("no_files", "Greet everyone")
                    self.assertEqual(idle["room_reply"]["text"], "no files requested")
                    self.assertEqual(calls, [])
                    edit = await run("editor", "Edit workspace quote")
                    self.assertEqual(
                        edit["room_reply"]["artifact_ref"], {"id": "fil_quote", "version": "fver_2"}
                    )
                    read = await run("reader", "Read workspace quote")
                    self.assertEqual(read["room_reply"]["text"], "1|edited quote\n")
                    collision = await run("conflict", "Try blind overwrite")
                    self.assertEqual(collision["room_reply"]["text"], "conflict")
                    self.assertNotIn("synthetic.invalid", json.dumps(edit))
        self.assertEqual(transfer_methods, ["GET", "PUT", "GET"])

    async def test_mixed_wire_context_and_disabled_runner_fail_before_execution(self):
        path = f"{PRIVATE}/team/execution"
        async with self.client() as client:
            duplicate = {**self.payload(), "input": {"task": "must never run"}}
            wrong_artifact = self.payload()
            wrong_artifact["room"]["artifact_ref"]["version"] = "fver_secret"
            oversized = self.payload("🧠" * 5_001)
            foreign_pin = self.payload()
            foreign_pin["room"]["pinned_message_ids"] = ["outside"]
            unrelated_room_context = {**self.payload(), "room_context": {}}
            for payload in (
                duplicate,
                wrong_artifact,
                oversized,
                foreign_pin,
                unrelated_room_context,
            ):
                response = await client.post(path, **signed("POST", path, payload))
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("a" * 64, response.text)
            with patch.dict(os.environ, {"FT_ENABLE_TEAM_ROOM_CONVERSATIONS": "bad-value"}):
                response = await client.post(path, **signed("POST", path, self.payload()))
                self.assertEqual(response.status_code, 503)
            self.assertFalse(self.service.organization_team_executions.executions)
            self.assertEqual(self.agent_calls, [])

    async def test_native_room_revision_uses_exact_bytes_and_publishes_confirmed_version(self):
        original = b"approved quote v1"
        latest = b"unrelated text from quote v2"
        revised = b"revised quote from v1"
        source_transfer = {"method": "GET", "url": "https://storage.invalid/exact-v1?secret=read"}
        upload_transfer = {"method": "PUT", "url": "https://storage.invalid/revised?secret=write"}
        authorized = {
            "artifact_id": "fil_test",
            "version_id": "fver_old",
            "purpose": "input",
            "name": "quote.txt",
            "size_bytes": len(original),
            "digest": f"sha256:{hashlib.sha256(original).hexdigest()}",
            "media_type": "text/plain",
            "transfer": source_transfer,
        }
        payload = self.payload(target="big-brother")
        payload["team"]["coordinator_allowed_tools"] = ["file"]
        payload["room"]["input"]["task"] = "Sửa Báo giá An v1"
        calls = {"/output-uploads": [], "/complete": []}
        sandboxes = []
        forwarded = []
        auth = []
        uploaded = []

        def control(request):
            body = json.loads(request.content)
            self.assertEqual(request.headers["Authorization"], f"Bearer {'a' * 64}")
            path = request.url.path
            if path.endswith("/authorize"):
                auth.append(body)
                data = {"authorized": True, "input_artifact": authorized}
            elif path.endswith("/record"):
                forwarded.append(body)
                data = {}
            elif path.endswith("/output-uploads"):
                calls["/output-uploads"].append((request.headers["Idempotency-Key"], body))
                self.assertEqual(body["agent_id"], "big-brother")
                self.assertEqual(body["stage"], "direct")
                self.assertEqual(body["name"], "quote.txt")
                self.assertEqual(body["sha256"], hashlib.sha256(revised).hexdigest())
                if len(calls["/output-uploads"]) == 1:
                    raise httpx.ReadTimeout("lost upload receipt")
                data = {
                    "upload_id": "upload_test",
                    "file": {"id": "fil_test"},
                    "version": {"id": "fver_edited"},
                    "transfer": upload_transfer,
                }
            else:
                self.assertTrue(path.endswith("/upload_test/complete"))
                calls["/complete"].append((request.headers["Idempotency-Key"], body))
                self.assertEqual(body["stage"], "direct")
                self.assertEqual(body["size_bytes"], len(revised))
                self.assertEqual(uploaded, [revised])
                if len(calls["/complete"]) == 1:
                    raise httpx.ReadTimeout("lost finalized receipt")
                data = {"artifact_id": "fil_test", "version_id": "fver_edited", "purpose": "output"}
            return httpx.Response(200, json={"data": data})

        class StorageResponse(io.BytesIO):
            status = 200

        def storage(descriptor, *, data=None):
            if descriptor["method"] == "GET":
                return StorageResponse(original if descriptor == source_transfer else latest)
            self.assertEqual(descriptor, upload_transfer)
            uploaded.append(data)
            return StorageResponse()

        async def inference(agent_id, body):
            self.assertEqual(agent_id, "big-brother")
            self.assertNotIn("secret=", body["input"])
            workspace = Path(body["_room_file_workspace"])
            self.assertFalse(workspace.is_relative_to(self.service.agents.workspace_dir(agent_id)))
            sandboxes.append(workspace)
            scope = workspace / body["_room_file_root"]
            selected = scope / "inputs" / "quote.txt"
            self.assertEqual(selected.read_bytes(), original)
            self.assertIn(f"{body['_room_file_root']}/inputs/quote.txt", body["input"])
            yield sse({"event": "run.started", "run_id": body["run_id"]})
            (scope / "outputs" / "quote.txt").write_bytes(revised)
            self.assertEqual(selected.read_bytes(), original)
            yield sse(
                {"event": "run.completed", "run_id": body["run_id"], "output": "Đã sửa báo giá"}
            )

        self.service.agents.chat_stream = inference
        callback_client = SimpleNamespace(
            AsyncClient=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(control)),
            HTTPError=httpx.HTTPError,
        )
        with (
            patch("xnobrain.integrations.organization_team_executions.httpx", callback_client),
            patch("xnobrain.services.organization_artifacts._open", side_effect=storage),
        ):
            async with self.client() as client:
                row = await self.await_result(client, f"{PRIVATE}/team/execution_file", payload)
        self.assertEqual(row["status"], "completed", row)
        self.assertEqual(
            row["room_reply"]["artifact_ref"], {"id": "fil_test", "version": "fver_edited"}
        )
        self.assertTrue(auth)
        self.assertTrue(
            all(
                body
                == {
                    "agent_id": "big-brother",
                    "stage": "direct",
                    "include_input_artifact": True,
                }
                for body in auth
            )
        )
        for requests in calls.values():
            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[0], requests[1])
        self.assertNotEqual(calls["/complete"][0][0], calls["/output-uploads"][0][0])
        for workspace in sandboxes:
            self.assertFalse(workspace.exists())
        self.assertNotIn("secret=", json.dumps([row, *forwarded]))

    async def test_native_room_does_not_read_or_run_with_invalid_file_authority(self):
        source = {
            "artifact_id": "fil_test",
            "version_id": "fver_old",
            "purpose": "input",
            "name": "quote.txt",
            "size_bytes": 3,
            "digest": "a" * 64,
            "media_type": "text/plain",
            "transfer": {"method": "GET", "url": "https://storage.invalid/secret"},
        }
        payload = self.payload(target="big-brother")
        payload["team"]["coordinator_allowed_tools"] = ["file"]
        payload["room"]["input"]["task"] = "Sửa Báo giá An v1"
        variants = (
            (200, {"authorized": True}, "room_artifact_unavailable"),
            (403, {"code": "room_artifact_unavailable"}, "room_artifact_unavailable"),
            (
                200,
                {"authorized": True, "input_artifact": {**source, "version_id": "fver_new"}},
                "room_artifact_unavailable",
            ),
            (
                200,
                {"authorized": True, "input_artifact": {**source, "artifact_id": "fil_other"}},
                "room_artifact_unavailable",
            ),
            (200, {"authorized": True, "input_artifact": source}, "file_checksum_mismatch"),
        )
        async with self.client() as client:
            for index, (status, data, code) in enumerate(variants):
                with self.subTest(code=code, index=index):

                    def control(request):
                        if request.url.path.endswith("/authorize"):
                            return httpx.Response(status, json={"data": data})
                        self.assertTrue(request.url.path.endswith("/record"))
                        return httpx.Response(200, json={"data": {}})

                    callback_client = SimpleNamespace(
                        AsyncClient=lambda **_: httpx.AsyncClient(
                            transport=httpx.MockTransport(control)
                        ),
                        HTTPError=httpx.HTTPError,
                    )
                    with (
                        patch(
                            "xnobrain.integrations.organization_team_executions.httpx",
                            callback_client,
                        ),
                        patch(
                            "xnobrain.services.organization_artifacts._open",
                            return_value=io.BytesIO(b"bad"),
                        ) as transfer,
                    ):
                        row = await self.await_result(
                            client, f"{PRIVATE}/team/execution_bad_{index}", payload
                        )
                    self.assertEqual(row["status"], "failed", row)
                    self.assertEqual(row["error"], code)
                    self.assertNotIn("room_reply", row)
                    self.assertEqual(transfer.call_count, int(code == "file_checksum_mismatch"))
                    self.assertEqual(self.agent_calls, [])

    async def test_interrupted_native_room_output_returns_marker_only_on_signed_get(self):
        class ProcessStopped(BaseException):
            pass

        class StorageResponse(io.BytesIO):
            status = 200

        output = b"approved quote result"
        checksum = hashlib.sha256(output).hexdigest()
        transfer = {"method": "PUT", "url": "https://storage.invalid/output?secret=write"}
        source = self.service.organization_team_executions

        async def inference(_agent_id, body):
            yield sse({"event": "run.started", "run_id": body["run_id"]})
            if body.get("_room_file_workspace"):
                delivered = Path(body["_room_file_workspace"]) / body["_room_file_root"] / "outputs"
                (delivered / "quote.txt").write_bytes(output)
            yield sse(
                {"event": "run.completed", "run_id": body["run_id"], "output": "Quote result"}
            )

        self.service.agents.chat_stream = inference
        async with self.client() as client:
            for phase in ("before_complete", "after_complete", "intermediate_step"):
                with self.subTest(phase=phase):
                    self.service.organization_team_executions = source
                    run_id = f"exec_{phase}"
                    path = f"{PRIVATE}/team/{run_id}"
                    payload = self.payload(target="big-brother")
                    payload["room"].pop("artifact_ref")
                    payload["room"].pop("reply_to_message_id")
                    payload["team"]["coordinator_allowed_tools"] = ["file"]
                    label = "direct"
                    if phase == "intermediate_step":
                        label = "step:s1"
                        payload["room"]["mode"] = "team"
                        payload["room"].pop("target_agent_id")
                        payload["team"]["communication_level"] = 0
                        payload["team"]["members"] = [
                            {"agent_id": "big-brother", "role": "writer", "allowed_tools": ["file"]}
                        ]
                        payload["room"]["input"]["workflow"] = [
                            {"id": "s1", "agent_id": "big-brother", "task": "Write the quote"}
                        ]
                    calls = []
                    complete = []
                    create_key = (
                        hashlib.sha256(f"org_test/{run_id}\n{label}:quote.txt".encode()).hexdigest()
                        + ":create"
                    )

                    expected = {
                        "agent_id": "big-brother",
                        "stage": "step" if label.startswith("step:") else "direct",
                        "text": "Quote result",
                        "create_key": create_key,
                        "sha256": checksum,
                        "name": "quote.txt",
                        "size_bytes": len(output),
                    }
                    if label.startswith("step:"):
                        expected["step_id"] = "s1"

                    def control(request):
                        suffix = request.url.path.rsplit("/", 1)[-1]
                        calls.append(suffix)
                        if suffix == "authorize":
                            data = {"authorized": True}
                        elif suffix == "record":
                            self.assertNotIn("pending_room_output", json.loads(request.content))
                            data = {}
                        elif suffix == "output-uploads":
                            self.assertEqual(request.headers["Idempotency-Key"], create_key)
                            persisted = source._repository("org_test").get_team_run("team", run_id)
                            self.assertEqual(persisted["pending_room_output"], expected)
                            data = {
                                "upload_id": "upload_test",
                                "file": {"id": "fil_test"},
                                "version": {"id": "fver_committed"},
                                "transfer": transfer,
                            }
                        else:
                            self.assertEqual(suffix, "complete")
                            complete.append(
                                {"artifact_id": "fil_test", "version_id": "fver_committed"}
                            )
                            raise ProcessStopped
                        return httpx.Response(200, json={"data": data})

                    def storage(descriptor, *, data):
                        self.assertEqual(descriptor, transfer)
                        self.assertEqual(data, output)
                        if phase == "before_complete":
                            raise ProcessStopped
                        return StorageResponse()

                    callback_client = SimpleNamespace(
                        AsyncClient=lambda **_: httpx.AsyncClient(
                            transport=httpx.MockTransport(control)
                        ),
                        HTTPError=httpx.HTTPError,
                    )
                    with (
                        patch(
                            "xnobrain.integrations.organization_team_executions.httpx",
                            callback_client,
                        ),
                        patch(
                            "xnobrain.services.organization_artifacts._open", side_effect=storage
                        ),
                    ):
                        response = await client.post(path, **signed("POST", path, payload))
                        self.assertEqual(response.status_code, 200, response.text)
                        engine = source.executions[("org_test", "team", run_id)]
                        with self.assertRaises(ProcessStopped):
                            await asyncio.wait_for(engine.registry_entry(run_id).task, 150)
                        self.assertEqual(bool(complete), phase != "before_complete")
                        calls_before_restart = calls[:]
                        self.service.organization_team_executions = OrganizationTeamExecutions(
                            self.service
                        )
                        if phase == "after_complete":
                            repo = source._repository("org_test")
                            capacity = RunAdmissionService(self.service, AsyncMock())
                            capacity.store.enqueue(
                                {
                                    "id": run_id,
                                    "agent_id": "big-brother",
                                    "conversation_id": "team",
                                },
                                {"_kind": "team", "organization_id": "org_test"},
                            )
                            capacity.store.update(run_id, "running", {"id": "room-capacity"})
                            with patch.object(self.service, "run_admission", capacity, create=True):
                                await capacity._tick(capacity.store.pending()[0])
                            persisted = repo.get_team_run("team", run_id)
                            self.assertEqual(persisted["error"], "interrupted_by_restart")
                            self.assertEqual(persisted["pending_room_output"], expected)
                            capacity.client.receipt.assert_awaited_once_with(
                                {"id": "room-capacity"}, "finished"
                            )
                        recovered = await client.request("GET", path, **signed("GET", path))
                        self.assertEqual(recovered.status_code, 200, recovered.text)
                        row = recovered.json()["data"]
                        self.assertEqual(row["status"], "failed")
                        self.assertEqual(row["error"], "interrupted_by_restart")
                        self.assertEqual(row["pending_room_output"], expected)
                        self.assertNotIn("room_reply", row)
                        self.assertNotIn("secret=", recovered.text)
                        if label.startswith("step:"):
                            self.assertEqual(row["steps"][0]["id"], "s1")
                            self.assertNotEqual(row["steps"][0]["status"], "completed")
                        replay = await client.post(path, **signed("POST", path, payload))
                        self.assertEqual(replay.status_code, 200, replay.text)
                        self.assertNotIn("pending_room_output", replay.json()["data"])
                        cancelled = await client.request("DELETE", path, **signed("DELETE", path))
                        self.assertEqual(cancelled.status_code, 409, cancelled.text)
                        self.assertNotIn("pending_room_output", cancelled.text)
                        self.assertEqual(calls, calls_before_restart)

    def test_room_create_key_matches_control_vector(self):
        client = OrganizationTeamExecutionClient("http://control", "org-test", "run-test", "token")
        key = client.output_key("step:s1:quote.txt")
        self.assertEqual(
            f"{key}:create",
            "5c97605390bdfbb52e9d63f6887ecb350580fda3814d20d64c784a72cf8eb394:create",
        )


class OrganizationRoomWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_capability_authorization_requires_exact_confirmation(self):
        for status, body, success in (
            (200, {"data": {"authorized": True}}, True),
            (200, {"data": {"authorized": "true"}}, False),
            (200, {"data": {}}, False),
            (202, {"data": {"authorized": True}}, False),
            (403, {"data": {"code": "room_agent_not_runnable"}}, False),
            (503, {"data": None}, False),
        ):
            with self.subTest(status=status, body=body):

                def handle(request):
                    self.assertTrue(str(request.url).endswith("/exec/authorize"))
                    self.assertEqual(json.loads(request.content), {"agent_id": "agent"})
                    self.assertEqual(request.headers["Authorization"], "Bearer capability")
                    return httpx.Response(status, json=body)

                native = httpx.AsyncClient(transport=httpx.MockTransport(handle))
                execution = OrganizationTeamExecutionClient(
                    "http://control", "org", "exec", "capability"
                )
                with patch("httpx.AsyncClient", return_value=native):
                    if success:
                        await execution.authorize("agent")
                    else:
                        with self.assertRaises(ServiceError):
                            await execution.authorize("agent")

    async def test_worker_retry_progress_and_fast_completion(self):
        for intermediate in ("running", "acknowledged", None):
            with self.subTest(intermediate=intermediate):
                execution = OrganizationTeamExecutionClient("http://control", "org", "exec", "cap")
                completed = {
                    "status": "completed",
                    "steps": [
                        {
                            "status": "completed",
                            "safe_summary": {"output": "approved"},
                            "artifact_refs": [{"artifact_id": "fil_out", "version_id": "fver_2"}],
                        }
                    ],
                }
                frames = [
                    ServiceError(
                        "lost response", status=503, code="organization_execution_unavailable"
                    ),
                    {"id": "worker"},
                ]
                if intermediate:
                    frames.append({"status": "running", "steps": [{"status": intermediate}]})
                frames.append(completed)
                request = AsyncMock(side_effect=frames)
                started = AsyncMock()
                with patch.object(execution, "request", request):
                    output = await execution.chat(
                        "agent",
                        {"message": "work"},
                        room_isolated=True,
                        on_started=started,
                    )
                self.assertEqual(request.await_args_list[0], request.await_args_list[1])
                self.assertTrue(request.await_args_list[0].args[2]["room_isolated"])
                self.assertEqual(started.await_count, int(intermediate == "running"))
                self.assertEqual(
                    output,
                    {
                        "response": "approved",
                        "artifact_ref": {"id": "fil_out", "version": "fver_2"},
                    },
                )

    async def test_runner_negotiates_isolation_and_checks_arbitrary_payer(self):
        with patch(
            "xnobrain.services.organization_connector.room_isolation_available", return_value=True
        ):
            self.assertIs(runner_poll_request()["room_isolation_supported"], True)
            self.assertIs(runner_poll_request()["room_workspace_supported"], True)
        with patch(
            "xnobrain.services.organization_connector.room_isolation_available", return_value=False
        ):
            self.assertNotIn("room_isolation_supported", runner_poll_request())
            self.assertNotIn("room_workspace_supported", runner_poll_request())

        link = SimpleNamespace(organization="org_current", refuse=Mock())
        command = {
            "command_id": "cmd",
            "work_context_id": "ctx",
            "room_isolated": True,
            "work_owner_kind": "organization",
            "work_payer_organization_id": "org_other",
            "funding": {
                "mode": "organization",
                "model": "cc/managed",
                "router_token": "xno-org-run.test",
            },
        }
        with patch(
            "xnobrain.services.organization_connector.room_isolation_available", return_value=False
        ):
            await OrganizationLink.execute_acknowledged(
                link, None, {}, command, "digest", "agent", "work", datetime.now(timezone.utc)
            )
            link.refuse.assert_called_once_with(command, "digest", "room_isolation_unavailable")
        link.refuse.reset_mock()
        with patch(
            "xnobrain.services.organization_connector.room_isolation_available", return_value=True
        ):
            await OrganizationLink.execute_acknowledged(
                link, None, {}, command, "digest", "agent", "work", datetime.now(timezone.utc)
            )
            link.refuse.assert_called_once_with(command, "digest", "room_agent_not_runnable")

    async def test_runner_lease_uses_native_status_and_preserves_fast_results(self):
        requests = []

        def control(request):
            requests.append(json.loads(request.content))
            self.assertTrue(str(request.url).endswith("/commands/cmd_room/lease"))
            return httpx.Response(200)

        cmd = {
            "command_id": "cmd_room",
            "run_id": "run_room",
            "idempotency_key": "cmd_room",
            "lease_id": "lease_room",
            "work_context_id": "ctx",
            "room_isolated": True,
            "work_owner_kind": "organization",
            "work_payer_organization_id": "org_current",
            "funding": {
                "mode": "organization",
                "model": "cc/model",
                "router_token": "xno-org-run.test",
            },
        }
        for first_status in ("running", "completed", "cancelled"):
            with self.subTest(status=first_status):
                requests.clear()
                get_run = Mock(
                    side_effect=[
                        {"status": first_status, "output": "step outcome"},
                        {"status": "completed", "output": "step outcome"},
                    ]
                )
                link = object.__new__(OrganizationLink)
                link.organization = "org_current"
                link.connector = SimpleNamespace(endpoint="http://control", active_commands={})
                link.headers = lambda _: {}
                link.execution_body = lambda *_: {}
                link.import_inputs = AsyncMock(return_value=[])
                link.publish_outputs = AsyncMock(return_value=[])
                link.store = Mock()
                link.connector.platform = SimpleNamespace(
                    agents=SimpleNamespace(pinned_auxiliary_models=lambda _: False),
                    create_conversation=Mock(return_value={"id": "room-session-command"}),
                    conversation_runs=SimpleNamespace(get_run=get_run),
                    runtime_updates=SimpleNamespace(
                        register_organization_command=Mock(),
                        release_organization_command=AsyncMock(),
                    ),
                )

                async def native_start(agent, session, body, *, room_authorize):
                    self.assertTrue(body["_room_isolated"])
                    self.assertEqual(
                        organization_funding.router_token_for(session), "xno-org-run.test"
                    )
                    await room_authorize()
                    return {"id": "native"}

                link.platform.start_conversation_run = native_start
                async with httpx.AsyncClient(transport=httpx.MockTransport(control)) as client:
                    with (
                        patch(
                            "xnobrain.services.organization_connector.room_isolation_available",
                            return_value=True,
                        ),
                        patch.dict(os.environ, {"RUNTIME_ACCOUNTING_MODE": "router"}),
                    ):
                        await link.execute_acknowledged(
                            client, {}, cmd, "digest", "agent", "task", datetime.now(timezone.utc)
                        )
                expected = (
                    ["acknowledged", "running"] if first_status == "running" else ["acknowledged"]
                )
                self.assertEqual([event["progress_state"] for event in requests], expected)
                self.assertTrue(all(event["lease_id"] == "lease_room" for event in requests))
                link.store.enqueue.assert_called_once()
                result = link.store.enqueue.call_args.args[0]["body"]
                self.assertEqual(
                    result["state"], "cancelled" if first_status == "cancelled" else "completed"
                )
                self.assertNotIn("conversation_id", result["safe_summary"])
                self.assertNotIn("runtime_run_id", result["safe_summary"])

    async def test_runner_workspace_uses_exact_registration_lease_and_completed_receipt(self):
        command = {
            "command_id": "cmd_analysis",
            "registration_id": "agt_scout",
            "run_id": "run_analysis",
            "idempotency_key": "cmd_analysis",
            "work_context_id": "ctx",
            "lease_id": "lease_scout",
            "room_isolated": True,
            "room_workspace": True,
            "work_owner_kind": "organization",
            "work_payer_organization_id": "org_current",
            "funding": {
                "mode": "organization",
                "model": "cc/model",
                "router_token": "xno-org-run.test",
            },
        }
        calls = []
        receipt = {"artifact_id": "fil_report", "version_id": "fver_report", "purpose": "output"}

        def control(request):
            self.assertIn(
                "/organizations/org_current/runner/commands/cmd_analysis/", request.url.path
            )
            suffix = request.url.path.split("/cmd_analysis/", 1)[1]
            body = json.loads(request.content)
            calls.append(suffix)
            if suffix == "lease":
                self.assertEqual(body["progress_state"], "acknowledged")
                return httpx.Response(200)
            self.assertEqual(request.headers["Authorization"], "Bearer synthetic-runner")
            if request.headers[LEASE_HEADER] != command["lease_id"]:
                return httpx.Response(401)
            if suffix == "workspace/manifest":
                self.assertEqual(body, {"lease_id": "lease_scout", "path": "", "limit": 100})
                data = {"can_write": True, "entries": []}
            else:
                self.assertEqual(suffix, "output-uploads")
                self.assertEqual(body["agent_id"], "agt_scout")
                self.assertEqual(body["workspace_path"], "report.txt")
                self.assertEqual(body["base_version_id"], "")
                self.assertTrue(request.headers["Idempotency-Key"].endswith(":create"))
                data = {
                    "upload_id": "fupl_report",
                    "completed_artifact": receipt,
                    "file": {"id": "fil_report"},
                    "version": {"id": "fver_report", "scan_state": "ready"},
                }
            return httpx.Response(200, json={"data": data})

        link = object.__new__(OrganizationLink)
        link.organization = "org_current"
        link.connector = SimpleNamespace(endpoint="http://control", active_commands={})
        link.headers = lambda _: {"Authorization": "Bearer synthetic-runner"}
        link.execution_body = lambda *args: {"input": args[1], "toolsets": ["file"]}
        link.import_inputs = AsyncMock(return_value=[])
        link.publish_outputs = AsyncMock(return_value=[])
        link.store = Mock()
        link.connector.platform = SimpleNamespace(
            agents=SimpleNamespace(pinned_auxiliary_models=lambda _: False),
            create_conversation=Mock(return_value={"id": "room-session-scout"}),
            conversation_runs=SimpleNamespace(get_run=Mock(return_value={"status": "completed"})),
            runtime_updates=SimpleNamespace(
                register_organization_command=Mock(), release_organization_command=AsyncMock()
            ),
            inspect_organization_artifact=OrganizationArtifactsServiceMixin().inspect_organization_artifact,
        )

        async def native_start(agent, session, body, *, room_authorize):
            self.assertEqual(agent, "scout-on-device")
            self.assertIn("workspace/ paths", body["input"])
            self.assertEqual(calls, [])
            await room_authorize()
            operation = body["_room_workspace_operation"]
            self.assertEqual((await operation("list_files", {"path": ""}))["entries"], [])
            await operation("write_file", {"path": "report.txt", "content": "shared"})
            return {"id": "native-scout"}

        link.platform.start_conversation_run = native_start
        async with httpx.AsyncClient(transport=httpx.MockTransport(control)) as client:
            with (
                patch(
                    "xnobrain.services.organization_connector.room_isolation_available",
                    return_value=True,
                ),
                patch.dict(os.environ, {"RUNTIME_ACCOUNTING_MODE": "router"}),
            ):
                await link.execute_acknowledged(
                    client,
                    {},
                    command,
                    "digest",
                    "scout-on-device",
                    "work",
                    datetime.now(timezone.utc),
                )
            self.assertEqual(calls, ["lease", "workspace/manifest", "output-uploads"])
            self.assertEqual(
                link.store.enqueue.call_args.args[0]["body"]["artifacts"],
                [
                    {
                        **receipt,
                        "digest": f"sha256:{hashlib.sha256(b'shared').hexdigest()}",
                        "size_bytes": len(b"shared"),
                    }
                ],
            )
            with self.assertRaises(ServiceError) as revoked:
                await link.room_workspace_request(
                    client,
                    {},
                    {**command, "lease_id": "wrong"},
                    "/workspace/read",
                    {"path": "report.txt"},
                )
            self.assertEqual(revoked.exception.code, "organization_execution_revoked")


class HermesRoomIsolationTests(unittest.TestCase):
    def test_native_construction_is_scoped_and_file_paths_cannot_cross_rooms(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from xnobrain.integrations.team_room_isolation import constrain_tools, isolated_constructor

        class Agent:
            def __init__(self, **kwargs):
                self.options = kwargs
                self.tools = [{"function": {"name": "memory"}}]
                self.valid_tool_names = {"memory"}

            def _invoke_tool(self, name, args):
                return json.dumps({"name": name, "path": args["path"]})

        with (
            patch("run_agent.AIAgent", Agent),
            patch("xnobrain.integrations.team_room_isolation.available", return_value=True),
        ):
            with isolated_constructor(["file", "memory", "session_search", "terminal"]):
                isolated = Agent()
            regular = Agent()
            self.assertEqual(regular.options, {})
            self.assertEqual(isolated.options["enabled_toolsets"], ["file"])
            self.assertTrue(isolated.options["skip_context_files"])
            self.assertTrue(isolated.options["skip_memory"])
            self.assertIsNone(isolated.options["prefill_messages"])
            with TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "team-rooms" / "a"
                other = root / "team-rooms" / "b"
                first.mkdir(parents=True)
                other.mkdir()
                (other / "secret").write_text("private", encoding="utf-8")
                (first / "leak").symlink_to(other)
                os.link(other / "secret", first / "hardlink")
                constrain_tools(isolated, ["file"], root, "team-rooms/a")
                self.assertEqual(
                    [tool["function"]["name"] for tool in isolated.tools],
                    ["read_file", "write_file", "list_files"],
                )
                self.assertEqual(
                    isolated.valid_tool_names, {"read_file", "write_file", "list_files"}
                )
                self.assertEqual(
                    isolated.tools[1]["function"]["parameters"]["required"], ["path", "content"]
                )
                for path in ("../b/secret", "leak/secret", "hardlink", str(other / "secret")):
                    self.assertIn(
                        "error", json.loads(isolated._invoke_tool("read_file", {"path": path}))
                    )
                isolated._invoke_tool("write_file", {"path": "result", "content": "shared result"})
                allowed = json.loads(isolated._invoke_tool("read_file", {"path": "result"}))
                self.assertEqual(allowed["content"], "1|shared result\n")

    def test_hermes_module_dispatch_uses_only_the_current_room_scope(self):
        from contextvars import copy_context
        from pathlib import Path
        from tempfile import TemporaryDirectory

        import run_agent

        from xnobrain.integrations.team_room_isolation import constrain_tools, scoped_tool_dispatch

        def provider_default(name, args, *, session_id):
            return json.dumps({"session_id": session_id, "tool": name, "args": args})

        with (
            TemporaryDirectory() as directory,
            patch.object(run_agent, "handle_function_call", provider_default),
        ):
            root = Path(directory)
            (root / "team-rooms" / "home").mkdir(parents=True)
            agent = SimpleNamespace(tools=[], _invoke_tool=provider_default)
            dispatch = constrain_tools(agent, ["file"], root, "team-rooms/home")
            session = "room-session-fixture"
            with scoped_tool_dispatch(session, dispatch):
                handle = run_agent.handle_function_call
                context = copy_context()
                saved = handle(
                    "write_file", {"path": "answer", "content": "room"}, session_id=session
                )
                self.assertEqual(json.loads(saved)["bytes_written"], 4)
                self.assertIn(
                    "error",
                    json.loads(
                        handle("read_file", {"path": "answer"}, session_id="room-session-other")
                    ),
                )
                self.assertIn("error", json.loads(handle("terminal", {}, session_id=session)))
            self.assertIn(
                "error",
                json.loads(
                    context.run(handle, "read_file", {"path": "answer"}, session_id=session)
                ),
            )
            self.assertIn(
                "error", json.loads(handle("read_file", {"path": "answer"}, session_id=session))
            )
            self.assertEqual(
                json.loads(handle("read_file", {"path": "answer"}, session_id="personal"))[
                    "session_id"
                ],
                "personal",
            )
