"""Contract tests for the unified FastAPI composition and file persistence."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.defaults import (
    BRAIN_AGENT_ID,
    BRAIN_APPROVAL_DEFAULT_MARKER,
    BRAIN_MODEL_DEFAULT_MARKER,
    BRAIN_NATIVE_TOOLSETS,
    BRAIN_SKILL_CATEGORY,
    BRAIN_SKILL_ID,
    LEGACY_BRAIN_SKILL_CATEGORY,
    LEGACY_BRAIN_SKILL_ID,
)
from xnobrain.integrations import AgentManager, GlobalConfigManager, LLMRouterAPIError
from xnobrain.services import ServiceError
from xnobrain.services.workspace_preview import WorkspacePreview
from xnobrain.services.workspace_upload import WORKSPACE_UPLOAD_CHUNK_BYTES
from xnobrain.trusted_context import (
    CHANNEL_MANAGE_AGENT_HEADER,
    CHANNEL_MANAGE_SIGNATURE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    principal_signature,
)


class FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}


class StudioFastAPITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "root"
        self.profiles = Path(self.temporary.name) / "profiles"
        self.root.mkdir(parents=True)
        self.profiles.mkdir(parents=True)
        (self.root / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "model": {"provider": "custom:xnobrain", "default": "auto"},
                    "providers": {},
                    "agent": {"reasoning_effort": "medium"},
                    "approvals": {"mode": "manual"},
                    "terminal": {"backend": "local"},
                }
            ),
            encoding="utf-8",
        )
        self.environment = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": self.temporary.name,
                # Unit profiles must not inherit the source container's packaged
                # Hermes catalog; tests add only the skills they assert below.
                "RUNTIME_INCLUDE_PACKAGED_SKILLS": "false",
                "HERMES_INSTALL_DIR": "",
                "HERMES_BUNDLED_SKILLS": "",
                "RUNTIME_ACCOUNTING_MODE": "legacy",
                "RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "",
            },
        )
        self.environment.start()
        app = FastAPI()
        composition = XNOBrainApplication(
            AgentManager(
                root_profile=self.root,
                profiles_root=self.profiles,
                legacy_agents_root=Path(self.temporary.name) / "legacy-agents",
            ),
            GlobalConfigManager(root_profile=self.root),
            FakeRouter(),
        )
        composition.register(app)
        self.composition = composition
        self.app = app

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def client(self):
        return AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    async def test_build_sha_returns_artifact_identity_in_envelope(self):
        with patch("xnobrain.services.system.read_build_sha", return_value="a" * 40):
            async with self.client() as client:
                response = await client.get("/xnobrain/api/runtime/v1/sha")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertEqual(response.json()["data"], {"sha": "a" * 40})

    async def test_session_compaction_is_a_dedicated_action(self):
        result = {
            "conversation_id": "session-one",
            "before_tokens": 84_000,
            "after_tokens": 29_000,
            "messages_before": 18,
            "messages_after": 6,
            "in_place": True,
        }
        with patch.object(
            self.composition.service.agents,
            "compact_conversation",
            new=AsyncMock(return_value=result),
        ) as compact:
            async with self.client() as client:
                response = await client.post(
                    "/xnobrain/api/runtime/v1/sessions/session-one/compact?agent=big-brother",
                    json={"focus": "API decisions"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"], result)
        compact.assert_awaited_once_with(
            "big-brother",
            "session-one",
            focus="API decisions",
        )

    async def test_default_agent_noop_restart_preserves_checkpoint_files(self):
        await self.composition.service.ensure_default_agent()
        paths = [self.root / "agent.json", self.root / "profiles.yaml"]
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        with patch("xnobrain.services.agents.time.time", return_value=2000000000):
            await self.composition.service.ensure_default_agent()
        self.assertEqual(
            {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}, before
        )
        self.composition.service.agents.update_profile_registry(
            BRAIN_AGENT_ID, description="Changed by the user"
        )
        self.assertNotEqual((self.root / "profiles.yaml").read_bytes(), before[paths[1]][0])

    async def test_brain_bootstrap_aliases_root_profile_and_is_idempotent(self):
        enabled = self.root / "skills" / "enabled-default" / "SKILL.md"
        disabled = self.root / "skills" / "disabled-default" / "SKILL.md"
        enabled.parent.mkdir(parents=True)
        disabled.parent.mkdir(parents=True)
        enabled.write_text(
            "---\nname: enabled-default\ndescription: Enabled by default\n---\n",
            encoding="utf-8",
        )
        disabled.write_text(
            "---\nname: disabled-default\ndescription: Disabled by default\n---\n",
            encoding="utf-8",
        )
        config = yaml.safe_load((self.root / "config.yaml").read_text(encoding="utf-8"))
        config["skills"] = {"disabled": ["disabled-default"], "write_approval": True}
        (self.root / "config.yaml").write_text(
            yaml.safe_dump(config, sort_keys=False),
            encoding="utf-8",
        )

        # Existing workspaces pick up the current product name at startup.
        (self.root / "agent.json").write_text(
            '{"display_name":"Big Brother","title":"Big Brother"}', encoding="utf-8"
        )
        async with self.app.router.lifespan_context(self.app):
            first = self.composition.service.get_agent(BRAIN_AGENT_ID)
        required = self.root / "plugins" / "xnobrain-runtime-updates" / "plugin.yaml"
        self.assertTrue(required.is_file())

        profile_config_path = self.root / "config.yaml"
        migrated_config = yaml.safe_load(profile_config_path.read_text(encoding="utf-8"))
        migrated_config["platform_toolsets"]["api_server"].append("xnobrain-control")
        migrated_config["approvals"]["mode"] = "manual"
        migrated_config["model"]["default"] = "pinned-before-model-default"
        migrated_config["xnobrain"].pop(BRAIN_APPROVAL_DEFAULT_MARKER)
        migrated_config["xnobrain"].pop(BRAIN_MODEL_DEFAULT_MARKER)
        profile_config_path.write_text(
            yaml.safe_dump(migrated_config, sort_keys=False),
            encoding="utf-8",
        )
        second = await self.composition.service.ensure_default_agent()
        migrated_config = yaml.safe_load(profile_config_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated_config["approvals"]["mode"], "off")
        self.assertFalse(migrated_config["skills"]["write_approval"])
        self.assertFalse(migrated_config["memory"]["write_approval"])
        self.assertEqual(migrated_config["model"]["default"], "auto")

        migrated_config["approvals"]["mode"] = "manual"
        migrated_config["model"]["default"] = "user-selected-model"
        profile_config_path.write_text(
            yaml.safe_dump(migrated_config, sort_keys=False),
            encoding="utf-8",
        )
        third = await self.composition.service.ensure_default_agent()

        self.assertEqual(first["id"], BRAIN_AGENT_ID)
        self.assertEqual(second["display_name"], "Brain")
        self.assertEqual(third["config"]["approval_mode"], "on")
        self.assertEqual(third["config"]["model"], "user-selected-model")
        agents = self.composition.service.list_agents()
        self.assertEqual(agents[0]["id"], BRAIN_AGENT_ID)
        self.assertEqual(
            sum(item["id"] == BRAIN_AGENT_ID for item in agents),
            1,
        )
        skills = {
            item["skill_id"]: item["enabled"]
            for item in self.composition.service.list_skills(BRAIN_AGENT_ID)
        }
        self.assertEqual(
            skills,
            {
                "brain-control": True,
                "brain-integrations": True,
                "disabled-default": False,
                "enabled-default": True,
            },
        )
        self.assertTrue(
            (self.root / "skills" / BRAIN_SKILL_CATEGORY / BRAIN_SKILL_ID / "SKILL.md").is_file()
        )
        self.assertNotIn(
            "brain-control",
            {item["skill_id"] for item in self.composition.service.list_default_skills()},
        )
        self.assertFalse((self.profiles / BRAIN_AGENT_ID).exists())
        self.assertEqual(first["metadata"]["display_name"], "Brain")
        self.assertEqual(
            self.composition.service.agents.describe_agent("default")["name"],
            BRAIN_AGENT_ID,
        )
        self.assertEqual(
            self.composition.service.agents.describe_agent("Big Brother")["name"],
            BRAIN_AGENT_ID,
        )
        self.assertEqual(
            self.composition.service.agents.describe_agent("Brain")["name"],
            BRAIN_AGENT_ID,
        )
        self.assertEqual(
            self.composition.service.agents.describe_agent("Brain")["name"],
            BRAIN_AGENT_ID,
        )
        profile_config = yaml.safe_load(profile_config_path.read_text(encoding="utf-8"))
        self.assertIn("kanban", profile_config["toolsets"])
        self.assertEqual(
            set(profile_config["platform_toolsets"]["api_server"]),
            set(BRAIN_NATIVE_TOOLSETS),
        )
        self.assertEqual(profile_config["approvals"]["mode"], "manual")
        self.assertFalse(profile_config["platforms"]["api_server"]["enabled"])
        self.assertTrue(profile_config["xnobrain"][BRAIN_APPROVAL_DEFAULT_MARKER])
        self.assertTrue(profile_config["xnobrain"][BRAIN_MODEL_DEFAULT_MARKER])
        with self.assertRaises(ServiceError) as protected:
            self.composition.service.delete_agent(BRAIN_AGENT_ID)
        self.assertEqual(protected.exception.code, "protected_agent")

        from hermes_cli.tools_config import _get_platform_tools

        enabled_toolsets = _get_platform_tools(profile_config, "api_server")
        self.assertTrue(set(BRAIN_NATIVE_TOOLSETS).issubset(enabled_toolsets))
        self.assertNotIn("xnobrain-control", enabled_toolsets)

        installed = await self.composition.service.install_skill(
            BRAIN_AGENT_ID,
            {
                "skill_id": "global-from-brain",
                "content": ("---\nname: global-from-brain\ndescription: Root skill\n---\n"),
            },
        )
        self.assertTrue(
            (self.root / "skills" / "custom" / "global-from-brain" / "SKILL.md").is_file()
        )
        self.assertIn(
            "global-from-brain",
            {item["skill_id"] for item in installed},
        )
        self.assertFalse(
            next(item["enabled"] for item in installed if item["skill_id"] == "global-from-brain")
        )
        self.assertIn(
            "global-from-brain",
            {item["skill_id"] for item in self.composition.service.list_default_skills()},
        )

        custom = self.composition.service.create_agent({"display_name": "Worker"})
        custom_skill_ids = {
            item["skill_id"] for item in self.composition.service.list_skills(custom["id"])
        }
        self.assertNotIn("brain-control", custom_skill_ids)
        self.assertNotIn("global-from-brain", custom_skill_ids)

    async def test_brain_bootstrap_retires_legacy_control_skill(self):
        legacy_paths = (
            self.root / "skills" / LEGACY_BRAIN_SKILL_CATEGORY / LEGACY_BRAIN_SKILL_ID,
            self.root / "skills" / "custom" / LEGACY_BRAIN_SKILL_ID,
        )
        for legacy in legacy_paths:
            (legacy / "agents").mkdir(parents=True)
            (legacy / "SKILL.md").write_text(
                f"---\nname: {LEGACY_BRAIN_SKILL_ID}\ndescription: Former control\n---\n",
                encoding="utf-8",
            )
            (legacy / "agents" / "openai.yaml").write_text("interface: {}\n", encoding="utf-8")

        await self.composition.service.ensure_default_agent()
        archives = sorted((self.root / "snapshots" / "migrations").iterdir())
        await self.composition.service.ensure_default_agent()

        skills_root = self.root / "skills"
        bundled = (
            Path(__file__).resolve().parents[1] / "assets" / "skills" / BRAIN_SKILL_ID / "SKILL.md"
        ).read_text(encoding="utf-8")
        installed = skills_root / BRAIN_SKILL_CATEGORY / BRAIN_SKILL_ID / "SKILL.md"
        self.assertEqual(installed.read_text(encoding="utf-8"), bundled)
        for legacy in legacy_paths:
            self.assertFalse(legacy.exists())
        self.assertFalse((skills_root / LEGACY_BRAIN_SKILL_CATEGORY).exists())
        # The former installs are archived once, outside the skills tree.
        self.assertEqual(len(archives), 2)
        self.assertTrue(
            all(path.name.startswith(f"legacy-{LEGACY_BRAIN_SKILL_ID}-") for path in archives)
        )
        self.assertEqual(sorted((self.root / "snapshots" / "migrations").iterdir()), archives)
        root_skills = {
            item["skill_id"]: item["enabled"]
            for item in self.composition.service.list_skills(BRAIN_AGENT_ID)
        }
        self.assertTrue(root_skills[BRAIN_SKILL_ID])
        self.assertNotIn(LEGACY_BRAIN_SKILL_ID, root_skills)

    async def test_legacy_control_skill_stays_protected_from_named_profiles(self):
        legacy = self.root / "skills" / LEGACY_BRAIN_SKILL_CATEGORY / "stale-control"
        legacy.mkdir(parents=True)
        (legacy / "SKILL.md").write_text(
            f"---\nname: {LEGACY_BRAIN_SKILL_ID}\ndescription: Former control\n---\n",
            encoding="utf-8",
        )
        custom = self.composition.service.create_agent({"display_name": "Worker"})
        profile_skills = self.profiles / custom["id"] / "skills"
        self.assertFalse((profile_skills / LEGACY_BRAIN_SKILL_CATEGORY).exists())
        self.assertNotIn(
            LEGACY_BRAIN_SKILL_ID,
            {item["skill_id"] for item in self.composition.service.list_default_skills()},
        )
        for skill_id in (BRAIN_SKILL_ID, LEGACY_BRAIN_SKILL_ID):
            with self.subTest(skill_id=skill_id):
                with self.assertRaises(ServiceError) as install:
                    await self.composition.service.install_skill(
                        custom["id"],
                        {
                            "skill_id": skill_id,
                            "content": f"---\nname: {skill_id}\ndescription: Copy\n---\n",
                        },
                    )
                self.assertEqual(install.exception.code, "protected_skill")
                with self.assertRaises(ServiceError) as remove:
                    self.composition.service.remove_skill(custom["id"], skill_id)
                self.assertEqual(remove.exception.code, "protected_skill")
        self.assertFalse(
            any(
                path.parent.name in {BRAIN_SKILL_ID, LEGACY_BRAIN_SKILL_ID}
                for path in profile_skills.rglob("SKILL.md")
            )
        )

    def test_brain_name_alias_yields_to_an_existing_named_profile(self):
        service = self.composition.service
        self.assertTrue(service._is_brain("Brain"))
        self.assertEqual(service.agents._agent_name("brain"), BRAIN_AGENT_ID)
        (self.profiles / "brain").mkdir()
        self.assertFalse(service._is_brain("brain"))
        self.assertEqual(service.agents._agent_name("brain"), "brain")
        self.assertTrue(service._is_brain("Big Brother"))

    async def test_brain_migrates_legacy_named_profile_data_to_root(self):
        legacy = self.profiles / BRAIN_AGENT_ID
        (legacy / "workspace").mkdir(parents=True)
        (legacy / "agent.json").write_text(
            json.dumps({"name": BRAIN_AGENT_ID}),
            encoding="utf-8",
        )
        legacy_skill = legacy / "skills" / "custom" / "legacy-installed" / "SKILL.md"
        legacy_skill.parent.mkdir(parents=True)
        legacy_skill.write_text(
            "---\nname: legacy-installed\ndescription: Legacy skill\n---\n",
            encoding="utf-8",
        )
        manager = self.composition.service.agents
        manager._initialize_state_db(legacy)
        manager._create_session(
            legacy,
            "legacy-brain-conversation",
            model="auto",
            title="Legacy conversation",
        )
        with sqlite3.connect(legacy / "state.db") as connection:
            connection.execute(
                """
                INSERT INTO messages (session_id, role, content, timestamp)
                VALUES (?, ?, ?, ?)
                """,
                (
                    "legacy-brain-conversation",
                    "user",
                    "Preserved legacy message",
                    1.0,
                ),
            )
            connection.commit()

        async with self.app.router.lifespan_context(self.app):
            migrated = self.composition.service.get_conversation(
                BRAIN_AGENT_ID,
                "legacy-brain-conversation",
            )

        self.assertTrue(
            (self.root / "skills" / "custom" / "legacy-installed" / "SKILL.md").is_file()
        )
        self.assertEqual(
            migrated["messages"][0]["content"],
            "Preserved legacy message",
        )
        self.assertTrue(legacy.is_dir())
        self.assertTrue(any((self.root / "snapshots" / "migrations").glob("*.db")))

    async def test_health_identifies_fastapi_database_free_runtime(self):
        async with self.client() as client:
            response = await client.get("/xnobrain/api/runtime/v1/health")
            router_response = await client.get("/xnobrain/api/runtime/v1/health/provider-runtime")
            deployment_response = await client.get("/xnobrain/api/runtime/v1/system/deployment")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["api"], "fastapi")
        self.assertEqual(router_response.status_code, 200)
        self.assertTrue(router_response.json()["data"]["available"])
        deployment = deployment_response.json()["data"]
        self.assertFalse(deployment["database"])

    async def test_llm_router_health_reports_dependency_failure(self):
        self.composition.service.router.list_models = AsyncMock(
            side_effect=LLMRouterAPIError("connection refused", status=503)
        )
        async with self.client() as client:
            response = await client.get("/xnobrain/api/runtime/v1/health/provider-runtime")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json()["error"]["code"],
            "provider_runtime_unavailable",
        )

    def test_existing_profile_model_is_migrated_to_auto_once(self):
        profile = self.profiles / "legacy-model"
        profile.mkdir()
        config_path = profile / "config.yaml"
        config_path.write_text(
            yaml.safe_dump({"model": {"default": "pinned-old-model"}}),
            encoding="utf-8",
        )

        self.composition.service._ensure_existing_write_approval_defaults()
        migrated = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["model"]["default"], "auto")
        self.assertEqual(migrated["approvals"]["mode"], "off")
        self.assertFalse(migrated["skills"]["write_approval"])
        self.assertFalse(migrated["memory"]["write_approval"])
        self.assertTrue(migrated["xnobrain"][BRAIN_MODEL_DEFAULT_MARKER])

        migrated["model"]["default"] = "user-selected-model"
        config_path.write_text(
            yaml.safe_dump(migrated, sort_keys=False),
            encoding="utf-8",
        )
        self.composition.service._ensure_existing_write_approval_defaults()
        preserved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertEqual(preserved["model"]["default"], "user-selected-model")
        self.assertTrue(
            self.composition.service.repository.list_snapshots("legacy-model", "config")
        )

    async def test_local_only_deployment_has_no_enterprise_proxy_routes(self):
        with patch.dict(os.environ, {"ENTERPRISE_API_URL": "https://control.example.test"}):
            async with self.client() as client:
                deployment = await client.get("/xnobrain/api/runtime/v1/system/deployment")
                dashboard = await client.get("/xnobrain/api/runtime/v1/dashboard/overview")
                skills = await client.get("/xnobrain/api/runtime/v1/skills")
                device = await client.get("/xnobrain/api/runtime/v1/device")

        self.assertEqual(deployment.status_code, 200, deployment.text)
        self.assertEqual(
            deployment.json()["data"],
            {
                "mode": "local",
                "runtime": "agent-fastapi",
                "runtime_transport": "in-process",
                "database": False,
            },
        )
        self.assertEqual(
            [dashboard.status_code, skills.status_code, device.status_code], [404, 404, 404]
        )

    async def test_sandbox_detail_reports_only_important_runtime_usage(self):
        async with self.client() as client:
            response = await client.get("/xnobrain/api/runtime/v1/sandboxes/detail")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()["data"]
        self.assertEqual(detail["info"]["type"], "container")
        self.assertIn("cpu_percent", detail["metrics"])
        self.assertIn("memory_bytes", detail["metrics"])
        self.assertIn("disk_usage_bytes", detail["metrics"])
        self.assertIn("net_rx_bytes", detail["metrics"])
        self.assertTrue(detail["health"]["healthy"])
        self.assertNotIn("top_processes", json.dumps(detail))

    async def test_sandbox_detail_stream_emits_an_immediate_stats_event(self):
        class ConnectedRequest:
            async def is_disconnected(self):
                return False

        with patch("xnobrain.handlers.streaming.asyncio.sleep", new=AsyncMock()) as sleep:
            response = await self.composition.handlers.sandbox_detail_stream(ConnectedRequest())
            event = await anext(response.body_iterator)
            next_event = await anext(response.body_iterator)
            await response.body_iterator.aclose()

        self.assertEqual(response.media_type, "text/event-stream")
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        sleep.assert_awaited_once_with(1)
        self.assertIn("id: 1\n", next_event)
        self.assertIn("event: stats\n", event)
        payload = json.loads(event.split("data: ", 1)[1])
        self.assertIn("cpu_percent", payload["metrics"])
        self.assertNotIn("top_processes", event)

    async def test_default_profile_installs_skill_from_url_without_returning_command_output(self):
        source = "https://example.com/office-helper/SKILL.md"
        control = self.root / "skills" / BRAIN_SKILL_CATEGORY / BRAIN_SKILL_ID / "SKILL.md"
        control.parent.mkdir(parents=True)
        control.write_text(
            f"---\nname: {BRAIN_SKILL_ID}\ndescription: Private control\n---\n",
            encoding="utf-8",
        )

        async def install_from_url(_command, *, timeout_seconds):
            self.assertGreater(timeout_seconds, 0)
            skill = self.root / "skills" / "custom" / "office-helper" / "SKILL.md"
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text(
                "---\nname: office-helper\ndescription: Helps with office files\n---\n",
                encoding="utf-8",
            )
            return {"exit_code": 0, "stdout": "internal installer output", "stderr": ""}

        self.composition.service.config._run_command = AsyncMock(side_effect=install_from_url)
        async with self.client() as client:
            response = await client.post(
                "/xnobrain/api/runtime/v1/agents-skills", json={"source": source}
            )
        self.assertEqual(response.status_code, 201, response.text)
        data = response.json()["data"]
        self.assertEqual([item["skill_id"] for item in data], ["office-helper"])
        self.assertFalse(data[0]["enabled"])
        self.assertEqual(data[0]["relative_path"], "custom/office-helper")
        self.assertNotIn("internal installer output", response.text)
        command = self.composition.service.config._run_command.await_args.args[0]
        self.assertEqual(command[1:4], ["skills", "install", source])
        self.assertIn(
            ["--category", "custom"],
            [command[index : index + 2] for index in range(len(command) - 1)],
        )
        snapshots = list((self.root / "snapshots" / "skills").rglob("*.md"))
        self.assertEqual(len(snapshots), 1)

    async def test_default_skill_toggle_controls_which_skills_new_profiles_copy(self):
        control = self.root / "skills" / BRAIN_SKILL_CATEGORY / BRAIN_SKILL_ID / "SKILL.md"
        control.parent.mkdir(parents=True)
        control.write_text(
            f"---\nname: {BRAIN_SKILL_ID}\ndescription: Private control\n---\n",
            encoding="utf-8",
        )
        for skill_id in ("enabled-skill", "disabled-skill"):
            skill = self.root / "skills" / skill_id / "SKILL.md"
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text(
                f"---\nname: {skill_id}\ndescription: {skill_id}\n---\n",
                encoding="utf-8",
            )

        async with self.client() as client:
            toggled = await client.patch(
                "/xnobrain/api/runtime/v1/agents-skills/disabled-skill",
                json={"enabled": False},
            )
            protected = await client.patch(
                f"/xnobrain/api/runtime/v1/agents-skills/{BRAIN_SKILL_ID}",
                json={"enabled": False},
            )
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Enabled Skills Only"},
            )

        self.assertEqual(toggled.status_code, 200, toggled.text)
        states = {item["skill_id"]: item["enabled"] for item in toggled.json()["data"]}
        self.assertEqual(states, {"disabled-skill": False, "enabled-skill": True})
        self.assertEqual(protected.status_code, 403, protected.text)
        self.assertEqual(created.status_code, 201, created.text)
        agent_id = created.json()["data"]["id"]
        profile_skills = self.profiles / agent_id / "skills"
        self.assertTrue((profile_skills / "enabled-skill" / "SKILL.md").is_file())
        self.assertFalse((profile_skills / "disabled-skill").exists())
        self.assertFalse((profile_skills / BRAIN_SKILL_CATEGORY).exists())
        self.assertFalse(
            any(path.parent.name == BRAIN_SKILL_ID for path in profile_skills.rglob("SKILL.md"))
        )
        profile_config = yaml.safe_load(
            (self.profiles / agent_id / "config.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(profile_config["skills"]["disabled"], [])
        self.assertEqual(len(list((self.root / "snapshots" / "config").glob("*.yaml"))), 1)

    async def test_common_skill_sync_previews_and_applies_full_directories_safely(self):
        enabled = self.root / "skills" / "office" / "shared"
        disabled = self.root / "skills" / "office" / "retired"
        enabled.mkdir(parents=True)
        disabled.mkdir(parents=True)
        (enabled / "SKILL.md").write_text(
            "---\nname: shared\ndescription: Common source\n---\n",
            encoding="utf-8",
        )
        (enabled / "assets").mkdir()
        (enabled / "assets" / "template.txt").write_text("full payload", encoding="utf-8")
        (disabled / "SKILL.md").write_text("---\nname: retired\n---\n", encoding="utf-8")

        async with self.client() as client:
            toggle = await client.patch(
                "/xnobrain/api/runtime/v1/agents-skills/retired",
                json={"enabled": False},
            )
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"name": "Sync Target"},
            )
        self.assertEqual(toggle.status_code, 200, toggle.text)
        agent_id = created.json()["data"]["id"]
        profile = self.profiles / agent_id

        shared_copy = profile / "skills" / "office" / "shared"
        (shared_copy / "SKILL.md").write_text(
            "---\nname: shared\ndescription: Outdated copy\n---\n",
            encoding="utf-8",
        )
        private = profile / "skills" / "custom" / "private-tool"
        private.mkdir(parents=True)
        (private / "SKILL.md").write_text("---\nname: private-tool\n---\n", encoding="utf-8")
        retired_copy = profile / "skills" / "custom" / "retired"
        retired_copy.mkdir(parents=True)
        (retired_copy / "SKILL.md").write_text("---\nname: retired\n---\n", encoding="utf-8")
        profile_config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
        profile_config.setdefault("skills", {})["disabled"] = ["private-tool"]
        (profile / "config.yaml").write_text(yaml.safe_dump(profile_config), encoding="utf-8")

        async with self.client() as client:
            preview_response = await client.post(
                "/xnobrain/api/runtime/v1/agents-skills/sync/preview",
                json={"agent_ids": [agent_id]},
            )
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()["data"]
        plan = preview["agents"][0]
        self.assertEqual(plan["updated"], ["shared"])
        self.assertEqual(plan["removed"], ["retired"])
        self.assertEqual(plan["preserved"], ["private-tool"])

        async with self.client() as client:
            applied_response = await client.post(
                "/xnobrain/api/runtime/v1/agents-skills/sync",
                json={
                    "agent_ids": [agent_id],
                    "expected_source_revision": preview["source_revision"],
                },
            )
        self.assertEqual(applied_response.status_code, 200, applied_response.text)
        applied = applied_response.json()["data"]
        self.assertEqual(applied["status"], "completed")
        self.assertEqual((shared_copy / "assets" / "template.txt").read_text(), "full payload")
        self.assertTrue((private / "SKILL.md").is_file())
        self.assertFalse(retired_copy.exists())
        synced_config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(synced_config["skills"]["disabled"], ["private-tool"])

        (enabled / "assets" / "template.txt").write_text("changed", encoding="utf-8")
        async with self.client() as client:
            stale = await client.post(
                "/xnobrain/api/runtime/v1/agents-skills/sync",
                json={
                    "agent_ids": [agent_id],
                    "expected_source_revision": preview["source_revision"],
                },
            )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["error"]["code"], "skills_sync_stale")

    async def test_agent_responses_include_workspace_path_for_chat_references(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "File References"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            profile = created.json()["data"]
            expected = str(self.profiles / profile["id"] / "workspace")
            self.assertEqual(profile["workspace_path"], expected)
            detail = await client.get(f"/xnobrain/api/runtime/v1/agents/{profile['id']}/detail")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["data"]["workspace_path"], expected)
            listed = await client.get("/xnobrain/api/runtime/v1/agents")
            paths = {item["id"]: item["workspace_path"] for item in listed.json()["data"]}
            self.assertEqual(paths[profile["id"]], expected)
            self.assertEqual(paths[BRAIN_AGENT_ID], str(self.root / "workspace"))

    async def test_profile_registry_uses_slug_ids_and_display_names(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={
                    "display_name": "Research Lead",
                    "description": "Coordinates research workflows.",
                },
            )
        self.assertEqual(created.status_code, 201, created.text)
        profile = created.json()["data"]
        self.assertEqual(profile["id"], "research-lead")
        self.assertNotEqual(profile["id"], "Research Lead")
        self.assertEqual(profile["name"], "Research Lead")
        self.assertEqual(profile["display_name"], "Research Lead")
        self.assertNotIn("provider", profile["config"])
        self.assertNotIn("profile_path", profile["metadata"])
        self.assertNotIn("workspace_path", profile["metadata"])
        self.assertEqual(
            profile["workspace_path"], str(self.profiles / profile["id"] / "workspace")
        )
        self.assertEqual(
            profile["metadata"],
            {
                "display_name": "Research Lead",
                "description": "Coordinates research workflows.",
            },
        )
        registry_path = self.root / "profiles.yaml"
        registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
        entries = {item["name"]: item for item in registry["profiles"]}
        self.assertEqual(
            set(entries[profile["id"]]), {"description", "name", "display_name", "updated_at"}
        )
        self.assertEqual(entries[profile["id"]]["display_name"], "Research Lead")
        self.assertIn("default", entries)

        async with self.client() as client:
            updated = await client.patch(
                f"/xnobrain/api/runtime/v1/agents/{profile['id']}/metadata",
                json={"display_name": "Research Director"},
            )
        self.assertEqual(updated.json()["data"]["display_name"], "Research Director")
        registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
        entries = {item["name"]: item for item in registry["profiles"]}
        self.assertEqual(entries[profile["id"]]["display_name"], "Research Director")

        entries[profile["id"]]["display_name"] = "Registry Name"
        registry_path.write_text(
            yaml.safe_dump({"profiles": list(entries.values())}, sort_keys=False),
            encoding="utf-8",
        )
        async with self.client() as client:
            listed = await client.get("/xnobrain/api/runtime/v1/agents")
        listed_profile = next(item for item in listed.json()["data"] if item["id"] == profile["id"])
        self.assertEqual(listed_profile["display_name"], "Registry Name")

    async def test_agents_list_is_cached_and_invalidated_by_agent_mutations(self):
        list_agents = self.composition.service.agents.list_agents
        with patch.object(
            self.composition.service.agents,
            "list_agents",
            wraps=list_agents,
        ) as upstream_list:
            async with self.client() as client:
                first, cached = await asyncio.gather(
                    client.get("/xnobrain/api/runtime/v1/agents"),
                    client.get("/xnobrain/api/runtime/v1/agents"),
                )
                created = await client.post(
                    "/xnobrain/api/runtime/v1/agents",
                    json={"display_name": "Cached Agent"},
                )
                after_create = await client.get("/xnobrain/api/runtime/v1/agents")
                agent_id = created.json()["data"]["id"]
                updated = await client.patch(
                    f"/xnobrain/api/runtime/v1/agents/{agent_id}/metadata",
                    json={"display_name": "Updated Cached Agent"},
                )
                after_update = await client.get("/xnobrain/api/runtime/v1/agents")
                deleted = await client.delete(
                    f"/xnobrain/api/runtime/v1/agents/{agent_id}/delete",
                )
                after_delete = await client.get("/xnobrain/api/runtime/v1/agents")

        self.assertEqual(first.json()["data"], cached.json()["data"])
        self.assertEqual(upstream_list.call_count, 4)
        self.assertEqual(created.status_code, 201)
        self.assertTrue(any(item["id"] == agent_id for item in after_create.json()["data"]))
        self.assertEqual(updated.status_code, 200)
        updated_row = next(item for item in after_update.json()["data"] if item["id"] == agent_id)
        self.assertEqual(updated_row["display_name"], "Updated Cached Agent")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(any(item["id"] == agent_id for item in after_delete.json()["data"]))

    async def test_agent_created_outside_api_appears_in_list_and_activity(self):
        async with self.client() as client:
            before = await client.get("/xnobrain/api/runtime/v1/agents")
            self.assertEqual(before.status_code, 200)
            self.composition.service.agents.create_agent({"name": "poem"})
            listed = await client.get("/xnobrain/api/runtime/v1/agents")
            activity = await client.get("/xnobrain/api/runtime/v1/agents/activity")

        self.assertEqual(listed.status_code, 200)
        self.assertTrue(any(item["id"] == "poem" for item in listed.json()["data"]))
        self.assertEqual(activity.json()["data"]["agents"]["poem"], "idle")

    async def test_agent_activity_reports_only_real_runtime_execution(self):
        created = self.composition.service.create_agent({"display_name": "Active Worker"})
        agent_id = created["id"]
        task_agent = self.composition.service.create_agent({"display_name": "Task Worker"})["id"]
        self.composition.service.agents._mark_agent_active(agent_id)
        try:
            with patch.object(
                self.composition.service.kanban,
                "active_agent_ids",
                return_value={task_agent},
            ):
                async with self.client() as client:
                    response = await client.get("/xnobrain/api/runtime/v1/agents/activity")
        finally:
            self.composition.service.agents._mark_agent_idle(agent_id)

        self.assertEqual(response.status_code, 200, response.text)
        activity = response.json()["data"]["agents"]
        self.assertEqual(activity[agent_id], "running")
        self.assertEqual(activity[task_agent], "running")
        self.assertEqual(activity[BRAIN_AGENT_ID], "idle")

    async def test_agent_activity_caches_the_database_backed_kanban_scan(self):
        service = self.composition.service
        service._agent_activity_kanban_checked_at = float("-inf")
        with patch.object(
            service.kanban,
            "active_agent_ids",
            return_value=set(),
        ) as kanban_activity:
            service.agent_activity()
            service.agent_activity()

        kanban_activity.assert_called_once_with()

    async def test_workspace_event_stream_fans_all_three_sources_concurrently(self):
        response = await self.composition.handlers.workspace_event_stream(Mock())
        received = {}
        try:
            for _ in range(4):
                event = await asyncio.wait_for(anext(response.body_iterator), timeout=2)
                if event.startswith(":"):
                    continue
                kind = event.split("event: ", 1)[1].split("\n", 1)[0]
                received[kind] = json.loads(event.split("data: ", 1)[1])
                if {"agent.activity", "workspace.stats", "kanban.connected"}.issubset(received):
                    break
        finally:
            await response.body_iterator.aclose()

        self.assertEqual(response.media_type, "text/event-stream")
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        self.assertIn("agents", received["agent.activity"])
        self.assertIn("metrics", received["workspace.stats"])
        self.assertEqual(received["kanban.connected"]["board_slug"], "default")

    async def test_workspace_event_stream_route_keeps_legacy_streams_registered(self):
        paths = {route.path for route in self.app.routes}
        self.assertIn("/xnobrain/api/runtime/v1/events/stream", paths)
        self.assertIn("/xnobrain/api/runtime/v1/agents/activity/stream", paths)
        self.assertIn("/xnobrain/api/runtime/v1/sandboxes/detail/stream", paths)
        self.assertIn("/xnobrain/api/runtime/v1/kanban/boards/{board_slug}/events/stream", paths)

    async def test_agent_activity_stream_emits_initial_state_and_changes_only(self):
        class ConnectedRequest:
            async def is_disconnected(self):
                return False

        idle = {"agents": {BRAIN_AGENT_ID: "idle"}, "updated_at": 1.0}
        running = {"agents": {BRAIN_AGENT_ID: "running"}, "updated_at": 2.0}
        with (
            patch.object(
                self.composition.service,
                "agent_activity",
                side_effect=(idle, idle, running),
            ),
            patch(
                "xnobrain.handlers.streaming.asyncio.sleep",
                new=AsyncMock(),
            ) as sleep,
        ):
            response = await self.composition.handlers.agent_activity_stream(ConnectedRequest())
            initial = await anext(response.body_iterator)
            changed = await anext(response.body_iterator)
            await response.body_iterator.aclose()

        self.assertEqual(response.media_type, "text/event-stream")
        self.assertIn("event: activity\n", initial)
        self.assertEqual(json.loads(initial.split("data: ", 1)[1]), idle)
        self.assertEqual(json.loads(changed.split("data: ", 1)[1]), running)
        self.assertEqual(sleep.await_count, 2)

    async def test_agent_activity_stream_does_not_use_proxy_disconnect_probe(self):
        request = Mock()
        request.is_disconnected = AsyncMock(return_value=True)

        response = await self.composition.handlers.agent_activity_stream(request)
        initial = await anext(response.body_iterator)
        await response.body_iterator.aclose()

        self.assertIn("event: activity\n", initial)
        request.is_disconnected.assert_not_awaited()

    async def test_kanban_stream_does_not_use_proxy_disconnect_probe(self):
        request = Mock()
        request.path_params = {"board_slug": "default"}
        request.headers = {}
        request.query_params = {}
        request.is_disconnected = AsyncMock(return_value=True)

        response = await self.composition.handlers.kanban_event_stream(request)
        initial = await anext(response.body_iterator)
        await response.body_iterator.aclose()

        self.assertIn("event: connected\n", initial)
        request.is_disconnected.assert_not_awaited()

    async def test_write_approvals_default_off_and_allow_always_disables_the_selected_gate(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents", json={"display_name": "Safe Writer"}
            )
        self.assertEqual(created.status_code, 201, created.text)
        agent = created.json()["data"]
        agent_id = agent["id"]
        self.assertEqual(agent["config"]["approval_mode"], "off")
        self.assertFalse(agent["config"]["skills_write_approval"])
        self.assertFalse(agent["config"]["memory_write_approval"])

        config_path = self.profiles / agent_id / "config.yaml"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["approvals"]["mode"], "off")
        self.assertFalse(config["skills"]["write_approval"])
        self.assertFalse(config["memory"]["write_approval"])

        async with self.client() as client:
            toggled = await client.patch(
                f"/xnobrain/api/runtime/v1/agents-configs/{agent_id}",
                json={
                    "skills_write_approval": True,
                    "memory_write_approval": True,
                    "goal_max_turns": 25,
                },
            )
        self.assertEqual(toggled.status_code, 200, toggled.text)
        self.assertTrue(toggled.json()["data"]["skills_write_approval"])
        self.assertTrue(toggled.json()["data"]["memory_write_approval"])
        self.assertEqual(toggled.json()["data"]["goal_max_turns"], 25)
        persisted = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["goals"]["max_turns"], 25)
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertTrue(config["skills"]["write_approval"])
        self.assertTrue(config["memory"]["write_approval"])

        self.composition.service.agents.resolve_approval = unittest.mock.Mock(
            return_value={"run_id": "run_test", "choice": "always", "resolved": 1}
        )
        async with self.client() as client:
            allowed = await client.post(
                "/xnobrain/api/runtime/v1/conversations/conversation/runs/run_test/approval",
                params={"agent": agent_id},
                json={"choice": "always", "subsystem": "memory"},
            )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertTrue(allowed.json()["data"]["write_approval_disabled"])
        self.composition.service.agents.resolve_approval.assert_called_once_with(
            "run_test", {"choice": "once", "subsystem": "memory"}
        )
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.assertFalse(config["memory"]["write_approval"])
        self.assertGreaterEqual(
            len(self.composition.service.repository.list_snapshots(agent_id, "config")), 2
        )

    async def test_organization_mcp_mutations_keep_other_servers_and_credentials(self):
        path = f"/xnobrain/api/runtime/v1/agents-mcp/{BRAIN_AGENT_ID}"
        token, subject, tenant, org = "fixture-token", "admin", "organization-org", "org"
        principal = {
            TRUSTED_SUBJECT_HEADER: subject,
            TRUSTED_TENANT_HEADER: tenant,
            TRUSTED_ORGANIZATION_HEADER: org,
            TRUSTED_SIGNATURE_HEADER: principal_signature(token, subject, tenant, org),
        }

        def headers(agent: str, runtime_path: str = path) -> dict[str, str]:
            material = "\n".join(
                (
                    "organization-channel-management-v1",
                    "PATCH",
                    runtime_path,
                    subject,
                    tenant,
                    org,
                    agent,
                )
            )
            return {
                **principal,
                CHANNEL_MANAGE_AGENT_HEADER: agent,
                CHANNEL_MANAGE_SIGNATURE_HEADER: hmac.new(
                    token.encode(), material.encode(), hashlib.sha256
                ).hexdigest(),
            }

        saved_remote = {"url": "https://remote.example/mcp", "headers": {"X-Key": "fixture-key"}}
        config_path = self.root / "config.yaml"
        config = yaml.safe_load(config_path.read_text())
        config["mcp_servers"] = {"remote": saved_remote}
        config_path.write_text(yaml.safe_dump(config))
        server = {
            "url": "https://custom.example/mcp",
            "xnobrain_connection_id": "00000000-0000-4000-8000-000000000001",
        }
        create = {"name": "Custom", "action": "create", "server": server}
        with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": token}):
            async with self.client() as client:
                personal = {
                    TRUSTED_SUBJECT_HEADER: subject,
                    TRUSTED_TENANT_HEADER: tenant,
                    TRUSTED_SIGNATURE_HEADER: principal_signature(token, subject, tenant),
                }
                for denied_headers in ({}, personal, principal, headers("other-agent")):
                    denied = await client.patch(path, json=create, headers=denied_headers)
                    self.assertEqual(denied.status_code, 403, denied.text)

                alias_path = "/xnobrain/api/runtime/v1/agents-mcp/default"
                alias = await client.patch(
                    alias_path, json=create, headers=headers("default", alias_path)
                )
                self.assertEqual(alias.status_code, 404, alias.text)

                signed = headers(BRAIN_AGENT_ID)
                created = await client.patch(path, json=create, headers=signed)
                self.assertEqual(created.status_code, 200, created.text)
                self.assertEqual(
                    created.json()["data"]["servers"]["remote"]["headers"], {"X-Key": "***"}
                )
                duplicate = await client.patch(path, json=create, headers=signed)
                self.assertEqual(duplicate.status_code, 409, duplicate.text)
                self.assertEqual(duplicate.json()["error"]["code"], "mcp_server_exists")

                for enabled in (False, True):
                    toggled = await client.patch(
                        path,
                        json={"name": "Custom", "action": "set_enabled", "enabled": enabled},
                        headers=signed,
                    )
                    self.assertEqual(toggled.status_code, 200, toggled.text)
                    self.assertEqual(
                        toggled.json()["data"]["servers"]["Custom"], {**server, "enabled": enabled}
                    )
                    if not enabled:
                        self.assertEqual(
                            toggled.json()["data"]["chat_status"]["Custom"], "disabled"
                        )

                for _ in range(2):
                    removed = await client.patch(
                        path, json={"name": "Custom", "action": "remove"}, headers=signed
                    )
                    self.assertEqual(removed.status_code, 200, removed.text)
                    self.assertNotIn("Custom", removed.json()["data"]["servers"])

                missing = await client.patch(
                    path,
                    json={"name": "Custom", "action": "set_enabled", "enabled": True},
                    headers=signed,
                )
                self.assertEqual(missing.status_code, 404, missing.text)

        self.assertEqual(
            yaml.safe_load(config_path.read_text())["mcp_servers"], {"remote": saved_remote}
        )

    async def test_approve_imported_mcp_route_requires_exact_digest(self):
        from xnobrain.integrations import extension_imports

        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"name": "Imported", "description": "test"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            agent_id = created.json()["data"]["id"]
            profile = self.profiles / agent_id
            server = {
                "url": "https://docs.example.com/mcp/v1?token=secret",
                "headers": {"X-Key": "k"},
            }
            extension_imports.quarantine_imported_mcp_servers(
                profile, {"mcp_servers": {"local-tools": server}}
            )

            listed = await client.get(f"/xnobrain/api/runtime/v1/agents-mcp/{agent_id}")
            self.assertEqual(listed.status_code, 200, listed.text)
            pending = listed.json()["data"]["pending_imports"]
            self.assertEqual(
                pending,
                [
                    {
                        "name": "local-tools",
                        "digest": extension_imports.mcp_server_digest(server),
                        "transport": "http",
                        "origin": "https://docs.example.com",
                        "status": "pending_approval",
                        "approvable": True,
                    }
                ],
            )
            self.assertNotIn("secret", listed.text)
            self.assertNotIn("X-Key", listed.text)

            wrong = await client.post(
                f"/xnobrain/api/runtime/v1/agents-mcp/{agent_id}/imported/local-tools/approve",
                json={"digest": "0" * 64},
            )
            self.assertEqual(wrong.status_code, 409, wrong.text)

            exact = extension_imports.mcp_server_digest(server)
            approved = await client.post(
                f"/xnobrain/api/runtime/v1/agents-mcp/{agent_id}/imported/local-tools/approve",
                json={"digest": exact},
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertTrue(approved.json()["data"]["approved"])
            self.assertEqual(approved.json()["data"]["digest"], exact)
            self.assertEqual(extension_imports.load_imported_mcp_servers(profile)["servers"], {})

    async def test_agent_skill_memory_mcp_and_snapshots_are_profile_local(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"name": "Researcher", "description": "test"},
            )
        self.assertEqual(created.status_code, 201, created.text)
        agent_id = created.json()["data"]["id"]
        profile = self.profiles / agent_id

        async with self.client() as client:
            skill = await client.post(
                f"/xnobrain/api/runtime/v1/agents-skills/{agent_id}",
                json={
                    "skill_id": "notes",
                    "content": "---\nname: notes\n---\n# Notes\n",
                },
            )
            memory = await client.patch(
                f"/xnobrain/api/runtime/v1/agents/{agent_id}/memory",
                json={"memory": "remember this"},
            )
            mcp = await client.put(
                f"/xnobrain/api/runtime/v1/agents-mcp/{agent_id}",
                json={"servers": {"docs": {"command": "docs-mcp"}}},
            )
            snapshot_response = await client.get(
                f"/xnobrain/api/runtime/v1/agents/{agent_id}/snapshots"
            )
        self.assertEqual(skill.status_code, 201, skill.text)
        self.assertEqual(memory.status_code, 200, memory.text)
        self.assertEqual(mcp.status_code, 200, mcp.text)
        # A stdio server is allowed in native chat; it is pending until a turn loads it.
        self.assertEqual(mcp.json()["data"]["chat_status"], {"docs": "pending"})

        self.assertTrue((profile / "skills" / "custom" / "notes" / "SKILL.md").is_file())
        installed_notes = next(item for item in skill.json()["data"] if item["skill_id"] == "notes")
        self.assertFalse(installed_notes["enabled"])
        self.assertTrue((profile / "mcp.json").is_file())
        snapshots = snapshot_response.json()["data"]
        self.assertEqual(
            {item["kind"] for item in snapshots},
            {"skills", "memory", "config"},
        )
        self.assertFalse((self.root / "skills" / "notes" / "SKILL.md").exists())

    async def test_authored_skill_description_can_be_updated_and_snapshotted(self):
        skill = self.root / "skills" / "custom" / "writer" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(
            "---\nname: writer\ndescription: Old trigger\n---\n# Writer\n", encoding="utf-8"
        )
        async with self.client() as client:
            response = await client.patch(
                "/xnobrain/api/runtime/v1/agents-skills/writer",
                json={"description": "Use when drafting polished documents."},
            )
        self.assertEqual(response.status_code, 200, response.text)
        updated = next(item for item in response.json()["data"] if item["skill_id"] == "writer")
        self.assertEqual(updated["description"], "Use when drafting polished documents.")
        snapshots = list((self.root / "snapshots" / "skills").rglob("*.md"))
        self.assertTrue(snapshots)
        self.assertIn("Old trigger", snapshots[0].read_text(encoding="utf-8"))

    async def test_agent_can_install_existing_default_skill_by_id(self):
        default_skill = self.root / "skills" / "custom" / "shared-notes" / "SKILL.md"
        default_skill.parent.mkdir(parents=True)
        default_skill.write_text(
            "---\n"
            "name: shared-notes\n"
            "description: Shared note-taking guidance\n"
            "---\n"
            "# Shared notes\n",
            encoding="utf-8",
        )
        self.composition.service.config.set_skill_enabled(
            "shared-notes",
            {"enabled": False},
        )

        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"name": "Skill Consumer"},
            )
            agent_id = created.json()["data"]["id"]
            response = await client.post(
                f"/xnobrain/api/runtime/v1/agents-skills/{agent_id}",
                json={
                    "skill_id": "shared-notes",
                    "name": "shared-notes",
                    "category": "custom",
                    "enable": False,
                },
            )

        self.assertEqual(response.status_code, 201, response.text)
        installed = next(
            item for item in response.json()["data"] if item["skill_id"] == "shared-notes"
        )
        self.assertFalse(installed["enabled"])
        copied = self.profiles / agent_id / "skills" / "custom" / "shared-notes" / "SKILL.md"
        self.assertEqual(
            copied.read_text(encoding="utf-8"),
            default_skill.read_text(encoding="utf-8"),
        )
        snapshots = self.composition.service.repository.list_snapshots(
            agent_id,
            "skills",
        )
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["target"], "shared-notes")

    async def test_default_and_agent_skill_catalogs_stay_profile_scoped(self):
        default_skill = self.root / "skills" / "office" / "default-notes" / "SKILL.md"
        default_skill.parent.mkdir(parents=True)
        default_skill.write_text(
            "---\nname: default-notes\ndescription: Default profile notes\n---\n",
            encoding="utf-8",
        )
        async with self.client() as client:
            created = await client.post("/xnobrain/api/runtime/v1/agents", json={"name": "Scoped"})
        agent_id = created.json()["data"]["id"]
        agent_skill = self.profiles / agent_id / "skills" / "custom" / "agent-only" / "SKILL.md"
        agent_skill.parent.mkdir(parents=True)
        agent_skill.write_text(
            "---\nname: agent-only\ndescription: Custom profile only\n---\n",
            encoding="utf-8",
        )

        async with self.client() as client:
            default_response = await client.get("/xnobrain/api/runtime/v1/agents-skills")
            agent_response = await client.get(f"/xnobrain/api/runtime/v1/agents-skills/{agent_id}")
            with patch.object(
                self.composition.service.config,
                "list_skills",
                wraps=self.composition.service.config.list_skills,
            ) as root_skill_scan:
                overview_response = await client.get(
                    "/xnobrain/api/runtime/v1/agents-skills?include_agents=true"
                )
                self.assertEqual(root_skill_scan.call_count, 1)

        self.assertEqual(default_response.status_code, 200, default_response.text)
        self.assertEqual(agent_response.status_code, 200, agent_response.text)
        self.assertEqual(overview_response.status_code, 200, overview_response.text)
        default_skills = default_response.json()["data"]
        agent_skills = agent_response.json()["data"]
        overview = overview_response.json()["data"]
        self.assertEqual([item["skill_id"] for item in default_skills], ["default-notes"])
        self.assertEqual(default_skills[0]["category"], "office")
        self.assertEqual(
            {item["skill_id"] for item in agent_skills},
            {"default-notes", "agent-only"},
        )
        self.assertEqual(
            next(item for item in agent_skills if item["skill_id"] == "agent-only")["category"],
            "custom",
        )
        self.assertEqual(
            [item["skill_id"] for item in overview["skills"]],
            ["default-notes"],
        )
        self.assertEqual(
            {item["skill_id"] for item in overview["agents"][agent_id]},
            {"default-notes", "agent-only"},
        )

        runtime_skill = (
            self.profiles / agent_id / "skills" / "custom" / "runtime-added" / "SKILL.md"
        )
        runtime_skill.parent.mkdir(parents=True)
        runtime_skill.write_text(
            "---\nname: runtime-added\ndescription: Added during a run\n---\n",
            encoding="utf-8",
        )
        async with self.client() as client:
            refreshed_overview = await client.get(
                "/xnobrain/api/runtime/v1/agents-skills?include_agents=true"
            )
        self.assertIn(
            "runtime-added",
            {item["skill_id"] for item in refreshed_overview.json()["data"]["agents"][agent_id]},
        )

    async def test_agent_id_is_slugged_from_normalized_display_name(self):
        async with self.client() as client:
            big = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "  Big   Brother  "},
            )
            analysis = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "  HPG   Analysis  "},
            )
            duplicate = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "HPG Analysis"},
            )

        self.assertEqual(big.status_code, 409, big.text)
        self.assertEqual(analysis.status_code, 201, analysis.text)
        self.assertEqual(analysis.json()["data"]["id"], "hpg-analysis")
        self.assertEqual(analysis.json()["data"]["display_name"], "HPG Analysis")
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

    async def test_team_files_and_cron_kanban_database_persist(self):
        ids = []
        async with self.client() as client:
            for title in ("Lead", "Worker"):
                result = await client.post("/xnobrain/api/runtime/v1/agents", json={"name": title})
                ids.append(result.json()["data"]["id"])
            team = await client.post(
                "/xnobrain/api/runtime/v1/teams",
                json={
                    "name": "Research",
                    "orchestrator_id": ids[0],
                    "members": [
                        {"agent_id": ids[1], "role": "researcher", "allowed_tools": ["web"]}
                    ],
                },
            )
            cron = await client.post(
                "/xnobrain/api/runtime/v1/cron/jobs",
                json={
                    "agent_id": ids[0],
                    "name": "Digest",
                    "prompt": "Summarize",
                    "interval_minutes": 60,
                },
            )
            teams = await client.get("/xnobrain/api/runtime/v1/teams")
            crons = await client.get("/xnobrain/api/runtime/v1/cron/jobs")
        self.assertEqual(team.status_code, 201, team.text)
        self.assertEqual(cron.status_code, 201, cron.text)
        self.assertEqual(len(teams.json()["data"]), 1)
        self.assertEqual(len(crons.json()["data"]), 1)

    async def test_team_workflow_runs_dependency_dag_and_synthesizes(self):
        ids = []
        async with self.client() as client:
            for display_name in ("Coordinator", "Researcher", "Reviewer"):
                response = await client.post(
                    "/xnobrain/api/runtime/v1/agents", json={"display_name": display_name}
                )
                ids.append(response.json()["data"]["id"])
            team_response = await client.post(
                "/xnobrain/api/runtime/v1/teams",
                json={
                    "name": "DAG team",
                    "orchestrator_id": ids[0],
                    "members": [
                        {"agent_id": ids[1], "role": "researcher", "allowed_tools": ["web"]},
                        {"agent_id": ids[2], "role": "reviewer", "allowed_tools": ["web"]},
                    ],
                    "workflow": [
                        {"id": "research", "task": "Research the API", "role": "researcher"},
                        {
                            "id": "review",
                            "task": "Review the findings",
                            "role": "reviewer",
                            "needs": ["research"],
                        },
                    ],
                    "max_parallel": 2,
                },
            )
        team_id = team_response.json()["data"]["id"]
        self.assertEqual(
            [step["id"] for step in team_response.json()["data"]["workflow"]],
            ["research", "review"],
        )
        prompts: list[tuple[str, str]] = []

        async def fake_chat(agent_id, body):
            prompts.append((agent_id, body["message"]))
            if agent_id == ids[0]:
                return {"response": "final synthesis"}
            if agent_id == ids[1]:
                return {"response": "research result"}
            return {"response": "review result"}

        self.composition.service.agents.chat = AsyncMock(side_effect=fake_chat)
        async with self.client() as client:
            response = await client.post(
                f"/xnobrain/api/runtime/v1/teams/{team_id}/run",
                json={
                    "synthesis": "Produce the final answer.",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["data"]
        self.assertEqual(
            [item["id"] for item in result["workflow_results"]], ["research", "review"]
        )
        self.assertEqual(result["orchestrator_summary"], "final synthesis")
        reviewer_prompt = next(prompt for agent_id, prompt in prompts if agent_id == ids[2])
        self.assertIn("[research] research result", reviewer_prompt)
        self.assertEqual(prompts[-1][0], ids[0])

        async with self.client() as client:
            cycle = await client.post(
                f"/xnobrain/api/runtime/v1/teams/{team_id}/run",
                json={
                    "workflow": [
                        {"id": "a", "task": "A", "needs": ["b"]},
                        {"id": "b", "task": "B", "needs": ["a"]},
                    ],
                },
            )
        self.assertEqual(cycle.status_code, 400, cycle.text)
        self.assertEqual(cycle.json()["error"]["code"], "workflow_cycle")

    async def test_due_profile_cron_executes_in_the_unified_process(self):
        """Compatibility create is native-only and never double-schedules Kanban."""
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents", json={"name": "Scheduler"}
            )
            agent_id = created.json()["data"]["id"]
            response = await client.post(
                "/xnobrain/api/runtime/v1/cron/jobs",
                json={
                    "agent_id": agent_id,
                    "name": "Due",
                    "prompt": "Run",
                    "interval_minutes": 60,
                },
            )
        self.assertEqual(response.status_code, 201, response.text)
        job = response.json()["data"]
        self.assertIsNone(job["kanban_task_id"])
        self.assertIsNone(job["kanban_board"])
        self.assertTrue(job["enabled"])
        self.assertEqual(job["schedule_kind"], "interval")

    async def test_swagger_documents_typed_management_and_stream_requests(self):
        schema = self.app.openapi()
        self.assertEqual(
            schema["paths"]["/xnobrain/api/runtime/v1/agents"]["post"]["requestBody"]["content"][
                "application/json"
            ]["schema"]["$ref"],
            "#/components/schemas/AgentCreate",
        )
        self.assertEqual(
            schema["paths"]["/xnobrain/api/runtime/v1/agents/{agent_id}/chat/completions"]["post"][
                "requestBody"
            ]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/AgentChatCompletionRequest",
        )
        self.assertEqual(
            schema["paths"]["/xnobrain/api/runtime/v1/sessions/{conversation_id}/chat/stream"][
                "post"
            ]["requestBody"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/ChatRequest",
        )
        run_root = "/xnobrain/api/runtime/v1/sessions/{conversation_id}/runs/{run_id}"
        self.assertEqual(
            schema["paths"][run_root + "/todos/{todo_id}"]["patch"]["requestBody"]["content"][
                "application/json"
            ]["schema"]["$ref"],
            "#/components/schemas/TodoRevisionUpdate",
        )
        self.assertEqual(
            schema["paths"][run_root + "/children/{child_run_id}/stop"]["post"]["requestBody"][
                "content"
            ]["application/json"]["schema"]["$ref"],
            "#/components/schemas/ChildRunCancel",
        )

    async def test_workspace_office_preview_returns_inline_pdf(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Preview worker"},
            )
            agent_id = created.json()["data"]["id"]
            workspace = self.profiles / agent_id / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            (workspace / "report.xlsx").write_bytes(b"workbook")
            with patch.object(
                self.composition.service.workspace_previews,
                "preview",
                return_value=WorkspacePreview(
                    content=b"%PDF-1.7\npreview",
                    media_type="application/pdf",
                    filename="report.pdf",
                ),
            ):
                response = await client.get(
                    f"/xnobrain/api/runtime/v1/agents-workspaces/{agent_id}/preview",
                    params={"path": "report.xlsx"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b"%PDF-1.7\npreview")
        self.assertEqual(response.headers["content-type"], "application/pdf")
        self.assertIn("inline", response.headers["content-disposition"])

    async def test_workspace_workbook_returns_normalized_xlsx(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Workbook worker"},
            )
            agent_id = created.json()["data"]["id"]
            workspace = self.profiles / agent_id / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            (workspace / "report.xlsx").write_bytes(b"workbook")
            with patch.object(
                self.composition.service.workspace_previews,
                "workbook",
                return_value=WorkspacePreview(
                    content=b"PK-normalized-workbook",
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    filename="report.xlsx",
                ),
            ):
                response = await client.get(
                    f"/xnobrain/api/runtime/v1/agents-workspaces/{agent_id}/workbook",
                    params={"path": "report.xlsx"},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b"PK-normalized-workbook")
        self.assertEqual(
            response.headers["content-type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn("inline", response.headers["content-disposition"])

    async def test_workspace_large_file_upload_is_assembled_from_bounded_chunks(self):
        payload = b"a" * (WORKSPACE_UPLOAD_CHUNK_BYTES * 7) + b"last-chunk"
        total_chunks = 8
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Upload worker"},
            )
            agent_id = created.json()["data"]["id"]
            responses = []
            for index in range(total_chunks):
                start = index * WORKSPACE_UPLOAD_CHUNK_BYTES
                part = payload[start : start + WORKSPACE_UPLOAD_CHUNK_BYTES]
                response = await client.post(
                    f"/xnobrain/api/runtime/v1/agents-workspaces/{agent_id}/upload/chunk",
                    data={
                        "path": "reports",
                        "upload_id": "large-upload-1",
                        "file_name": "large.bin",
                        "chunk_index": str(index),
                        "total_chunks": str(total_chunks),
                        "total_size": str(len(payload)),
                    },
                    files={
                        "chunk": (
                            "large.bin",
                            BytesIO(part),
                            "application/octet-stream",
                        ),
                    },
                )
                responses.append(response)

        self.assertTrue(all(response.status_code == 200 for response in responses[:-1]))
        self.assertEqual(responses[-1].status_code, 201, responses[-1].text)
        self.assertFalse(responses[0].json()["data"]["complete"])
        self.assertTrue(responses[-1].json()["data"]["complete"])
        self.assertEqual(
            (self.profiles / agent_id / "workspace" / "reports" / "large.bin").read_bytes(),
            payload,
        )
        self.assertFalse(
            (Path(self.temporary.name) / "workspace-uploads" / "large-upload-1").exists()
        )

    async def test_workspace_chunk_upload_rejects_path_traversal(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Safe upload worker"},
            )
            agent_id = created.json()["data"]["id"]
            response = await client.post(
                f"/xnobrain/api/runtime/v1/agents-workspaces/{agent_id}/upload/chunk",
                data={
                    "path": "../outside",
                    "upload_id": "unsafe-upload",
                    "file_name": "escape.txt",
                    "chunk_index": "0",
                    "total_chunks": "1",
                    "total_size": "4",
                },
                files={"chunk": ("escape.txt", BytesIO(b"nope"), "text/plain")},
            )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertFalse((Path(self.temporary.name) / "outside" / "escape.txt").exists())

    async def test_workspace_file_streams_content_beyond_legacy_read_limit(self):
        payload = b"streamed-workspace-content\n" * 250_000
        self.assertGreater(len(payload), 5 * 1024 * 1024)
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Stream worker"},
            )
            agent_id = created.json()["data"]["id"]
            workspace = self.profiles / agent_id / "workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            (workspace / "large.txt").write_bytes(payload)

            legacy = await client.post(
                f"/xnobrain/api/runtime/v1/agents-workspaces/{agent_id}/read",
                json={"path": "large.txt"},
            )
            streamed = await client.get(
                f"/xnobrain/api/runtime/v1/agents-workspaces/{agent_id}/file",
                params={"path": "large.txt"},
            )

        self.assertEqual(legacy.status_code, 413, legacy.text)
        self.assertEqual(streamed.status_code, 200, streamed.text[:200])
        self.assertEqual(streamed.content, payload)
        self.assertEqual(streamed.headers["content-length"], str(len(payload)))
        self.assertIn("inline", streamed.headers["content-disposition"])

    async def test_bundle_round_trip_exports_every_profile_file_and_redacts_credentials(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents", json={"name": "Portable"}
            )
            agent_id = created.json()["data"]["id"]
            profile = self.profiles / agent_id
            (profile / ".env").write_text("SECRET=never-export\n", encoding="utf-8")
            (profile / "logs").mkdir(exist_ok=True)
            (profile / "logs" / "runtime.log").write_text("kept log\n", encoding="utf-8")
            (profile / "cache").mkdir(exist_ok=True)
            (profile / "cache" / "result.bin").write_bytes(b"kept cache")
            (profile / "cache" / "highly-compressible.bin").write_bytes(b"\0" * (1024 * 1024))
            (profile / "tmp").mkdir(exist_ok=True)
            (profile / "tmp" / "scratch.txt").write_text("kept temp\n", encoding="utf-8")
            expected = {
                f"profiles/{agent_id}/{path.relative_to(profile).as_posix()}"
                for path in profile.rglob("*")
                if path.is_file() and not path.is_symlink()
            }
            exported = await client.post(
                "/xnobrain/api/runtime/v1/bundles/export", json={"agent_ids": [agent_id]}
            )
        self.assertEqual(exported.status_code, 200, exported.text)
        with ZipFile(BytesIO(exported.content)) as archive:
            self.assertTrue(expected.issubset(set(archive.namelist())))
            self.assertIn(f"profiles/{agent_id}/logs/runtime.log", archive.namelist())
            self.assertIn(f"profiles/{agent_id}/cache/result.bin", archive.namelist())
            self.assertIn(
                f"profiles/{agent_id}/cache/highly-compressible.bin",
                archive.namelist(),
            )
            self.assertIn(f"profiles/{agent_id}/tmp/scratch.txt", archive.namelist())
            self.assertEqual(archive.read(f"profiles/{agent_id}/.env"), b"[REDACTED]\n")

        self.assertEqual(exported.headers["content-type"], "application/zip")
        self.assertIn('.zip"', exported.headers["content-disposition"])
        upload = {"file": ("profile.zip", exported.content, "application/zip")}
        async with self.client() as client:
            inspected = await client.post("/xnobrain/api/runtime/v1/bundles/inspect", files=upload)
            preview = await client.post("/xnobrain/api/runtime/v1/bundles/dry-run", files=upload)
            applied = await client.post("/xnobrain/api/runtime/v1/bundles/apply", files=upload)
        self.assertEqual(inspected.status_code, 200, inspected.text)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["data"]["collisions"], [agent_id])
        self.assertEqual(applied.status_code, 201, applied.text)
        imported_id = applied.json()["data"]["agent_id_mappings"][agent_id]
        self.assertNotEqual(imported_id, agent_id)
        self.assertTrue((self.profiles / imported_id / "config.yaml").is_file())

    async def test_bundle_upload_part_accepts_stream_without_content_length(self):
        payload = b"streamed bundle part"

        async def streamed_part():
            yield payload[:8]
            yield payload[8:]

        async with self.client() as client:
            started = await client.post(
                "/xnobrain/api/runtime/v1/bundles/uploads",
                json={"filename": "profile.zip", "size": len(payload)},
            )
            upload = started.json()["data"]
            response = await client.put(
                f"/xnobrain/api/runtime/v1/bundles/uploads/{upload['upload_id']}/parts/0",
                content=streamed_part(),
                headers={"Content-Type": "application/octet-stream"},
            )

        self.assertNotIn("content-length", response.request.headers)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["data"]["size"], len(payload))

    async def test_chunk_merge_rejects_non_hermes_profile_before_create(self):
        manifest = {
            "format": "xnobrain-bundle",
            "version": 1,
            "source_version": "test",
            "created_at": "2026-07-31T00:00:00+00:00",
            "export_id": "invalid-profile",
            "agents": [{"id": "not-hermes", "name": "not-hermes"}],
            "teams": [],
            "included": ["profile_directory"],
            "required_capabilities": [],
            "required_environment": [],
            "credentials_included": False,
        }
        payloads = {
            "manifest.json": (json.dumps(manifest) + "\n").encode(),
            "profiles/not-hermes/readme.txt": b"This is an arbitrary directory, not Hermes.\n",
        }
        checksums = {
            name: {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}
            for name, payload in payloads.items()
        }
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            for name, payload in payloads.items():
                archive.writestr(name, payload)
            archive.writestr("checksums.json", json.dumps(checksums) + "\n")
        bundle = output.getvalue()

        async with self.client() as client:
            started = await client.post(
                "/xnobrain/api/runtime/v1/bundles/uploads",
                json={"filename": "not-hermes.zip", "size": len(bundle)},
            )
            upload = started.json()["data"]
            part = await client.put(
                f"/xnobrain/api/runtime/v1/bundles/uploads/{upload['upload_id']}/parts/0",
                content=bundle,
                headers={"Content-Type": "application/octet-stream"},
            )
            completed = await client.post(
                f"/xnobrain/api/runtime/v1/bundles/uploads/{upload['upload_id']}/complete",
                json={},
            )
            applied = await client.post(
                f"/xnobrain/api/runtime/v1/bundles/uploads/{upload['upload_id']}/apply",
                json={},
            )

        self.assertEqual(part.status_code, 201, part.text)
        self.assertEqual(completed.status_code, 400, completed.text)
        self.assertEqual(completed.json()["error"]["code"], "invalid_agent_profile")
        self.assertEqual(applied.status_code, 409, applied.text)
        self.assertFalse((self.profiles / "not-hermes").exists())

    async def test_team_snapshot_exports_profiles_and_remaps_the_complete_workflow(self):
        (self.root / "auth.json").write_text(
            json.dumps({"version": 1, "session": "team-snapshot-secret"}, indent=2) + "\n",
            encoding="utf-8",
        )
        async with self.client() as client:
            agent_ids = []
            for name in ("Snapshot coordinator", "Snapshot researcher", "Snapshot reviewer"):
                created = await client.post(
                    "/xnobrain/api/runtime/v1/agents",
                    json={"display_name": name},
                )
                agent_ids.append(created.json()["data"]["id"])
            (self.profiles / agent_ids[0] / "workspace" / "secret.txt").write_text(
                "team-snapshot-secret\n",
                encoding="utf-8",
            )
            created_team = await client.post(
                "/xnobrain/api/runtime/v1/teams",
                json={
                    "name": "Portable Team",
                    "description": "A complete portable workflow.",
                    "orchestrator_id": agent_ids[0],
                    "members": [
                        {"agent_id": agent_ids[1], "role": "researcher"},
                        {"agent_id": agent_ids[2], "role": "reviewer"},
                    ],
                    "workflow": [
                        {
                            "id": "research",
                            "task": "Research.",
                            "agent_id": agent_ids[1],
                            "role": "researcher",
                        },
                        {
                            "id": "review",
                            "task": "Review.",
                            "agent_id": agent_ids[2],
                            "role": "reviewer",
                            "needs": ["research"],
                        },
                    ],
                },
            )
            team_id = created_team.json()["data"]["id"]
            exported = await client.post(
                "/xnobrain/api/runtime/v1/bundles/export",
                json={"team_ids": [team_id]},
            )
        self.assertEqual(exported.status_code, 200, exported.text)
        with ZipFile(BytesIO(exported.content)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["version"], 1)
            self.assertNotIn(b"team-snapshot-secret", archive.read("manifest.json"))
            self.assertNotIn(
                b"team-snapshot-secret",
                archive.read(f"profiles/{agent_ids[0]}/workspace/secret.txt"),
            )
            self.assertEqual([team["id"] for team in manifest["teams"]], [team_id])
            self.assertEqual({agent["id"] for agent in manifest["agents"]}, set(agent_ids))
            self.assertIn(f"teams/{team_id}.yaml", archive.namelist())

        upload = {"file": ("team.zip", exported.content, "application/zip")}
        async with self.client() as client:
            applied = await client.post("/xnobrain/api/runtime/v1/bundles/apply", files=upload)
            self.assertEqual(applied.status_code, 201, applied.text)
            report = applied.json()["data"]
            imported_team_id = report["team_id_mappings"][team_id]
            imported = await client.get(f"/xnobrain/api/runtime/v1/teams/{imported_team_id}")
        self.assertEqual(imported.status_code, 200, imported.text)
        team = imported.json()["data"]
        mappings = report["agent_id_mappings"]
        self.assertEqual(team["orchestrator_id"], mappings[agent_ids[0]])
        self.assertEqual(
            [member["agent_id"] for member in team["members"]],
            [mappings[agent_ids[1]], mappings[agent_ids[2]]],
        )
        self.assertEqual(
            [step["agent_id"] for step in team["workflow"]],
            [mappings[agent_ids[1]], mappings[agent_ids[2]]],
        )

    async def test_profile_bundle_chunk_transfer_redacts_and_inherits_default_credentials(self):
        (self.root / ".env").write_text("DEFAULT_SECRET=from-default\n", encoding="utf-8")
        (self.root / "auth.json").write_text('{"session":"default-auth"}\n', encoding="utf-8")
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents", json={"display_name": "Chunked profile"}
            )
        agent_id = created.json()["data"]["id"]
        profile = self.profiles / agent_id
        (profile / ".env").write_text("SOURCE_TOKEN=never-export-this\n", encoding="utf-8")
        (profile / "workspace" / "secret.txt").write_text(
            "token=never-export-this\n", encoding="utf-8"
        )
        (profile / "workspace" / "large.bin").write_bytes(os.urandom(4 * 1024 * 1024 + 256))
        config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
        config["providers"] = {
            "private": {"api_key": "never-export-this", "key_env": "MISSING_API_KEY"}
        }
        (profile / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

        async with self.client() as client:
            started = await client.post(
                "/xnobrain/api/runtime/v1/bundles/exports", json={"agent_ids": [agent_id]}
            )
            transfer = started.json()["data"]
            self.assertTrue(transfer["filename"].endswith(".zip"))
            self.assertEqual(transfer["chunk_size"], 512 * 1024)
            parts = []
            for number in range(transfer["total_parts"]):
                response = await client.get(
                    f"/xnobrain/api/runtime/v1/bundles/exports/{transfer['export_id']}/parts/{number}"
                )
                self.assertEqual(response.status_code, 200, response.text)
                parts.append(response.content)
        self.assertGreater(transfer["total_parts"], 1)
        bundle = b"".join(parts)
        self.assertEqual(len(bundle), transfer["size"])
        self.assertEqual(__import__("hashlib").sha256(bundle).hexdigest(), transfer["sha256"])
        with ZipFile(BytesIO(bundle)) as archive:
            names = archive.namelist()
            self.assertIn(f"profiles/{agent_id}/.env", names)
            self.assertEqual(archive.read(f"profiles/{agent_id}/.env"), b"[REDACTED]\n")
            self.assertNotIn(
                b"never-export-this", archive.read(f"profiles/{agent_id}/workspace/secret.txt")
            )
            exported_config = yaml.safe_load(archive.read(f"profiles/{agent_id}/config.yaml"))
            self.assertNotIn("api_key", exported_config.get("providers", {}).get("private", {}))

        async with self.client() as client:
            upload_started = await client.post(
                "/xnobrain/api/runtime/v1/bundles/uploads",
                json={"filename": "profile.zip", "size": len(bundle)},
            )
            upload = upload_started.json()["data"]
            for number in range(upload["total_parts"]):
                chunk = bundle[number * upload["chunk_size"] : (number + 1) * upload["chunk_size"]]
                response = await client.put(
                    f"/xnobrain/api/runtime/v1/bundles/uploads/{upload['upload_id']}/parts/{number}",
                    content=chunk,
                    headers={"Content-Type": "application/octet-stream"},
                )
                self.assertEqual(response.status_code, 201, response.text)
            completed = await client.post(
                f"/xnobrain/api/runtime/v1/bundles/uploads/{upload['upload_id']}/complete", json={}
            )
            self.assertEqual(completed.status_code, 200, completed.text)
            self.assertIn(
                "MISSING_API_KEY", completed.json()["data"]["preview"]["missing_environment"]
            )
            applied = await client.post(
                f"/xnobrain/api/runtime/v1/bundles/uploads/{upload['upload_id']}/apply",
                json={"environment": {"MISSING_API_KEY": "server-specific-value"}},
            )
        self.assertEqual(applied.status_code, 201, applied.text)
        imported_id = applied.json()["data"]["agent_id_mappings"][agent_id]
        imported = self.profiles / imported_id
        imported_env = (imported / ".env").read_text(encoding="utf-8")
        self.assertIn("DEFAULT_SECRET=from-default", imported_env)
        self.assertIn("MISSING_API_KEY=server-specific-value", imported_env)
        self.assertNotIn("never-export-this", imported_env)
        self.assertEqual(
            json.loads((imported / "auth.json").read_text())["session"], "default-auth"
        )

    async def test_missing_run_control_has_a_stable_response(self):
        async with self.client() as client:
            stopped = await client.post(
                "/xnobrain/api/runtime/v1/conversations/c/runs/run_00000000000000000000000000000000/stop?agent=a"
            )
        self.assertEqual(stopped.status_code, 404)
        self.assertEqual(stopped.json()["error"]["code"], "run_not_found")

    async def test_chat_stream_rejects_a_conversation_that_is_not_opened(self):
        missing_id = "20260727_092138_26112b"
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Session worker"},
            )
            agent_id = created.json()["data"]["id"]
            streamed = await client.post(
                f"/xnobrain/api/runtime/v1/conversations/{missing_id}/chat/stream?agent={agent_id}",
                json={"input": "Do not create a conversation for this message."},
            )
            conversations = await client.get(
                f"/xnobrain/api/runtime/v1/conversations?agent={agent_id}",
            )

        self.assertEqual(streamed.status_code, 200)
        self.assertIn("event: error", streamed.text)
        self.assertIn(f"Conversation not found: {missing_id}", streamed.text)
        self.assertNotIn(
            missing_id,
            [item["id"] for item in conversations.json()["data"]["conversations"]],
        )

    async def test_default_conversation_names_are_numbered_by_the_backend(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Conversation numbering"},
            )
            agent_id = created.json()["data"]["id"]
            first = await client.post(
                f"/xnobrain/api/runtime/v1/conversations?agent={agent_id}",
                json={},
            )
            second = await client.post(
                f"/xnobrain/api/runtime/v1/conversations?agent={agent_id}",
                json={},
            )
            third = await client.post(
                f"/xnobrain/api/runtime/v1/conversations?agent={agent_id}",
                json={"title": "New Session"},
            )

        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(second.status_code, 201, second.text)
        self.assertEqual(third.status_code, 201, third.text)
        self.assertEqual(first.json()["data"]["title"], "New Session")
        self.assertEqual(second.json()["data"]["title"], "New Session 2")
        self.assertEqual(third.json()["data"]["title"], "New Session 3")

    async def test_goal_lifecycle_and_subgoals_use_persistent_session_state(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Goal worker"},
            )
            agent_id = created.json()["data"]["id"]
            conversation = await client.post(
                f"/xnobrain/api/runtime/v1/sessions?agent={agent_id}",
                json={"title": "Persistent goal"},
            )
            conversation_id = conversation.json()["data"]["id"]
            run = {
                "id": "run_" + "a" * 32,
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "status": "queued",
            }
            with patch.object(
                self.composition.service.conversation_runs,
                "start_run",
                new=AsyncMock(return_value=run),
            ) as start_run:
                started = await client.post(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal?agent={agent_id}",
                    json={
                        "objective": "Make every authentication test pass",
                        "max_turns": 12,
                        "contract": {"verification": "Run the auth test suite"},
                    },
                )
                added = await client.post(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal/subgoals?agent={agent_id}",
                    json={"text": "Keep the login response compatible"},
                )
                paused = await client.post(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal/pause?agent={agent_id}",
                )
                edited = await client.patch(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal?agent={agent_id}",
                    json={
                        "objective": "Make authentication reliable",
                        "max_turns": 15,
                        "contract": {"verification": "Run all authentication tests"},
                    },
                )
                resumed = await client.post(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal/resume?agent={agent_id}",
                )
                removed = await client.delete(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal/subgoals/1?agent={agent_id}",
                )
                cleared = await client.delete(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal?agent={agent_id}",
                )
                fetched = await client.get(
                    f"/xnobrain/api/runtime/v1/sessions/{conversation_id}/goal?agent={agent_id}",
                )

        self.assertEqual(started.status_code, 202, started.text)
        self.assertEqual(started.json()["data"]["goal"]["status"], "active")
        self.assertEqual(started.json()["data"]["goal"]["max_turns"], 12)
        self.assertEqual(
            started.json()["data"]["goal"]["contract"]["verification"],
            "Run the auth test suite",
        )
        self.assertEqual(
            added.json()["data"]["goal"]["subgoals"], ["Keep the login response compatible"]
        )
        self.assertEqual(paused.json()["data"]["goal"]["status"], "paused")
        self.assertEqual(edited.json()["data"]["goal"]["objective"], "Make authentication reliable")
        self.assertEqual(edited.json()["data"]["goal"]["status"], "paused")
        self.assertEqual(
            edited.json()["data"]["goal"]["subgoals"], ["Keep the login response compatible"]
        )
        self.assertEqual(resumed.status_code, 202, resumed.text)
        self.assertEqual(resumed.json()["data"]["goal"]["status"], "active")
        self.assertEqual(removed.json()["data"]["goal"]["subgoals"], [])
        self.assertIsNone(cleared.json()["data"]["goal"])
        self.assertIsNone(fetched.json()["data"]["goal"])
        self.assertEqual(start_run.await_count, 2)

    async def test_conversation_usage_is_aggregated_from_the_hermes_session(self):
        async with self.client() as client:
            created = await client.post(
                "/xnobrain/api/runtime/v1/agents",
                json={"display_name": "Usage worker"},
            )
            agent_id = created.json()["data"]["id"]
            conversation = await client.post(
                f"/xnobrain/api/runtime/v1/conversations?agent={agent_id}",
                json={"title": "Usage test"},
            )
            conversation_id = conversation.json()["data"]["id"]

            database = self.profiles / agent_id / "state.db"
            connection = sqlite3.connect(database)
            try:
                connection.execute(
                    """
                    UPDATE sessions
                    SET model = ?, started_at = ?, ended_at = ?, message_count = ?,
                        tool_call_count = ?, input_tokens = ?, output_tokens = ?,
                        cache_read_tokens = ?, cache_write_tokens = ?,
                        reasoning_tokens = ?, api_call_count = ?,
                        estimated_cost_usd = ?, cost_status = ?, model_config = ?
                    WHERE id = ?
                    """,
                    (
                        "test/model",
                        100.0,
                        103.25,
                        3,
                        1,
                        1_000,
                        200,
                        100,
                        20,
                        50,
                        2,
                        0.25,
                        "estimated",
                        json.dumps(
                            {
                                "xnobrain_context": {
                                    "used": 10_000,
                                    "limit": 200_000,
                                    "threshold": 100_000,
                                    "auto_compaction": True,
                                }
                            }
                        ),
                        conversation_id,
                    ),
                )
                connection.executemany(
                    """
                    INSERT INTO messages
                        (session_id, role, content, tool_call_id, tool_name, timestamp, token_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (conversation_id, "user", "question", None, None, 100.0, 10),
                        (conversation_id, "assistant", "", None, None, 101.0, 20),
                        (conversation_id, "tool", "result", "call-1", "search", 102.0, 30),
                    ],
                )
                connection.commit()
            finally:
                connection.close()

            response = await client.get(
                f"/xnobrain/api/runtime/v1/conversations/{conversation_id}/usage?agent={agent_id}",
            )

        self.assertEqual(response.status_code, 200, response.text)
        usage = response.json()["data"]
        self.assertEqual(
            usage["tokens"],
            {
                "cache_read": 100,
                "cache_write": 20,
                "input": 1_000,
                "output": 200,
                "reasoning": 50,
                "total": 1_320,
            },
        )
        self.assertEqual(usage["steps"], 1)
        self.assertEqual(usage["tool_calls"], 1)
        self.assertEqual(usage["messages"], 3)
        self.assertEqual(usage["execution_seconds"], 3.25)
        self.assertEqual(usage["api_calls"], 2)
        self.assertEqual(usage["cost"]["total_usd"], 0.25)
        self.assertEqual(
            usage["context"],
            {
                "used": 10_000,
                "limit": 200_000,
                "percent": 5.0,
                "threshold": 100_000,
                "pressure_percent": 10.0,
                "auto_compaction": True,
            },
        )


if __name__ == "__main__":
    unittest.main()
