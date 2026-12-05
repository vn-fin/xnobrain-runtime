"""Tests for portable organization-task-bundle-v1 export, inspect, and atomic import."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.repositories.base import StoreError
from xnobrain.services.citations import compute_task_bundle_digest
from xnobrain.services.portability_organization import (
    TASK_BUNDLE_SNAPSHOT_KIND,
    export_organization_task_bundle,
    import_organization_task_bundle,
    inspect_organization_task_bundle,
)
from xnobrain.trusted_context import (
    SNAPSHOT_OPERATION_HEADER,
    SNAPSHOT_SHA_HEADER,
    SNAPSHOT_SIGNATURE_HEADER,
    SNAPSHOT_SIZE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    principal_signature,
    snapshot_intent,
    snapshot_signature,
)


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}


class TaskBundlePortabilityTests(unittest.IsolatedAsyncioTestCase):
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
        self.token = "shared-snapshot-token"
        self.env = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": str(self.data),
                "RUNTIME_INCLUDE_PACKAGED_SKILLS": "false",
                "RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "",
                "RUNTIME_INTERNAL_SERVICE_TOKEN": self.token,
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

    def _signed_headers(
        self,
        method: str,
        path: str,
        *,
        subject: str = "user-1",
        tenant_id: str = "organization-org_1",
        organization_id: str = "org_1",
        sha256: str = "",
        size: str = "",
        operation_id: str = "",
    ) -> dict[str, str]:
        headers = {
            TRUSTED_SUBJECT_HEADER: subject,
            TRUSTED_TENANT_HEADER: tenant_id,
            TRUSTED_ORGANIZATION_HEADER: organization_id,
            TRUSTED_SIGNATURE_HEADER: principal_signature(
                self.token, subject, tenant_id, organization_id
            ),
            SNAPSHOT_SIGNATURE_HEADER: snapshot_signature(
                self.token,
                method,
                path,
                subject,
                tenant_id,
                organization_id,
                sha256,
                size,
                operation_id,
            ),
        }
        if sha256:
            headers[SNAPSHOT_SHA_HEADER] = sha256
            headers[SNAPSHOT_SIZE_HEADER] = size
            headers[SNAPSHOT_OPERATION_HEADER] = operation_id
        return headers

    def _seed_team_with_dirty_agent(self) -> tuple[str, str]:
        agent_id = "foreign-flow-desk"
        profile = self.service.repository.profile_path(agent_id)
        (profile / "skills" / "vn30").mkdir(parents=True)
        (profile / "workspace").mkdir(parents=True)
        (profile / "memories").mkdir(parents=True)
        (profile / "sessions").mkdir(parents=True)
        (profile / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "model": {
                        "default": "cc/claude-sonnet-4-5",
                        "base_url": "http://private-router",
                        "api_key": "sk-secret",
                    },
                    "providers": {"openai": {"api_key": "sk-secret"}},
                    "mcp_servers": {"private": {"token": "mcp-secret"}},
                }
            ),
            encoding="utf-8",
        )
        (profile / "agent.json").write_text(
            json.dumps({"display_name": "Foreign Flow Desk", "title": "Foreign Flow Desk"}),
            encoding="utf-8",
        )
        (profile / "HERMES.md").write_text("# Flow instructions", encoding="utf-8")
        (profile / "AGENTS.md").write_text("# Agent role", encoding="utf-8")
        (profile / "skills" / "vn30" / "SKILL.md").write_text("VN30 flow skill", encoding="utf-8")
        (profile / "workspace" / "template.txt").write_text(
            "secret-leak-value inside note", encoding="utf-8"
        )
        (profile / "memories" / "MEMORY.md").write_text("private memory", encoding="utf-8")
        (profile / "sessions" / "sess.json").write_text('{"chat":"private"}', encoding="utf-8")
        (profile / "state.db").write_bytes(b"sqlite-private")
        (profile / ".env").write_text("OPENAI_API_KEY=secret-leak-value\n", encoding="utf-8")

        team_id = "team-vn30"
        self.service.repository.put_team(
            {
                "id": team_id,
                "name": "VN30 Monitor",
                "orchestrator_id": "big-brother",
                "synthesis_agent_id": agent_id,
                "folder_id": "fld-personal-1",
                "members": [{"agent_id": agent_id, "role": "Flow analyst", "allowed_tools": []}],
                "workflow": [
                    {
                        "id": "step-1",
                        "agent_id": agent_id,
                        "role": "Flow analyst",
                        "task": "Analyze flows",
                    }
                ],
                "created_at": "2026-12-04T00:00:00Z",
                "updated_at": "2026-12-04T00:00:00Z",
            }
        )
        return team_id, agent_id

    def test_snapshot_intent_handles_task_bundle_routes(self) -> None:
        prefix = "/xnobrain/api/runtime/v1/community/snapshots/organization-task-bundle/"
        self.assertEqual(snapshot_intent("POST", prefix + "team-1/export"), "export")
        self.assertEqual(snapshot_intent("POST", prefix + "inspect"), "import")
        self.assertEqual(snapshot_intent("POST", prefix + "import"), "import")
        self.assertEqual(snapshot_intent("GET", prefix + "team-1/export"), "")
        self.assertEqual(snapshot_intent("POST", prefix + "a/b/export"), "")

    async def test_export_inspect_and_import_strip_secrets_and_remap_collisions(self) -> None:
        team_id, agent_id = self._seed_team_with_dirty_agent()
        owner = self.service.portability
        team = self.service.repository.get_team(team_id)
        expected_bundle_digest = compute_task_bundle_digest(
            team, portability=owner, repository=self.service.repository
        )

        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
            export_path = f"/xnobrain/api/runtime/v1/community/snapshots/organization-task-bundle/{team_id}/export"
            export_resp = await client.post(
                export_path,
                headers=self._signed_headers(
                    "POST", export_path, subject="author-1", tenant_id="personal-1", organization_id=""
                ),
            )
            self.assertEqual(export_resp.status_code, 200, export_resp.text)
            archive_bytes = export_resp.content
            archive_path = Path(self.temporary.name) / "exported.zip"
            archive_path.write_bytes(archive_bytes)
            sha = hashlib.sha256(archive_bytes).hexdigest()
            size = str(len(archive_bytes))

            with ZipFile(archive_path) as bundle:
                names = set(bundle.namelist())
                self.assertIn(f"teams/{team_id}.yaml", names)
                self.assertIn(f"profiles/{agent_id}/skills/vn30/SKILL.md", names)
                self.assertFalse(any("memories/" in n or "sessions/" in n for n in names))
                self.assertNotIn(f"profiles/{agent_id}/state.db", names)
                self.assertNotIn(f"profiles/{agent_id}/.env", names)
                manifest = json.loads(bundle.read("manifest.json"))
                self.assertEqual(manifest["snapshot_kind"], TASK_BUNDLE_SNAPSHOT_KIND)
                self.assertEqual(manifest["bundle_digest"], expected_bundle_digest)
                exported_cfg = yaml.safe_load(bundle.read(f"profiles/{agent_id}/config.yaml"))
                self.assertNotIn("providers", exported_cfg)
                self.assertNotIn("mcp_servers", exported_cfg)
                self.assertNotIn("api_key", exported_cfg.get("model", {}))
                self.assertNotIn(
                    b"secret-leak-value",
                    bundle.read(f"profiles/{agent_id}/workspace/template.txt"),
                )

            inspect_path = "/xnobrain/api/runtime/v1/community/snapshots/organization-task-bundle/inspect"
            inspect_resp = await client.post(
                inspect_path,
                content=archive_bytes,
                headers={
                    **self._signed_headers(
                        "POST",
                        inspect_path,
                        sha256=sha,
                        size=size,
                        operation_id="insp-1",
                    ),
                    "Content-Type": "application/zip",
                },
            )
            self.assertEqual(inspect_resp.status_code, 200, inspect_resp.text)
            inspected = inspect_resp.json()["data"]
            self.assertTrue(inspected["valid"])
            self.assertEqual(inspected["collisions"], {"team": True, "agents": [agent_id]})
            self.assertNotEqual(inspected["remapped_team_id"], team_id)
            self.assertNotEqual(inspected["remapped_agents"][agent_id], agent_id)

            import_path = "/xnobrain/api/runtime/v1/community/snapshots/organization-task-bundle/import"
            import_resp = await client.post(
                import_path,
                content=archive_bytes,
                headers={
                    **self._signed_headers(
                        "POST",
                        import_path,
                        sha256=sha,
                        size=size,
                        operation_id="imp-op-1",
                    ),
                    "Content-Type": "application/zip",
                    "X-XNOBrain-Department-Id": "team_dept_quant",
                },
            )
            self.assertEqual(import_resp.status_code, 201, import_resp.text)
            imported = import_resp.json()["data"]
            new_team_id = imported["team_id"]
            new_agent_id = imported["agent_id_mappings"][agent_id]
            self.assertNotEqual(new_team_id, team_id)
            self.assertNotEqual(new_agent_id, agent_id)
            self.assertEqual(imported["department_id"], "team_dept_quant")

            stored_team = self.service.repository.get_team(new_team_id)
            self.assertEqual(stored_team["department_id"], "team_dept_quant")
            self.assertIsNone(stored_team.get("folder_id"))
            self.assertEqual(stored_team["orchestrator_id"], "big-brother")
            self.assertEqual(stored_team["synthesis_agent_id"], new_agent_id)
            self.assertEqual(stored_team["members"][0]["agent_id"], new_agent_id)
            self.assertEqual(stored_team["workflow"][0]["agent_id"], new_agent_id)
            self.assertTrue((self.service.repository.profile_path(new_agent_id) / "HERMES.md").is_file())

    def test_corrupt_archive_rejected_and_rolled_back(self) -> None:
        team_id, agent_id = self._seed_team_with_dirty_agent()
        export_zip = Path(self.temporary.name) / "clean.zip"
        export_organization_task_bundle(
            self.service.portability,
            team_id,
            export_zip,
            owner=self.service.portability.owner_record
            and type("Owner", (), {"subject": "u1"})(),
        )
        corrupt_zip = Path(self.temporary.name) / "corrupt.zip"
        with ZipFile(export_zip, "r") as src, ZipFile(corrupt_zip, "w") as dst:
            for item in src.infolist():
                payload = src.read(item.filename)
                if item.filename.endswith("HERMES.md"):
                    payload = b"tampered-content"
                dst.writestr(item.filename, payload)

        corrupt_digest = hashlib.sha256(corrupt_zip.read_bytes()).hexdigest()
        before_profiles = set(self.profiles.iterdir())
        before_teams = {t["id"] for t in self.service.repository.list_teams()}
        with self.assertRaises(StoreError) as ctx:
            import_organization_task_bundle(
                self.service.portability,
                corrupt_zip,
                operation_id="corrupt-op-1",
                digest=corrupt_digest,
                recipient="user-1\x00organization-org_1\x00org_1",
                department_id="team_dept_quant",
            )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "bundle_rejected")
        self.assertEqual(set(self.profiles.iterdir()), before_profiles)
        self.assertEqual({t["id"] for t in self.service.repository.list_teams()}, before_teams)
        self.assertIn(agent_id, {p.name for p in self.profiles.iterdir()})
