"""Immutable conversation ownership API and persistence tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.repositories import StoreError
from xnobrain.trusted_context import (
    TRUSTED_CONVERSATION_CONTEXT_HEADER,
    TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    conversation_context_signature,
    encode_conversation_context,
    principal_signature,
)


class FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}


class ConversationOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        temporary = Path(self.temporary.name)
        self.root = temporary / "root"
        self.profiles = temporary / "profiles"
        self.root.mkdir()
        self.profiles.mkdir()
        (self.root / "config.yaml").write_text(
            yaml.safe_dump({"model": {"default": "auto"}}),
            encoding="utf-8",
        )
        self.token = "test-internal-token"
        self.environment = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": str(temporary / "data"),
                "RUNTIME_INCLUDE_PACKAGED_SKILLS": "false",
                "RUNTIME_INTERNAL_SERVICE_TOKEN": self.token,
            },
        )
        self.environment.start()
        app = FastAPI()
        composition = XNOBrainApplication(
            AgentManager(
                root_profile=self.root,
                profiles_root=self.profiles,
                legacy_agents_root=temporary / "legacy",
            ),
            GlobalConfigManager(root_profile=self.root),
            FakeRouter(),
        )
        composition.register(app)
        self.app = app
        self.service = composition.service

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def client(self):
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    def trusted_headers(
        self,
        subject: str = "user-1",
        organization: str = "org-1",
        context: dict | None = None,
    ):
        context = context or self.organization_context()
        encoded_context = encode_conversation_context(context)
        return {
            TRUSTED_SUBJECT_HEADER: subject,
            TRUSTED_ORGANIZATION_HEADER: organization,
            TRUSTED_SIGNATURE_HEADER: principal_signature(
                self.token,
                subject,
                organization_id=organization,
            ),
            TRUSTED_CONVERSATION_CONTEXT_HEADER: encoded_context,
            TRUSTED_CONVERSATION_CONTEXT_SIGNATURE_HEADER: (
                conversation_context_signature(
                    self.token,
                    subject,
                    "",
                    organization,
                    encoded_context,
                )
            ),
        }

    @staticmethod
    def organization_context() -> dict:
        return {
            "schema_version": 1,
            "id": "cctx-org-1",
            "owner_kind": "organization",
            "organization_id": "org-1",
            "payer_kind": "organization_sponsor",
            "sponsor_grant_id": "sgr-1",
            "membership_revision_at_create": 8,
            "policy_revision_at_create": 3,
            "state": "active",
        }

    async def test_create_list_detail_and_run_keep_durable_immutable_context(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                json={
                    "title": "Organization research",
                    "ownership_context": self.organization_context(),
                },
                headers=self.trusted_headers(),
            )
            self.assertEqual(created.status_code, 201, created.text)
            conversation = created.json()["data"]
            conversation_id = conversation["id"]
            self.assertEqual(conversation["ownership_context"], self.organization_context())

            listed = await client.get("/xnobrain/api/runtime/v1/sessions?agent=big-brother")
            detailed = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/detail?agent=big-brother"
            )
            with patch.object(
                self.service.conversation_runs,
                "start_run",
                new=AsyncMock(
                    return_value={
                        "id": "run_" + "a" * 32,
                        "ownership_context": self.organization_context(),
                    }
                ),
            ) as start_run:
                run = await client.post(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/runs?agent=big-brother",
                    json={"input": "Prepare the report"},
                )

        self.assertEqual(
            listed.json()["data"]["conversations"][0]["ownership_context"],
            self.organization_context(),
        )
        self.assertEqual(detailed.json()["data"]["ownership_context"], self.organization_context())
        self.assertEqual(run.json()["data"]["ownership_context"], self.organization_context())
        self.assertEqual(
            start_run.await_args.kwargs["ownership_context"], self.organization_context()
        )
        persisted = self.service.repository.get_conversation_context(self.root, conversation_id)
        self.assertEqual(persisted["actor_user_id"], "user-1")
        self.assertFalse(persisted["legacy_backfill"])

    async def test_legacy_conversation_is_backfilled_personal_on_read(self):
        raw = self.service.agents.create_conversation("big-brother", {"title": "Legacy personal"})[
            "conversation"
        ]
        async with self.client() as client:
            first = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{raw['id']}/detail?agent=big-brother"
            )
            second = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{raw['id']}/detail?agent=big-brother"
            )

        expected = {
            "schema_version": 1,
            "id": "personal",
            "owner_kind": "personal",
            "organization_id": None,
            "payer_kind": "personal",
            "sponsor_grant_id": None,
            "membership_revision_at_create": None,
            "policy_revision_at_create": None,
            "state": "active",
        }
        self.assertEqual(first.json()["data"]["ownership_context"], expected)
        self.assertEqual(second.json()["data"]["ownership_context"], expected)
        stored = self.service.repository.get_conversation_context(self.root, raw["id"])
        self.assertTrue(stored["legacy_backfill"])

    async def test_context_create_requires_signed_facade_context(self):
        async with self.client() as client:
            absent = await client.post(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                json={"ownership_context": self.organization_context()},
            )
            forged = await client.post(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                json={"ownership_context": self.organization_context()},
                headers={TRUSTED_SUBJECT_HEADER: "attacker"},
            )
            unverified_context = await client.post(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                json={"ownership_context": self.organization_context()},
                headers={
                    TRUSTED_SUBJECT_HEADER: "user-1",
                    TRUSTED_ORGANIZATION_HEADER: "org-1",
                    TRUSTED_SIGNATURE_HEADER: principal_signature(
                        self.token, "user-1", organization_id="org-1"
                    ),
                },
            )

        self.assertEqual(absent.status_code, 401, absent.text)
        self.assertEqual(forged.status_code, 401, forged.text)
        self.assertEqual(unverified_context.status_code, 403, unverified_context.text)
        self.assertEqual(
            unverified_context.json()["error"]["code"],
            "conversation_context_not_verified",
        )
        self.assertEqual(self.service.list_conversations("big-brother")["conversations"], [])

    async def test_run_rejects_caller_owner_or_payer_fields_before_dispatch(self):
        conversation = self.service.create_conversation("big-brother", {"title": "Personal"})
        conversation_id = conversation["id"]
        with patch.object(
            self.service.conversation_runs.agents,
            "chat_stream",
        ) as chat_stream:
            with self.assertRaisesRegex(Exception, "conflicts") as caught:
                await self.service.start_conversation_run(
                    "big-brother",
                    conversation_id,
                    {
                        "input": "forged sponsored request",
                        "payer_kind": "organization_sponsor",
                    },
                )
        self.assertEqual(caught.exception.code, "conversation_context_conflict")
        chat_stream.assert_not_called()

    def test_repository_rejects_symlinked_context_store(self):
        metadata = self.root / ".xnobrain"
        metadata.mkdir(exist_ok=True)
        outside = Path(self.temporary.name) / "outside-context"
        outside.mkdir()
        (metadata / "conversation-contexts").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(StoreError) as caught:
            self.service.repository.get_conversation_context(self.root, "session-one")
        self.assertEqual(caught.exception.code, "unsafe_conversation_context_store")

    async def test_team_scoped_sessions_filter_cleanly_and_child_sidecar_enforces_owner(self):
        async with self.client() as client:
            team = await client.post(
                "/xnobrain/api/runtime/v1/teams",
                json={"name": "FX Flow", "orchestrator_id": "big-brother"},
            )
            self.assertEqual(team.status_code, 201, team.text)
            team_id = team.json()["data"]["id"]

            headers = self.trusted_headers()
            s1 = await client.post(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                json={
                    "title": "FX Run 1",
                    "team_id": team_id,
                    "ownership_context": self.organization_context(),
                },
                headers=headers,
            )
            s_other = await client.post(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                json={
                    "title": "Direct Brain Chat",
                    "ownership_context": self.organization_context(),
                },
                headers=headers,
            )
            self.assertEqual(s1.status_code, 201, s1.text)
            self.assertEqual(s_other.status_code, 201, s_other.text)
            parent_id = s1.json()["data"]["id"]
            self.assertEqual(s1.json()["data"]["team_id"], team_id)

            filtered = await client.get(
                f"/xnobrain/api/runtime/v1/sessions?agent=big-brother&team_id={team_id}",
                headers=headers,
            )
            self.assertEqual(filtered.status_code, 200, filtered.text)
            self.assertEqual(
                [row["id"] for row in filtered.json()["data"]["conversations"]], [parent_id]
            )

            self.service.agents._create_session(
                self.root,
                "ses_sub_1",
                model="auto",
                title="Child worker session",
            )
            self.service.repository.put_conversation_run(
                {
                    "id": "run_" + "b" * 32,
                    "agent_id": "big-brother",
                    "conversation_id": parent_id,
                    "status": "running",
                    "created_at": 1.0,
                    "revision": 1,
                }
            )
            run_record = self.service.repository.get_conversation_run(
                "big-brother", parent_id, "run_" + "b" * 32
            )
            self.service.conversation_runs._append(
                run_record,
                {
                    "event": "message",
                    "data": {
                        "event": "delegation.worker.started",
                        "child_run_id": "child_1",
                        "subagent_id": "fx-worker",
                        "child_session_id": "ses_sub_1",
                        "task_index": 0,
                        "goal": "Analyze USDVND",
                    },
                },
            )

            all_listed = await client.get(
                "/xnobrain/api/runtime/v1/sessions?agent=big-brother",
                headers=headers,
            )
            self.assertNotIn(
                "ses_sub_1",
                [row["id"] for row in all_listed.json()["data"]["conversations"]],
            )

            child_messages = await client.get(
                "/xnobrain/api/runtime/v1/sessions/ses_sub_1/messages?agent=big-brother",
                headers=headers,
            )
            self.assertEqual(child_messages.status_code, 200, child_messages.text)

            intruder_headers = self.trusted_headers(subject="intruder-user")
            denied = await client.get(
                "/xnobrain/api/runtime/v1/sessions/ses_sub_1/messages?agent=big-brother",
                headers=intruder_headers,
            )
            self.assertEqual(denied.status_code, 403, denied.text)
            self.assertEqual(denied.json()["error"]["code"], "conversation_owner_forbidden")

            runs_res = await client.get(
                f"/xnobrain/api/runtime/v1/sessions/{parent_id}/runs?agent=big-brother",
                headers=headers,
            )
            self.assertEqual(runs_res.status_code, 200, runs_res.text)
            self.assertEqual(
                runs_res.json()["data"]["runs"][0]["children"][0]["child_session_id"],
                "ses_sub_1",
            )


if __name__ == "__main__":
    unittest.main()
