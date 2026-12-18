"""Focused tests for the read-only integration status tool and its skill sync."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml
from fastapi import FastAPI

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager, control_mcp, extension_engine
from xnobrain.integrations import integration_status_tools as status
from xnobrain.repositories import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.extensions import ExtensionsService
from xnobrain.trusted_context import TrustedRequestContext

PACKAGED = Path(__file__).resolve().parents[1] / "assets" / "skills" / "brain-integrations"


def _catalog_entry(catalog_id="notion", *, installability="installable", auth="oauth"):
    return {
        "id": catalog_id,
        "name": catalog_id.title(),
        "installability": installability,
        "mcp": {"transport": "http", "auth": {"kind": auth}},
        "recipe_revision": 2,
    }


class FakeExtensionsService:
    def __init__(self):
        self.catalog_data = {
            "entries": [
                _catalog_entry("notion"),
                _catalog_entry("linear"),
                _catalog_entry("desktop-only", installability="unsupported"),
            ]
        }
        self.plugins = [
            {
                "id": "sample",
                "name": "Sample Plugin",
                "version": "1.0",
                "enabled": True,
                "approval": {"required": True, "approved": True},
                "mcp_servers": [
                    {
                        "name": "docs",
                        "auth_kind": "oauth",
                        "chat_status": "connected",
                    }
                ],
            }
        ]
        self.mcp_rows = [
            {
                "catalog_id": "notion",
                "server_name": "xnobrain-notion",
                "enabled": True,
                "auth_configured": True,
                "connected": False,
                "status": "needs_sign_in",
            }
        ]
        self.toolsets = [
            {"id": "web", "enabled": True, "mutable": True, "available": True},
            {"id": "locked", "enabled": False, "mutable": False, "available": True},
        ]
        self.fail = {}
        self.calls = []

    def authorize_read(self, agent_id, trusted):
        self.calls.append(("authorize", agent_id))
        if "authorize" in self.fail:
            raise self.fail["authorize"]
        return True

    def list_plugins(self, agent_id, trusted, *, recover_publication=True, read_only=False):
        self.calls.append(("plugins", agent_id, recover_publication, read_only))
        if "plugins" in self.fail:
            raise self.fail["plugins"]
        return {
            "agent_id": agent_id,
            "plugins": self.plugins,
            "mcp_servers": self.mcp_rows,
        }

    def list_toolsets(self, agent_id, trusted, *, read_only=False):
        self.calls.append(("toolsets", agent_id, read_only))
        if "toolsets" in self.fail:
            raise self.fail["toolsets"]
        return {"agent_id": agent_id, "toolsets": self.toolsets}

    def capabilities(self):
        return {"engine_capabilities": {"mcp_profile_isolation": True}}


class FakeChannelsService:
    def __init__(self):
        self.error = None
        self.calls = []

    def list_channels(self, agent_id):
        self.calls.append(agent_id)
        if self.error is not None:
            raise self.error
        return {
            "channels": [
                {"platform": "telegram", "enabled": True, "status": "connected"},
                {"platform": "slack", "enabled": True, "status": "configured"},
                {"platform": "discord", "enabled": False, "status": "disabled"},
            ],
            "social_tools": True,
        }


class FakeMCPService:
    def __init__(self):
        self.payload = {
            "servers": {
                "raw": {
                    "url": "https://mcp.example.com/mcp?key=SECRET&token=SECRET",
                    "headers": {"Authorization": "Bearer SECRET"},
                    "env": {"API_TOKEN": "SECRET"},
                    "enabled": True,
                }
            },
            "chat_status": {"raw": "pending"},
        }

    def get(self, agent_id, trusted=None):
        return self.payload


class IntegrationStatusToolTests(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict(
            os.environ,
            {
                "FT_ENABLE_AGENT_CHANNELS": "true",
                "FT_ENABLE_AGENT_EXTENSIONS": "true",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.service = FakeExtensionsService()
        self.channels = FakeChannelsService()
        self.mcp = FakeMCPService()
        self.trusted = TrustedRequestContext(subject="person-1", tenant_id="tenant-1")
        self.session = uuid.uuid4().hex

    def _call(
        self,
        args,
        *,
        trusted=None,
        mcp_grant="test-mcp-grant",
        fetch_catalog=None,
        service=None,
        channels=None,
        mcp=None,
    ):
        with (
            mock.patch.object(
                control_mcp,
                "fetch_catalog",
                fetch_catalog or (lambda _grant: (service or self.service).catalog_data),
            ),
            status.bind_run(
                service or self.service,
                self.session,
                trusted if trusted is not None else self.trusted,
                channels_service=channels or self.channels,
                mcp_grant=mcp_grant,
                mcp_service=mcp or self.mcp,
            ),
        ):
            return json.loads(status.call(status.TOOL_NAME, args, session_id=self.session))

    def test_personal_status_reports_every_section(self):
        result = self._call({})
        self.assertTrue(result["success"])
        payload = result["status"]
        self.assertEqual(
            payload["authority"],
            {"kind": "personal", "agent_id": "big-brother", "can_manage": True},
        )
        self.assertEqual(self.service.calls[0], ("authorize", "big-brother"))
        self.assertEqual(self.channels.calls, ["big-brother"])
        self.assertTrue(payload["channels"]["social_tools"])
        self.assertEqual(
            payload["channels"]["items"][0],
            {
                "platform": "telegram",
                "name": "Telegram",
                "enabled": True,
                "connected": True,
                "state": "connected",
            },
        )
        self.assertEqual(payload["mcp"]["managed"][0]["chat_status"], "needs_sign_in")
        self.assertEqual(payload["mcp"]["unmanaged"][0]["name"], "raw")
        self.assertTrue(payload["mcp"]["unmanaged"][0]["unmanaged"])
        self.assertEqual(
            payload["plugins"]["items"][0]["approval"],
            {
                "required": True,
                "approved": True,
            },
        )
        self.assertEqual(payload["toolsets"]["items"][0]["name"], "web")
        self.assertEqual(payload["catalog"]["status"], "available")
        self.assertEqual(payload["catalog"]["count"], 3)
        self.assertEqual(
            set(payload["actions"]["connect_kinds"]),
            {
                "catalog_mcp",
                "plugin_mcp",
                "custom_mcp",
                "manage_mcp",
                "channel",
                "toolset",
                "library_plugin",
            },
        )
        self.assertIn("kind='toolset'", payload["actions"]["toolset_changes"])
        self.assertIn("kind='library_plugin'", payload["actions"]["library_plugin_changes"])

    def test_authorization_failure_skips_every_section(self):
        self.service.fail["authorize"] = ServiceError(
            "profile owner mismatch", status=403, code="permission_denied"
        )
        result = self._call({"sections": ["channels", "mcp"]})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "permission_denied")
        self.assertEqual(self.channels.calls, [])
        self.assertNotIn(("plugins", "big-brother", False, True), self.service.calls)

    def test_missing_extensions_service_fails_before_channels(self):
        with status.bind_run(
            None,
            self.session,
            self.trusted,
            channels_service=self.channels,
            mcp_grant="",
            mcp_service=self.mcp,
        ):
            result = json.loads(
                status.call(
                    status.TOOL_NAME,
                    {"sections": ["channels"]},
                    session_id=self.session,
                )
            )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "integration_status_authority_unavailable")
        self.assertEqual(self.channels.calls, [])

    def test_reads_are_explicitly_read_only(self):
        self._call({})
        self.assertEqual(
            (("plugins", "big-brother", False, True) in self.service.calls),
            True,
        )
        self.assertIn(("toolsets", "big-brother", True), self.service.calls)

    def test_organization_matching_grant_is_allowed(self):
        trusted = TrustedRequestContext(
            subject="admin-1",
            tenant_id="tenant-1",
            organization_id="org-1",
            channel_manage_agent_id="research",
        )
        result = self._call({"agent_id": "research"}, trusted=trusted)
        self.assertTrue(result["success"])
        self.assertEqual(
            result["status"]["authority"],
            {"kind": "organization", "agent_id": "research", "can_manage": True},
        )

    def test_organization_other_agent_is_rejected(self):
        trusted = TrustedRequestContext(
            subject="admin-1",
            tenant_id="tenant-1",
            organization_id="org-1",
            channel_manage_agent_id="research",
        )
        result = self._call({"agent_id": "other-agent"}, trusted=trusted)
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "integration_connect_authority_required")

    def test_unbound_run_does_not_get_the_tool(self):
        agent = SimpleNamespace(tools=[], valid_tool_names=set())
        status.install_tools(agent, "not-bound", "/tmp/status-test-profile")
        self.assertEqual(agent.tools, [])

    def test_bound_run_gets_the_tool(self):
        agent = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=["web"])
        with status.bind_run(
            self.service,
            self.session,
            self.trusted,
            channels_service=self.channels,
            mcp_service=self.mcp,
        ):
            status.install_tools(agent, self.session, "/tmp/status-test-profile")
        self.assertEqual(len(agent.tools), 1)
        self.assertIn(status.TOOL_NAME, agent.valid_tool_names)
        self.assertIn(status.TOOLSET, agent.enabled_toolsets)

    def test_secrets_and_unmanaged_transports_are_stripped(self):
        result = self._call({"sections": ["mcp"]})
        rendered = json.dumps(result)
        self.assertNotIn("SECRET", rendered)
        self.assertNotIn("key=", rendered)
        self.assertNotIn("headers", rendered)
        self.assertNotIn("env", rendered)
        self.assertNotIn("Authorization", rendered)
        row = result["status"]["mcp"]["unmanaged"][0]
        self.assertEqual(row["url"], "https://mcp.example.com/mcp")
        self.assertEqual(row["transport"], "url")

    def test_brain_installed_server_is_not_reported_unmanaged(self):
        self.mcp.payload["servers"]["pkg"] = {"command": "npx", "args": ["--", "x@1"]}
        self.mcp.brain_package_info = lambda _agent, _trusted: {"pkg": {"args": [], "env": {}}}
        listed = self._call({"sections": ["mcp"]})["status"]["mcp"]["unmanaged"]
        rows = {row["name"]: row for row in listed}
        self.assertFalse(rows["pkg"]["unmanaged"])
        self.assertTrue(rows["pkg"]["brain_installed"])
        self.assertTrue(rows["raw"]["unmanaged"])
        self.assertNotIn("brain_installed", rows["raw"])

    def test_catalog_unavailable_without_grant(self):
        result = self._call({"sections": ["catalog"]}, mcp_grant="")
        self.assertEqual(result["status"]["catalog"], {"status": "unavailable", "count": 0})

    def test_catalog_unavailable_on_control_error(self):
        def _fail(_grant):
            raise ValueError("Control plugin catalog is unavailable")

        result = self._call({"sections": ["catalog"]}, fetch_catalog=_fail)
        self.assertEqual(result["status"]["catalog"], {"status": "unavailable", "count": 0})

    def test_catalog_query_returns_installable_matches(self):
        result = self._call({"sections": ["catalog"], "catalog_query": "notion"})
        catalog = result["status"]["catalog"]
        self.assertEqual(catalog["status"], "available")
        self.assertEqual(
            catalog["matches"],
            [
                {
                    "id": "notion",
                    "name": "Notion",
                    "auth_kind": "oauth",
                    "installable": True,
                }
            ],
        )

    def test_feature_flag_off_reports_disabled(self):
        with mock.patch.dict(
            os.environ,
            {
                "FT_ENABLE_AGENT_CHANNELS": "false",
                "FT_ENABLE_AGENT_EXTENSIONS": "false",
            },
        ):
            result = self._call({"sections": ["channels", "mcp", "catalog", "actions"]})
        payload = result["status"]
        for section in ("channels", "mcp", "catalog"):
            self.assertEqual(payload[section], {"status": "disabled"})
        self.assertEqual(payload["actions"]["connect_kinds"], [])
        self.assertEqual(payload["actions"]["toolset_changes"], "agent Tools tab")
        self.assertEqual(self.channels.calls, [])

    def test_section_error_does_not_hide_other_sections(self):
        self.service.fail["plugins"] = ServiceError(
            "extension runtime unavailable", status=503, code="extension_engine_unavailable"
        )
        self.channels.error = ServiceError(
            "channel runtime unavailable", status=503, code="channels_unavailable"
        )
        result = self._call({"sections": ["channels", "plugins", "toolsets", "actions"]})
        payload = result["status"]
        self.assertEqual(payload["channels"]["error"], "channels_unavailable")
        self.assertEqual(payload["plugins"]["error"], "extension_engine_unavailable")
        self.assertTrue(payload["toolsets"]["items"])
        self.assertIn("connect_kinds", payload["actions"])

    def test_sections_filter_and_invalid_arguments(self):
        result = self._call({"sections": ["toolsets", "toolsets"]})
        self.assertEqual(list(result["status"]), ["authority", "toolsets"])
        empty = self._call({"sections": []})
        self.assertEqual(list(empty["status"]), ["authority"])
        invalid = self._call({"headers": {"Authorization": "secret"}})
        self.assertEqual(invalid["error"]["code"], "invalid_integration_status_request")


class FakeAgents:
    def __init__(self, profile: Path):
        self.profile = profile

    def profile_path(self, _agent_id: str) -> Path:
        return self.profile


class IntegrationStatusReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        data = Path(self.temporary.name) / "data"
        profiles = data / "profiles"
        self.profile = profiles / "research"
        self.profile.mkdir(parents=True)
        self.repository = FileRepository(data, profiles)
        self.service = ExtensionsService(self.repository, FakeAgents(self.profile))
        self.trusted = TrustedRequestContext(
            subject="admin-1",
            tenant_id="tenant-1",
            organization_id="org-1",
            channel_manage_agent_id="research",
        )
        self.session = uuid.uuid4().hex

    @staticmethod
    def _snapshot(root: Path) -> dict:
        snapshot = {
            ".": (root.stat().st_mtime_ns, root.stat().st_size),
        }
        for path in sorted(root.rglob("*")):
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            snapshot[relative] = (
                "dir" if path.is_dir() else path.read_bytes(),
                info.st_mtime_ns,
                info.st_size,
            )
        return snapshot

    def test_status_never_writes_the_profile_or_owner_marker(self):
        before = self._snapshot(self.profile)
        with (
            mock.patch.object(extension_engine, "plugin_inventory", return_value=[]),
            mock.patch.object(extension_engine, "mcp_status", return_value=[]),
            mock.patch.object(
                extension_engine,
                "toolset_inventory",
                return_value=[{"id": "web", "enabled": True, "mutable": True, "available": True}],
            ),
            status.bind_run(
                self.service,
                self.session,
                self.trusted,
                channels_service=FakeChannelsService(),
                mcp_grant="",
                mcp_service=FakeMCPService(),
            ),
        ):
            result = json.loads(
                status.call(
                    status.TOOL_NAME,
                    {"sections": ["mcp", "plugins", "toolsets"]},
                    session_id=self.session,
                )
            )
        self.assertTrue(result["success"])
        self.assertEqual(self._snapshot(self.profile), before)
        self.assertFalse((self.profile / ".community-profile-owner.json").exists())

    def test_personal_foreign_owner_is_rejected_before_channels(self):
        (self.profile / ".community-profile-owner.json").write_text(
            json.dumps({"subject": "someone-else", "tenant_id": "tenant-1", "organization_id": ""}),
            encoding="utf-8",
        )
        channels = FakeChannelsService()
        before = self._snapshot(self.profile)
        trusted = TrustedRequestContext(subject="person-1", tenant_id="tenant-1")
        with (
            mock.patch.object(extension_engine, "plugin_inventory", return_value=[]),
            mock.patch.object(extension_engine, "mcp_status", return_value=[]),
            status.bind_run(
                self.service,
                self.session,
                trusted,
                channels_service=channels,
                mcp_grant="",
                mcp_service=FakeMCPService(),
            ),
        ):
            result = json.loads(
                status.call(
                    status.TOOL_NAME,
                    {"sections": ["channels"]},
                    session_id=self.session,
                )
            )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "permission_denied")
        self.assertEqual(channels.calls, [])
        self.assertEqual(self._snapshot(self.profile), before)


class FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}

    async def status(self):
        return {"available": True, "provider_count": 0}


class BrainIntegrationsSkillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.root = base / "root"
        self.profiles = base / "profiles"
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
        self.environment = mock.patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": self.temporary.name,
                "RUNTIME_INCLUDE_PACKAGED_SKILLS": "false",
                "HERMES_INSTALL_DIR": "",
                "HERMES_BUNDLED_SKILLS": "",
                "RUNTIME_ACCOUNTING_MODE": "legacy",
                "RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        app = XNOBrainApplication(
            AgentManager(
                root_profile=self.root,
                profiles_root=self.profiles,
                legacy_agents_root=base / "legacy-agents",
            ),
            GlobalConfigManager(root_profile=self.root),
            FakeRouter(),
        )
        fastapi_app = FastAPI()
        app.register(fastapi_app)
        self.service = app.service

    def _skill_dir(self, profile: Path) -> Path:
        return profile / "skills" / "brain" / "brain-integrations"

    def _assert_installed(self, skill_dir: Path, packaged: Path = PACKAGED) -> None:
        for path in sorted(packaged.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(packaged)
            self.assertEqual((skill_dir / relative).read_bytes(), path.read_bytes())

    async def test_startup_installs_the_skill_for_brain_only(self):
        other = self.profiles / "worker"
        other.mkdir(parents=True)
        (other / "config.yaml").write_text("model:\n  default: auto\n", encoding="utf-8")
        legacy = self.root / "skills" / "big-brother" / "brain-integrations"
        legacy.mkdir(parents=True)
        (legacy / "SKILL.md").write_text("legacy guidance\n", encoding="utf-8")

        await self.service.ensure_default_agent()

        self._assert_installed(self._skill_dir(self.root))
        self.assertFalse(self._skill_dir(other).exists())
        self.assertFalse(legacy.exists())
        archived = list(
            (self.root / "snapshots" / "migrations").glob("legacy-brain-integrations-*")
        )
        self.assertEqual(len(archived), 1)
        self.assertEqual(
            (archived[0] / "SKILL.md").read_text(encoding="utf-8"), "legacy guidance\n"
        )

    async def test_startup_resyncs_changed_packaged_files_and_reenables(self):
        await self.service.ensure_default_agent()
        skill_dir = self._skill_dir(self.root)
        (skill_dir / "SKILL.md").write_text("tampered\n", encoding="utf-8")
        packaged_copy = Path(self.temporary.name) / "packaged-skill"
        shutil.copytree(PACKAGED, packaged_copy)
        (packaged_copy / "references" / "mcp.md").write_text(
            "changed packaged content\n", encoding="utf-8"
        )
        config = yaml.safe_load((self.root / "config.yaml").read_text(encoding="utf-8"))
        config.setdefault("skills", {})["disabled"] = ["brain-integrations"]
        (self.root / "config.yaml").write_text(
            yaml.safe_dump(config, sort_keys=False), encoding="utf-8"
        )

        with mock.patch("xnobrain.services.agents._BRAIN_INTEGRATIONS_SKILL_ROOT", packaged_copy):
            await self.service.ensure_default_agent()

        self._assert_installed(skill_dir, packaged_copy)
        self.assertEqual(
            (skill_dir / "references" / "mcp.md").read_text(encoding="utf-8"),
            "changed packaged content\n",
        )
        disabled = (
            yaml.safe_load((self.root / "config.yaml").read_text(encoding="utf-8"))
            .get("skills", {})
            .get("disabled", [])
        )
        self.assertNotIn("brain-integrations", disabled)

    def test_skill_forbids_cli_changes_and_hermes_index_install_fallback(self):
        skill = (PACKAGED / "SKILL.md").read_text(encoding="utf-8")
        plugins = (PACKAGED / "references" / "plugins.md").read_text(encoding="utf-8")
        self.assertIn("Never change integrations through the CLI", skill)
        self.assertIn("`agent tools` enable or disable", skill)
        self.assertIn("`-p PROFILE`", skill)
        self.assertIn("`library_plugin_unknown`", skill)
        self.assertIn("not in the XNOBrain Library", skill)
        self.assertIn("Hermes plugin index", plugins)
        self.assertIn("`library_plugin_unknown`", plugins)
        self.assertIn("not available through XNOBrain yet", plugins)


if __name__ == "__main__":
    unittest.main()
