"""Personal saved references use owner-local coordinators and remote grants."""

import asyncio
import os
from unittest.mock import AsyncMock, patch

from xnobrain.integrations.organization_team_executions import OrganizationTeamExecutionClient
from xnobrain.services.personal_delegated_executions import PersonalDelegatedExecutions
from xnobrain.tests.test_organization_team_executions import _SignedTeamExecutionBase


class PersonalExecutionTests(_SignedTeamExecutionBase):
    def payload(self):
        payload = super().payload()
        payload["source_revision"] = "sha256:" + "a" * 64
        payload["source_kind"] = "agent_team"
        payload["team"]["members"][0]["external_agent"] = {
            "organization_id": "org_test",
            "registration_id": "member-registration",
            "grant_id": "grant_test",
        }
        return payload

    async def test_signed_team_definition_updates_room_without_native_grants(self):
        base = "/xnobrain/api/runtime/v1"
        payload = self.payload()["team"]
        with patch.dict(
            os.environ,
            {
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "private-test",
                "RUNTIME_WORKSPACE_ID": "",
                "FT_ENABLE_PERSONAL_ORG_WORKSPACE_EXPERIENCE": "true",
                "FT_ENABLE_TEAM_ROOM_CONVERSATIONS": "true",
            },
        ):
            async with self.client() as client:
                create = f"{base}/personal-agent-teams/new"
                response = await client.put(create, **self.signed("PUT", create, payload))
                self.assertEqual(response.status_code, 200, response.text)
                team = response.json()["data"]
                path = f"{base}/personal-agent-teams/{team['id']}"
                room = f"{base}/teams/{team['id']}/room"
                before = (await client.get(room)).json()["data"]
                self.assertEqual(before["revision"], 0)
                updated = {**payload, "name": "Renamed external Team"}

                denied = await client.put(path, json=updated)
                self.assertEqual(denied.status_code, 403, denied.text)
                denied = await client.put(f"{base}/teams/{team['id']}", json=updated)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual((await client.get(room)).json()["data"], before)

                response = await client.put(path, **self.signed("PUT", path, updated))
                self.assertEqual(response.status_code, 200, response.text)
                saved = response.json()["data"]
                self.assertEqual(saved["members"], team["members"])
                self.assertNotEqual(saved["source_revision"], team["source_revision"])
                after = (await client.get(room)).json()["data"]
                self.assertEqual(after["revision"], 1)
                self.assertEqual(after["room"]["room_id"], before["room"]["room_id"])
                self.assertEqual(after["room"]["name"], updated["name"])

                source_path = f"{base}/personal-resource-definitions/agent_team/{team['id']}"
                source = await client.post(source_path, **self.signed("POST", source_path, {}))
                self.assertEqual(source.status_code, 200, source.text)
                self.assertEqual(source.json()["data"]["source_revision"], saved["source_revision"])
                alias = payload["members"][0]["agent_id"]
                denied = await client.post(
                    room + "/messages",
                    json={"client_message_id": "delegate", "text": "hi", "mention_agent_id": alias},
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["data"]["code"], "room_agent_not_runnable")
                self.assertEqual((await client.get(room)).json()["data"], after)

    async def test_personal_definition_save_and_remote_execution_are_bound(self):
        service = self.composition.service
        definition_path = "/xnobrain/api/runtime/v1/personal-agent-teams/new"
        with (
            patch.dict(
                os.environ,
                {
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "private-test",
                    "RUNTIME_CONTROL_URL": "http://control",
                    "FT_ENABLE_PERSONAL_ORG_WORKSPACE_EXPERIENCE": "true",
                },
            ),
            patch.object(service.analytics, "require_execution_budget", new=AsyncMock()),
            patch.object(
                service.agents, "chat", new=AsyncMock(return_value={"response": "local answer"})
            ) as local,
            patch.object(
                OrganizationTeamExecutionClient,
                "chat",
                new=AsyncMock(return_value={"response": "delegated answer"}),
            ) as remote,
            patch.object(OrganizationTeamExecutionClient, "record", new=AsyncMock()),
        ):
            async with self.client() as client:
                # A public native save must not bypass Control's grant admission.
                denied = await client.post(
                    "/xnobrain/api/runtime/v1/teams", json=self.payload()["team"]
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                denied = await client.put(definition_path, json=self.payload()["team"])
                self.assertEqual(denied.status_code, 403, denied.text)
                saved = await client.put(
                    definition_path, **self.signed("PUT", definition_path, self.payload()["team"])
                )
                self.assertEqual(saved.status_code, 200, saved.text)
                team = saved.json()["data"]
                self.assertTrue(team["source_revision"].startswith("sha256:"))
                self.assertEqual(team["members"][0]["external_agent"]["grant_id"], "grant_test")
                # Even a persisted foreign alias cannot execute through the native path.
                denied = await client.post(
                    f"/xnobrain/api/runtime/v1/teams/{team['id']}/runs",
                    json={"task": "Synthetic task"},
                )
                self.assertEqual(denied.status_code, 409, denied.text)
                path = (
                    f"/xnobrain/api/runtime/v1/personal-delegated-executions/{team['id']}/pex_test"
                )
                denied = await client.post(path, json=self.payload())
                self.assertEqual(denied.status_code, 403, denied.text)
                result = await client.post(path, **self.signed("POST", path, self.payload()))
                self.assertEqual(result.status_code, 200, result.text)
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
                self.assertTrue(all(step["conversation_id"] is None for step in state["steps"]))
                self.assertEqual(len(service.repository.list_teams()), 1)
                self.assertEqual(service.repository.list_team_runs(team["id"]), [])
                # Restart reconciliation returns the durable result without replay.
                service.personal_delegated_executions = PersonalDelegatedExecutions(service)
                again = await client.post(path, **self.signed("POST", path, self.payload()))
                self.assertEqual(again.json()["data"]["status"], "completed")
                self.assertEqual(remote.call_count, 1)
                # Rollback disables new work but never strands existing receipts
                # or cancellation behind the feature gate.
                with patch.dict(
                    os.environ, {"FT_ENABLE_PERSONAL_ORG_WORKSPACE_EXPERIENCE": "false"}
                ):
                    recovered = await client.post(path, **self.signed("POST", path, self.payload()))
                    self.assertEqual(recovered.status_code, 200, recovered.text)
                    self.assertEqual(recovered.json()["data"]["status"], "completed")
                    for method in ("GET", "DELETE"):
                        receipt = await client.request(method, path, **self.signed(method, path))
                        self.assertEqual(
                            receipt.status_code, 200 if method == "GET" else 409, receipt.text
                        )
                    new_path = path.replace("pex_test", "pex_new")
                    denied = await client.post(
                        new_path, **self.signed("POST", new_path, self.payload())
                    )
                    self.assertEqual(denied.status_code, 404, denied.text)
                self.assertEqual(remote.call_count, 1)
                for file in (self.data_dir / "personal-delegated-executions").rglob("*"):
                    if file.is_file():
                        self.assertNotIn("a" * 64, file.read_text())
