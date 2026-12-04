"""Task folder CRUD, team grouping, and bundled agent summary tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.services.personal_resource_definitions import team_definition


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}


class TaskFoldersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.root = base / "root"
        self.profiles = base / "profiles"
        self.data = base / "data"
        self.root.mkdir(parents=True)
        self.profiles.mkdir(parents=True)
        (self.root / "config.yaml").write_text(
            yaml.safe_dump({"model": {"provider": "custom:xnobrain", "default": "auto"}}),
            encoding="utf-8",
        )
        self.env = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": str(self.data),
                "RUNTIME_INCLUDE_PACKAGED_SKILLS": "false",
                "RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "",
            },
        )
        self.env.start()
        app = FastAPI()
        self.composition = XNOBrainApplication(
            AgentManager(
                root_profile=self.root,
                profiles_root=self.profiles,
                legacy_agents_root=base / "legacy-agents",
            ),
            GlobalConfigManager(root_profile=self.root),
            _FakeRouter(),
        )
        self.composition.register(app)
        self.app = app
        self.service = self.composition.service

    def tearDown(self) -> None:
        self.env.stop()
        self.temporary.cleanup()

    def client(self) -> AsyncClient:
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    async def test_crud_and_delete_ungroups_teams_safely(self) -> None:
        async with self.client() as client:
            analyst = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Quant Analyst"},
            )
            self.assertEqual(analyst.status_code, 201, analyst.text)
            analyst_id = analyst.json()["data"]["id"]

            created_folder = await client.post(
                "/xnobrain/api/runtime/v1/task-folders",
                json={"name": "  Nghiên cứu vĩ mô  "},
            )
            self.assertEqual(created_folder.status_code, 201, created_folder.text)
            folder = created_folder.json()["data"]["folder"]
            folder_id = folder["id"]
            self.assertEqual(folder["name"], "Nghiên cứu vĩ mô")
            self.assertEqual(created_folder.headers.get("cache-control"), "private, no-store")

            dup = await client.post(
                "/xnobrain/api/runtime/v1/task-folders",
                json={"name": "nghiên cứu vĩ mô"},
            )
            self.assertEqual(dup.status_code, 409, dup.text)

            bad = await client.post(
                "/xnobrain/api/runtime/v1/task-folders",
                json={"name": "bad\x00name"},
            )
            self.assertEqual(bad.status_code, 422, bad.text)

            team_a = await client.post(
                "/xnobrain/api/runtime/v1/teams",
                json={
                    "name": "Macro Report",
                    "orchestrator_id": "big-brother",
                    "members": [{"agent_id": analyst_id, "role": "analyst"}],
                    "folder_id": folder_id,
                    "department_id": "dept_macro",
                },
            )
            self.assertEqual(team_a.status_code, 201, team_a.text)
            team_a_data = team_a.json()["data"]
            self.assertEqual(team_a_data["folder_id"], folder_id)
            self.assertEqual(team_a_data["department_id"], "dept_macro")
            self.assertEqual(
                [item["id"] for item in team_a_data["bundled_agents"]],
                ["big-brother", analyst_id],
            )
            self.assertEqual(
                [item["title"] for item in team_a_data["bundled_agents"]],
                ["Brain", "Quant Analyst"],
            )

            team_b = await client.post(
                "/xnobrain/api/runtime/v1/teams",
                json={"name": "Ungrouped", "orchestrator_id": "big-brother"},
            )
            self.assertEqual(team_b.status_code, 201, team_b.text)

            listed_folders = await client.get("/xnobrain/api/runtime/v1/task-folders")
            self.assertEqual(listed_folders.status_code, 200)
            self.assertEqual(listed_folders.json()["data"]["folders"][0]["task_count"], 1)

            filtered_folder = await client.get(
                "/xnobrain/api/runtime/v1/teams", params={"folder_id": folder_id}
            )
            self.assertEqual([t["id"] for t in filtered_folder.json()["data"]], [team_a_data["id"]])

            filtered_dept = await client.get(
                "/xnobrain/api/runtime/v1/teams", params={"department_id": "dept_macro"}
            )
            self.assertEqual([t["id"] for t in filtered_dept.json()["data"]], [team_a_data["id"]])

            rev_before = team_definition(team_a_data["id"], team_a_data)["source_revision"]
            moved = await client.put(
                f"/xnobrain/api/runtime/v1/teams/{team_a_data['id']}",
                json={
                    "name": "Macro Report",
                    "orchestrator_id": "big-brother",
                    "members": [{"agent_id": analyst_id, "role": "analyst"}],
                    "folder_id": None,
                },
            )
            self.assertEqual(moved.status_code, 200, moved.text)
            self.assertNotIn("folder_id", moved.json()["data"])
            self.assertEqual(moved.json()["data"]["department_id"], "dept_macro")
            rev_after = team_definition(team_a_data["id"], moved.json()["data"])["source_revision"]
            self.assertEqual(rev_before, rev_after)

            reassigned = await client.put(
                f"/xnobrain/api/runtime/v1/teams/{team_a_data['id']}",
                json={
                    "name": "Macro Report",
                    "orchestrator_id": "big-brother",
                    "members": [{"agent_id": analyst_id, "role": "analyst"}],
                    "folder_id": folder_id,
                },
            )
            self.assertEqual(reassigned.json()["data"]["folder_id"], folder_id)

            renamed = await client.patch(
                f"/xnobrain/api/runtime/v1/task-folders/{folder_id}",
                json={"name": "Quant Research", "sort_order": 0},
            )
            self.assertEqual(renamed.status_code, 200, renamed.text)
            self.assertEqual(renamed.json()["data"]["folder"]["name"], "Quant Research")

            deleted = await client.delete(f"/xnobrain/api/runtime/v1/task-folders/{folder_id}")
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertEqual(deleted.json()["data"]["deleted"], True)

            after_delete_team = await client.get(
                f"/xnobrain/api/runtime/v1/teams/{team_a_data['id']}"
            )
            self.assertEqual(after_delete_team.status_code, 200)
            self.assertNotIn("folder_id", after_delete_team.json()["data"])
