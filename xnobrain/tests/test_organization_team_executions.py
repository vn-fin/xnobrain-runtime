"""Private signed execution, member routing, isolation, and cancellation."""

import asyncio
import hashlib
import hmac
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from xnobrain.integrations.accounting_context import accounting_binding
from xnobrain.integrations.organization_team_executions import OrganizationTeamExecutionClient
from xnobrain.services.base import ServiceError
from xnobrain.services.organization_team_executions import OrganizationTeamExecutions
from xnobrain.tests.test_team_runs import _TeamRunBase


class _SignedTeamExecutionBase(_TeamRunBase):
    def signed(self, method, path, payload=None):
        raw = json.dumps(payload).encode()
        digest = hashlib.sha256(raw).hexdigest()
        signature = hmac.new(
            b"private-test", f"{method}\n{path}\n{digest}".encode(), hashlib.sha256
        ).hexdigest()
        return {
            "content": raw,
            "headers": {"Content-Type": "application/json", "X-XNOBrain-Team-Signature": signature},
        }

    def payload(self):
        return {
            "team": {
                "name": "Org workflow",
                "orchestrator_id": "big-brother",
                "members": [{"agent_id": "member-registration", "role": "writer"}],
                "communication_level": 2,
            },
            "input": {"task": "Synthetic task"},
            "capability": "a" * 64,
        }


class OrganizationExecutionTests(_SignedTeamExecutionBase):
    async def test_signed_run_routes_workers_remotely_and_never_creates_personal_team(self):
        service = self.composition.service
        path = "/xnobrain/api/runtime/v1/organization-team-executions/org_test/atm_test/atr_test"
        snapshots = []
        payload = self.payload()
        payload["team"].update(coordinator_model="cc/org-model", synthesis_model="cc/org-model")
        payload["coordinator_tokens"] = {"cc/org-model": "xno-org-run.test"}
        payload["input"]["workflow"] = [
            {"id": "work", "role": "coordinator", "task": "Synthetic task"}
        ]

        async def coordinated(agent_id, request):
            self.assertEqual(accounting_binding(agent_id)["user_key"], "xno-org-run.test")
            return {"response": "coordinator output"}

        async def record(_client, record):
            snapshots.append(dict(record))

        with (
            patch.dict(
                os.environ,
                {
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "private-test",
                    "RUNTIME_CONTROL_URL": "http://control",
                    "RUNTIME_ACCOUNTING_MODE": "router",
                },
            ),
            patch.object(service.analytics, "require_execution_budget", new=AsyncMock()),
            patch.object(
                service.agents,
                "chat",
                new=AsyncMock(side_effect=coordinated),
            ) as local,
            patch.object(
                OrganizationTeamExecutionClient,
                "chat",
                new=AsyncMock(return_value={"response": "member output"}),
            ) as remote,
            patch.object(OrganizationTeamExecutionClient, "record", new=record),
        ):
            async with self.client() as client:
                denied = await client.post(path, json=payload)
                self.assertEqual(denied.status_code, 403)
                tampered = self.signed("POST", path, payload)
                tampered["content"] = tampered["content"].replace(
                    b"Synthetic task", b"Modified task"
                )
                denied = await client.post(path, **tampered)
                self.assertEqual(denied.status_code, 403)
                denied = await client.post(path + "_other", **self.signed("POST", path, payload))
                self.assertEqual(denied.status_code, 403)
                started = await client.post(path, **self.signed("POST", path, payload))
                self.assertEqual(started.status_code, 200, started.text)
                for _ in range(100):
                    response = await client.request("GET", path, **self.signed("GET", path))
                    state = response.json()["data"]
                    if state["status"] in {"completed", "failed"}:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(state["status"], "completed", state)
                self.assertEqual(
                    [call.args[0] for call in local.call_args_list], ["big-brother", "big-brother"]
                )
                self.assertEqual(remote.call_args.args[0], "member-registration")
                self.assertNotIn(str(self.data_dir), remote.call_args.args[1]["message"])
                self.assertEqual(service.repository.list_teams(), [])
                again = await client.post(path, **self.signed("POST", path, payload))
                self.assertEqual(again.json()["data"]["id"], "atr_test")
                self.assertEqual(remote.call_count, 1)
                self.assertEqual(snapshots[-1]["status"], "completed")
                # No execution capability is persisted in snapshots.
                for file in (self.data_dir / "organization-team-executions").rglob("*"):
                    if file.is_file():
                        self.assertNotIn("a" * 64, file.read_text())
                        self.assertNotIn("xno-org-run.test", file.read_text())

    async def test_signed_non_room_team_uses_registered_coordinator_and_synthesis(self):
        service = self.composition.service
        path = "/xnobrain/api/runtime/v1/organization-team-executions/org_test/atm_test/atr_roles"
        payload = self.payload()
        payload["team"].update(
            orchestrator_id="lead_registration",
            synthesis_agent_id="final_registration",
            coordinator_model="lead/model",
            coordinator_allowed_tools=["file"],
            synthesis_model="final/model",
            synthesis_allowed_tools=["todo"],
            members=[
                {"agent_id": "lead_registration", "role": "lead", "allowed_tools": ["todo"]},
                {"agent_id": "final_registration", "role": "writer"},
            ],
            communication_level=0,
        )
        payload["input"]["workflow"] = [
            {"id": "work", "agent_id": "lead_registration", "model": "work/model", "task": "Work"}
        ]
        calls = []

        async def callback(_client, method, suffix, body=None):
            if suffix == "/record":
                return {}
            if method == "POST" and suffix == "/workers":
                calls.append(body)
                return {"id": body["call_id"]}
            self.assertEqual(method, "GET")
            return {
                "status": "completed",
                "steps": [{"status": "completed", "safe_summary": {"output": "result"}}],
            }

        with (
            patch.dict(
                os.environ,
                {
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "private-test",
                    "RUNTIME_CONTROL_URL": "http://control",
                },
            ),
            patch.object(service.analytics, "require_execution_budget", new=AsyncMock()) as budget,
            patch.object(service.agents, "chat", new=AsyncMock()) as local,
            patch.object(OrganizationTeamExecutionClient, "request", new=callback),
        ):
            async with self.client() as client:
                response = await client.post(path, **self.signed("POST", path, payload))
                self.assertEqual(response.status_code, 200, response.text)
                async with asyncio.timeout(10):
                    while True:
                        response = await client.request("GET", path, **self.signed("GET", path))
                        state = response.json()["data"]
                        if state["status"] in {"completed", "failed"}:
                            break
                        await asyncio.sleep(0.01)
            self.assertEqual(state["status"], "completed", state)
            self.assertEqual(state["orchestrator_id"], "lead_registration")
            local.assert_not_awaited()
            budget.assert_not_awaited()

        self.assertEqual(
            [(call["stage"], call["agent_id"], call["model"], call["toolsets"]) for call in calls],
            [
                ("plan", "lead_registration", "lead/model", ["file"]),
                ("step", "lead_registration", "work/model", ["todo"]),
                ("synthesis", "final_registration", "final/model", ["todo"]),
            ],
        )
        self.assertTrue(all("room_isolated" not in call for call in calls))
        self.assertEqual(calls[1]["step_id"], "work")

    async def test_coordinator_funding_is_request_local_and_rejects_foreign_models(self):
        from xnobrain.integrations.accounting_context import accounting_binding
        from xnobrain.services.organization_team_executions import _ExecutionAgents

        async def chat(_agent, request):
            self.assertEqual(request["model"], "cc/org-model")
            self.assertEqual(accounting_binding("big-brother")["user_key"], "xno-org-run.test")
            return {"response": "ok"}

        local = AsyncMock()
        local.chat = chat
        agents = _ExecutionAgents(local, AsyncMock(), set())
        agents.coordinator_tokens = {"cc/org-model": "xno-org-run.test"}
        with patch.dict(
            os.environ,
            {
                "RUNTIME_ACCOUNTING_MODE": "router",
                "RUNTIME_LLM_API_KEY": "personal",
                "RUNTIME_LLM_API_KEY_FILE": "",
            },
        ):
            await agents.chat("big-brother", {"model": "cc/org-model"})
            self.assertEqual(accounting_binding("big-brother")["user_key"], "personal")
            with self.assertRaises(ServiceError):
                await agents.chat("big-brother", {"model": "personal/model"})
            self.assertEqual(accounting_binding("big-brother")["user_key"], "personal")

    async def test_cancellation_and_restart_do_not_replay_worker_side_effects(self):
        service = self.composition.service
        path = "/xnobrain/api/runtime/v1/organization-team-executions/org_test/atm_test/atr_cancel"
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def worker(*_args):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        with (
            patch.dict(
                os.environ,
                {
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "private-test",
                    "RUNTIME_CONTROL_URL": "http://control",
                },
            ),
            patch.object(service.analytics, "require_execution_budget", new=AsyncMock()),
            patch.object(
                service.agents, "chat", new=AsyncMock(return_value={"response": "guidance"})
            ),
            patch.object(OrganizationTeamExecutionClient, "chat", new=worker),
            patch.object(OrganizationTeamExecutionClient, "record", new=AsyncMock()),
        ):
            async with self.client() as client:
                await client.post(path, **self.signed("POST", path, self.payload()))
                await asyncio.wait_for(entered.wait(), 3)
                response = await client.request("DELETE", path, **self.signed("DELETE", path))
                self.assertEqual(response.json()["data"]["status"], "cancelled")
                self.assertTrue(stopped.is_set())
                service.organization_team_executions = OrganizationTeamExecutions(service)
                response = await client.post(path, **self.signed("POST", path, self.payload()))
                self.assertEqual(response.json()["data"]["status"], "cancelled")

    async def test_signed_org_run_session_detail_is_scoped_and_readonly(self):
        service = self.composition.service
        base = "/xnobrain/api/runtime/v1/organization-team-executions/org_test/atm_sess/atr_sess"
        payload = self.payload()
        payload["team"].update(coordinator_model="cc/org-model", synthesis_model="cc/org-model")
        payload["coordinator_tokens"] = {"cc/org-model": "xno-org-run.test"}
        payload["input"]["workflow"] = [
            {"id": "work", "role": "coordinator", "task": "Synthetic task"}
        ]
        isolated_session = "team-exec-orgstep123456"

        async def coordinated(agent_id, request):
            return {"response": "step done", "conversation_id": isolated_session}

        with (
            patch.dict(
                os.environ,
                {
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "private-test",
                    "RUNTIME_CONTROL_URL": "http://control",
                    "RUNTIME_ACCOUNTING_MODE": "router",
                },
            ),
            patch.object(service.analytics, "require_execution_budget", new=AsyncMock()),
            patch.object(service.agents, "chat", new=AsyncMock(side_effect=coordinated)),
            patch.object(
                service.agents,
                "get_conversation",
                return_value={
                    "conversation": {"id": isolated_session},
                    "messages": [
                        {"id": "m1", "role": "user", "content": "Run org task"},
                        {"id": "m2", "role": "assistant", "content": "step done"},
                    ],
                },
            ),
            patch.object(
                OrganizationTeamExecutionClient,
                "chat",
                new=AsyncMock(return_value={"response": "member output"}),
            ),
            patch.object(OrganizationTeamExecutionClient, "record", new=AsyncMock()),
        ):
            async with self.client() as client:
                started = await client.post(base, **self.signed("POST", base, payload))
                self.assertEqual(started.status_code, 200, started.text)
                for _ in range(100):
                    state = (await client.request("GET", base, **self.signed("GET", base))).json()[
                        "data"
                    ]
                    if state["status"] in {"completed", "failed"}:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(state["status"], "completed", state)

                session_path = f"{base}/sessions/{isolated_session}"
                unsigned = await client.get(session_path)
                self.assertEqual(unsigned.status_code, 403)

                wrong_path = f"{base}/sessions/team-exec-other999"
                wrong = await client.request("GET", wrong_path, **self.signed("GET", wrong_path))
                self.assertEqual(wrong.status_code, 404)

                ok = await client.request("GET", session_path, **self.signed("GET", session_path))
                self.assertEqual(ok.status_code, 200, ok.text)
                data = ok.json()["data"]
                self.assertEqual(data["team_id"], "atm_sess")
                self.assertEqual(data["run_id"], "atr_sess")
                self.assertEqual(data["session_id"], isolated_session)
                self.assertTrue(data["readonly"])
                self.assertEqual([m["content"] for m in data["messages"]], ["Run org task", "step done"])

                # Isolated execution session must never be readable via private agent session endpoint.
                private_read = await client.get(
                    f"/xnobrain/api/runtime/v1/sessions/{isolated_session}/messages?agent=big-brother"
                )
                self.assertEqual(private_read.status_code, 404)


class ExecutionClientFailureTests(unittest.IsolatedAsyncioTestCase):
    async def failed_worker(self, step):
        client = OrganizationTeamExecutionClient("https://control.example", "org_1", "atr_1", "cap")
        replies = [{"id": "run_w"}, {"status": "failed", "steps": [step]}]

        async def request(method, suffix, body=None):
            return replies.pop(0) if replies else {}

        with patch.object(client, "request", side_effect=request):
            with self.assertRaises(ServiceError) as raised:
                await client.chat("agent-1", {"message": "hi"})
        return raised.exception.code

    async def test_failed_worker_keeps_the_member_reason(self):
        code = await self.failed_worker(
            {"status": "failed", "error_code": "runtime_execution_failed"}
        )
        self.assertEqual(code, "runtime_execution_failed")

    async def test_failed_worker_without_reason_uses_generic_code(self):
        self.assertEqual(await self.failed_worker({"status": "failed"}), "member_worker_failed")
