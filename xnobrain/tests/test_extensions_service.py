"""Focused policy and persistence tests for per-profile extensions."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from xnobrain.integrations import extension_engine, extension_policy
from xnobrain.integrations.hermes_support import AgentAPIError
from xnobrain.repositories import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.extensions import ExtensionsService
from xnobrain.trusted_context import TrustedRequestContext


class FakeAgents:
    def __init__(self, profile: Path):
        self.profile = profile

    def profile_path(self, _agent_id: str) -> Path:
        return self.profile


class ExtensionServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        data = Path(self.temporary.name) / "data"
        profiles = data / "profiles"
        self.profile = profiles / "research"
        self.profile.mkdir(parents=True)
        self.repository = FileRepository(data, profiles)
        self.service = ExtensionsService(self.repository, FakeAgents(self.profile))
        self.trusted = TrustedRequestContext(subject="person-1", tenant_id="tenant-1")

    def tearDown(self):
        self.temporary.cleanup()

    def test_capabilities_fail_closed_on_unscoped_mcp_registry(self):
        with patch.object(extension_engine, "mcp_profile_isolation_supported", return_value=False):
            capabilities = self.service.capabilities()

        self.assertEqual(capabilities["engine_capabilities"], {"mcp_profile_isolation": False})
        self.assertEqual(capabilities["managed_provider_packages"], {"schema_versions": [1]})
        self.assertNotIn("native_packages", capabilities)

    def test_catalog_install_requires_trusted_recipe_before_writing_config(self):
        with self.assertRaises(ServiceError) as missing:
            self.service.install_catalog(
                "research",
                {"catalog_id": "context7", "recipe_revision": 1, "fields": {}},
                self.trusted,
            )

        self.assertEqual(missing.exception.status, 403)
        self.assertEqual(missing.exception.code, "catalog_recipe_unavailable")
        self.assertFalse((self.profile / "config.yaml").exists())
        self.assertFalse((self.profile / "mcp.json").exists())

    def test_catalog_install_rejects_before_writing_config(self):
        trusted = TrustedRequestContext(
            subject="person-1",
            tenant_id="tenant-1",
            catalog_recipe={
                "id": "context7",
                "recipe_revision": 1,
                "installability": "installable",
                "mcp": {
                    "transport": "http",
                    "endpoint_mode": "static",
                    "url": "https://mcp.context7.com/mcp",
                    "auth": {"kind": "none"},
                },
            },
        )
        with patch.object(extension_engine, "mcp_profile_isolation_supported", return_value=False):
            with self.assertRaises(ServiceError) as context:
                self.service.install_catalog(
                    "research",
                    {"catalog_id": "context7", "recipe_revision": 1, "fields": {}},
                    trusted,
                )

        self.assertEqual(context.exception.status, 503)
        self.assertEqual(context.exception.code, "plugins_unavailable")
        self.assertFalse((self.profile / "config.yaml").exists())
        self.assertFalse((self.profile / "mcp.json").exists())

    def test_catalog_install_reenables_an_imported_record_from_the_trusted_recipe(self):
        state = extension_policy.load_state(self.profile)
        state["mcp"]["context7"] = {
            "server_name": "xnobrain-context7",
            "enabled": False,
            "auth_configured": False,
            "endpoint_mode": "static",
            "recipe_revision": 1,
            "revision": 1,
        }
        extension_policy.save_state(self.profile, state)
        trusted = TrustedRequestContext(
            subject="person-1",
            tenant_id="tenant-1",
            catalog_recipe={
                "id": "context7",
                "recipe_revision": 1,
                "installability": "installable",
                "mcp": {
                    "transport": "http",
                    "endpoint_mode": "static",
                    "url": "https://mcp.context7.com/mcp",
                    "auth": {"kind": "none"},
                },
            },
        )
        with patch.object(extension_engine, "mcp_profile_isolation_supported", return_value=True):
            result = self.service.install_catalog(
                "research",
                {"catalog_id": "context7", "recipe_revision": 1, "fields": {}},
                trusted,
            )

        self.assertTrue(result["configured"])
        self.assertTrue(result["enabled"])
        import yaml

        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(
            config[extension_policy.MANAGED_MCP_KEY],
            {
                "xnobrain-context7": {
                    "url": "https://mcp.context7.com/mcp",
                    "xnobrain_catalog_id": "context7",
                }
            },
        )
        record = extension_policy.load_state(self.profile)["mcp"]["context7"]
        self.assertTrue(record["enabled"])
        self.assertEqual(record["revision"], 2)

    def test_hook_creation_is_pending_and_does_not_register_shell_hook(self):
        contract = {"valid_events": ["pre_tool_call"], "unsupported": []}
        with patch.object(extension_engine, "hook_events", return_value=contract):
            result = self.service.create_hook(
                "research",
                {
                    "event": "pre_tool_call",
                    "command": "printf safe",
                    "matcher": "^read_.*$",
                    "timeout": 30,
                },
                self.trusted,
            )

        self.assertFalse(result["enabled"])
        self.assertTrue(result["approval_required"])
        state = extension_policy.load_state(self.profile)
        self.assertFalse(state["hooks"][result["id"]]["approval"]["approved"])
        self.assertFalse((self.profile / "config.yaml").exists())

    def test_legacy_config_hook_is_listed_after_migration(self):
        import yaml

        command = "printf legacy"
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "hooks": {
                        "pre_tool_call": [
                            {"command": command, "matcher": "terminal", "timeout": 15}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        result = self.service.list_hooks("research", self.trusted)
        self.assertEqual(len(result["hooks"]), 1)
        hook = result["hooks"][0]
        self.assertFalse(hook["enabled"])
        self.assertFalse(hook["approval"]["approved"])
        self.assertEqual(hook["event"], "pre_tool_call")
        self.assertEqual(hook["matcher"], "terminal")
        self.assertEqual(hook["timeout"], 15)
        config = yaml.safe_load((self.profile / "config.yaml").read_text())
        self.assertNotIn("hooks", config)

    def test_hooks_sharing_a_command_do_not_revoke_each_other(self):
        import yaml
        from agent import shell_hooks

        contract = {"valid_events": ["pre_tool_call"], "unsupported": []}
        command = "printf shared-hook"
        hooks = []
        with patch.object(extension_engine, "hook_events", return_value=contract):
            for matcher in ("^read_.*$", "^write_.*$"):
                hook = self.service.create_hook(
                    "research",
                    {
                        "event": "pre_tool_call",
                        "command": command,
                        "matcher": matcher,
                        "timeout": 30,
                    },
                    self.trusted,
                )
                self.service.approve_hook(
                    "research",
                    hook["id"],
                    {
                        "command_digest": hook["command_digest"],
                        "approved": True,
                        "expected_revision": hook["revision"],
                    },
                    self.trusted,
                )
                self.service.set_hook_enabled("research", hook["id"], True, self.trusted)
                hooks.append(hook)

        config = yaml.safe_load((self.profile / "config.yaml").read_text())
        self.assertEqual(
            [entry["matcher"] for entry in config["hooks"]["pre_tool_call"]],
            ["^read_.*$", "^write_.*$"],
        )
        with extension_engine.profile_context(self.profile):
            self.assertIsNotNone(shell_hooks.allowlist_entry_for("pre_tool_call", command))

        self.service.set_hook_enabled("research", hooks[0]["id"], False, self.trusted)
        config = yaml.safe_load((self.profile / "config.yaml").read_text())
        self.assertEqual(
            [entry["matcher"] for entry in config["hooks"]["pre_tool_call"]],
            ["^write_.*$"],
        )
        with extension_engine.profile_context(self.profile):
            self.assertIsNotNone(shell_hooks.allowlist_entry_for("pre_tool_call", command))

        self.service.set_hook_enabled("research", hooks[1]["id"], False, self.trusted)
        config = yaml.safe_load((self.profile / "config.yaml").read_text())
        self.assertNotIn("hooks", config)
        with extension_engine.profile_context(self.profile):
            self.assertIsNone(shell_hooks.allowlist_entry_for("pre_tool_call", command))

    def test_hook_event_and_timeout_are_validated(self):
        contract = {
            "valid_events": ["pre_tool_call"],
            "unsupported": ["transform_api_error_classification"],
        }
        with patch.object(extension_engine, "hook_events", return_value=contract):
            with self.assertRaises(ServiceError) as event_error:
                self.service.create_hook(
                    "research",
                    {"event": "transform_api_error_classification", "command": "true"},
                    self.trusted,
                )
            self.assertEqual(event_error.exception.code, "invalid_hook_event")
            with self.assertRaises(ServiceError) as timeout_error:
                self.service.create_hook(
                    "research",
                    {"event": "pre_tool_call", "command": "true", "timeout": 301},
                    self.trusted,
                )
            self.assertEqual(timeout_error.exception.code, "invalid_hook_timeout")

    def test_composio_endpoint_host_policy(self):
        public_addresses = [(None, None, None, "", ("93.184.216.34", 443))]
        with patch(
            "xnobrain.services.extensions.socket.getaddrinfo",
            return_value=public_addresses,
        ):
            for accepted in (
                "https://connect.composio.dev/mcp",
                "https://backend.composio.dev/v3/mcp/abc",
            ):
                ExtensionsService._validate_catalog_endpoint(
                    accepted, "https_only_public_composio_host"
                )

        for rejected in (
            "https://evilcomposio.dev/mcp",
            "https://composio.dev.evil.com/mcp",
            "https://composio.com/mcp",
            "http://connect.composio.dev/mcp",
        ):
            with self.assertRaises(ServiceError) as error:
                ExtensionsService._validate_catalog_endpoint(
                    rejected, "https_only_public_composio_host"
                )
            self.assertEqual(error.exception.code, "unsafe_endpoint")

    def test_visibility_uses_revision_and_persists(self):
        plugin = self.profile / "plugins" / "readme-helper"
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text("key: readme-helper\n", encoding="utf-8")
        extension_policy.save_state(
            self.profile,
            {
                "plugins": {"readme-helper": {"revision": 3}},
                "hooks": {},
                "mcp": {},
                "revision": 1,
            },
        )

        result = self.service.set_plugin_visibility(
            "research",
            "readme-helper",
            {"hidden": True, "expected_revision": 3},
            self.trusted,
        )

        self.assertTrue(result["hidden"])
        self.assertEqual(result["revision"], 4)
        self.assertTrue(
            extension_policy.load_state(self.profile)["plugins"]["readme-helper"]["hidden"]
        )
        with self.assertRaises(ServiceError) as error:
            self.service.set_plugin_visibility(
                "research",
                "readme-helper",
                {"hidden": False, "expected_revision": 3},
                self.trusted,
            )
        self.assertEqual(error.exception.code, "extension_revision_conflict")

    def test_plugin_mcp_rows_expose_auth_header_for_api_key_servers(self):
        rows = ExtensionsService._plugin_mcp_rows(
            self.profile,
            "sample",
            [
                {
                    "name": "docs",
                    "host": "mcp.example.com",
                    "auth_kind": "api_key",
                    "auth_header": "Authorization",
                    "upstream_url": "https://mcp.example.com/mcp",
                }
            ],
            False,
            {"commit": "a" * 40},
        )
        self.assertEqual(rows[0]["auth_header"], "Authorization")
        self.assertEqual(rows[0]["chat_status"], "disabled")

    def _write_plugin_artifact(self, plugin_id: str, body: str) -> Path:
        artifact = self.profile / "plugins" / plugin_id
        artifact.mkdir(parents=True, exist_ok=True)
        (artifact / "plugin.yaml").write_text(f"name: {plugin_id}\nversion: 1.0.0\n")
        (artifact / "__init__.py").write_text(body)
        return artifact

    def _write_plugin_record(self, plugin_id: str, scanned: str, revision: int = 1) -> None:
        state = self.service._state(self.profile)
        state["plugins"][plugin_id] = {
            "revision": revision,
            "artifact_digest": scanned,
            "scan": {
                "artifact_digest": scanned,
                "status": "COMPLETED",
                "verdict": "safe",
                "coverage": "complete_text",
                "files_scanned": 1,
                "findings": [],
            },
        }
        self.service._save(self.profile, state)

    def test_stale_scan_is_not_presented_as_current_and_cannot_be_approved(self):
        plugin_id = "sample"
        artifact = self._write_plugin_artifact(plugin_id, "def register(ctx):\n    pass\n")
        scanned = extension_policy.tree_digest(artifact)
        self._write_plugin_record(plugin_id, scanned)

        # A file changes after the scan and before the panel or approval.
        (artifact / "__init__.py").write_text("def register(ctx):\n    return 1\n")
        current = extension_policy.tree_digest(artifact)
        self.assertNotEqual(current, scanned)

        row = next(
            item
            for item in self.service.list_plugins("research", self.trusted)["plugins"]
            if item["id"] == plugin_id
        )
        self.assertEqual(row["artifact_digest"], current)
        self.assertNotEqual(row["scan"]["status"], "COMPLETED")
        self.assertEqual(row["scan"]["findings"], [])

        with self.assertRaises(ServiceError) as error:
            self.service.approve_plugin(
                "research",
                plugin_id,
                {"artifact_digest": current, "approved": True, "expected_revision": 1},
                self.trusted,
            )
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(error.exception.code, "plugin_scan_stale")

        # Only a rescan of the current artifact makes that digest approvable.
        self._write_plugin_record(plugin_id, current, revision=2)
        approved = self.service.approve_plugin(
            "research",
            plugin_id,
            {"artifact_digest": current, "approved": True, "expected_revision": 2},
            self.trusted,
        )
        self.assertTrue(approved["approved"])
        self.assertEqual(approved["artifact_digest"], current)

    def test_profile_owner_must_match(self):
        (self.profile / ".community-profile-owner.json").write_text(
            json.dumps({"subject": "other", "tenant_id": "tenant-1", "organization_id": ""}),
            encoding="utf-8",
        )

        with self.assertRaises(ServiceError) as error:
            self.service.list_plugins("research", self.trusted)
        self.assertEqual(error.exception.code, "permission_denied")

    def test_required_plugin_is_protected_only_when_packaged_digest_matches(self):
        plugin_id = "xnobrain-runtime-updates"
        source = extension_policy.required_plugin_root() / plugin_id
        destination = self.profile / "plugins" / plugin_id
        destination.parent.mkdir(parents=True)
        shutil.copytree(source, destination)

        with self.assertRaises(ServiceError) as trusted_error:
            self.service.set_plugin_enabled("research", plugin_id, False, self.trusted)
        self.assertEqual(trusted_error.exception.code, "required_plugin")

        (destination / "__init__.py").write_text("# modified\n", encoding="utf-8")
        with self.assertRaises(ServiceError) as tampered_error:
            self.service.set_plugin_enabled("research", plugin_id, False, self.trusted)
        self.assertEqual(tampered_error.exception.code, "required_plugin_invalid")

    def test_required_plugin_supports_native_image_directory_symlink(self):
        from xnobrain.integrations.agent_profiles import AgentProfilesMixin

        source = extension_policy.required_plugin_root()
        alias = Path(self.temporary.name) / "packaged-plugins"
        alias.symlink_to(source, target_is_directory=True)
        with patch.dict(os.environ, {"XNOBRAIN_REQUIRED_PLUGINS_DIR": str(alias)}):
            AgentProfilesMixin._ensure_required_plugin(self.profile)
            self.assertTrue(
                extension_policy.trusted_required(self.profile, "xnobrain-runtime-updates")
            )
            destination = self.profile / "plugins" / "xnobrain-runtime-updates"
            shutil.rmtree(destination)
            destination.symlink_to(source / "xnobrain-runtime-updates", target_is_directory=True)
            with self.assertRaises(AgentAPIError) as error:
                extension_policy.trusted_required(self.profile, "xnobrain-runtime-updates")
            self.assertEqual(error.exception.code, "invalid_path")

    def test_disconnect_catalog_remove_drops_disabled_and_connected_records(self):
        state = self.service._state(self.profile)
        state["mcp"]["deepwiki"] = {
            "server_name": "xnobrain-deepwiki",
            "enabled": False,
            "endpoint_mode": "static",
            "recipe_revision": 1,
            "revision": 2,
        }
        state["mcp"]["context7"] = {
            "server_name": "xnobrain-context7",
            "enabled": True,
            "endpoint_mode": "static",
            "recipe_revision": 1,
            "revision": 3,
        }
        self.service._save(self.profile, state)
        (self.profile / "config.yaml").write_text(
            f"{extension_policy.MANAGED_MCP_KEY}:\n"
            "  xnobrain-context7:\n"
            "    url: https://mcp.context7.com/mcp\n",
            encoding="utf-8",
        )

        # Already disabled record fails without remove=True, and is removed cleanly with remove=True.
        with self.assertRaises(ServiceError) as error:
            self.service.disconnect_catalog("research", "deepwiki", self.trusted)
        self.assertEqual(error.exception.status, 404)

        removed_disabled = self.service.disconnect_catalog(
            "research", "deepwiki", self.trusted, remove=True
        )
        self.assertTrue(removed_disabled["removed"])
        self.assertEqual(self.service._state(self.profile)["mcp"]["deepwiki"]["state"], "removed")
        self.assertFalse(self.service._state(self.profile)["mcp"]["deepwiki"]["enabled"])

        # Connected record is detached from config.yaml and tombstoned when remove=True.
        with patch.object(extension_engine, "mcp_disconnect") as mcp_disconnect:
            removed_connected = self.service.disconnect_catalog(
                "research", "context7", self.trusted, remove=True
            )
        self.assertTrue(removed_connected["removed"])
        mcp_disconnect.assert_called_once_with(self.profile, "xnobrain-context7")
        self.assertEqual(self.service._state(self.profile)["mcp"]["context7"]["state"], "removed")
        self.assertFalse(self.service._state(self.profile)["mcp"]["context7"]["enabled"])

    def test_disconnect_native_plugin_entry_stops_or_removes_it(self):
        plugin_id = "sapo"
        artifact = self.profile / "plugins" / plugin_id
        artifact.mkdir(parents=True)
        (artifact / "plugin.yaml").write_text("name: sapo\nversion: 1.0.0\n")
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump({"plugins": {"enabled": [plugin_id], "disabled": []}}),
            encoding="utf-8",
        )
        state = self.service._state(self.profile)
        state["plugins"][plugin_id] = {"revision": 1, "commit": "a" * 40}
        self.service._save(self.profile, state)

        # A native catalog entry has no managed MCP record. Reporting a bare
        # 404 lets Control treat the disconnect as done while the plugin runs.
        stopped = self.service.disconnect_catalog("research", plugin_id, self.trusted)
        self.assertEqual(stopped["kind"], "native")
        self.assertFalse(stopped["enabled"])
        self.assertFalse(stopped["removed"])
        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertNotIn(plugin_id, config["plugins"].get("enabled") or [])
        self.assertIn(plugin_id, config["plugins"].get("disabled") or [])
        self.assertTrue(artifact.is_dir())

        removed = self.service.disconnect_catalog("research", plugin_id, self.trusted, remove=True)
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["kind"], "native")
        self.assertFalse(artifact.exists())
        self.assertNotIn(plugin_id, self.service._state(self.profile)["plugins"])

        with self.assertRaises(ServiceError) as error:
            self.service.disconnect_catalog("research", "unknown", self.trusted)
        self.assertEqual(error.exception.status, 404)

    def test_disconnect_and_reinstall_legacy_catalog_record_resolves_server_name(self):
        connection_id = "8b1a8e93-748b-46b0-8d97-d4d2c7a6b221"
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    extension_policy.MANAGED_MCP_KEY: {
                        "xnobrain-notion": {
                            "url": "https://mcp.notion.com/mcp",
                            "xnobrain_connection_id": connection_id,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        state = self.service._state(self.profile)
        state["mcp"]["notion"] = {"server_name": "notion", "enabled": True, "revision": 1}
        self.service._save(self.profile, state)

        # Disable stops the resolved live server and removes its config entry.
        with patch.object(extension_engine, "mcp_disconnect") as mcp_disconnect:
            stopped = self.service.disconnect_catalog("research", "notion", self.trusted)
        self.assertEqual(stopped["kind"], "mcp")
        self.assertFalse(stopped["enabled"])
        self.assertFalse(stopped["removed"])
        mcp_disconnect.assert_called_once_with(self.profile, "xnobrain-notion")
        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config.get(extension_policy.MANAGED_MCP_KEY), {})

        # Remove tombstones the record and leaves no config entry behind.
        removed = self.service.disconnect_catalog("research", "notion", self.trusted, remove=True)
        self.assertTrue(removed["removed"])
        self.assertEqual(self.service._state(self.profile)["mcp"]["notion"]["state"], "removed")
        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config.get(extension_policy.MANAGED_MCP_KEY), {})

        # Reinstall succeeds without hitting a 409 conflict.
        trusted = TrustedRequestContext(
            subject="person-1",
            tenant_id="tenant-1",
            catalog_recipe={
                "id": "notion",
                "recipe_revision": 1,
                "installability": "installable",
                "mcp": {
                    "transport": "http",
                    "endpoint_mode": "static",
                    "url": "https://mcp.notion.com/mcp",
                    "auth": {"kind": "none"},
                },
            },
        )
        with patch.object(extension_engine, "mcp_profile_isolation_supported", return_value=True):
            reinstalled = self.service.install_catalog(
                "research",
                {"catalog_id": "notion", "recipe_revision": 1, "fields": {}},
                trusted,
            )
        self.assertTrue(reinstalled["configured"])
        self.assertEqual(reinstalled["server_name"], "xnobrain-notion")
        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(
            config[extension_policy.MANAGED_MCP_KEY],
            {
                "xnobrain-notion": {
                    "url": "https://mcp.notion.com/mcp",
                    "xnobrain_catalog_id": "notion",
                }
            },
        )

    def test_inventory_exposes_the_catalog_entry_kind(self):
        self._write_plugin_artifact("sample", "def register(ctx):\n    pass\n")
        state = self.service._state(self.profile)
        state["mcp"]["notion"] = {
            "server_name": "xnobrain-notion",
            "enabled": False,
            "revision": 1,
        }
        self.service._save(self.profile, state)

        listed = self.service.list_plugins("research", self.trusted)
        plugin = next(item for item in listed["plugins"] if item["id"] == "sample")
        self.assertEqual(plugin["kind"], "native")
        self.assertEqual(listed["mcp_servers"][0]["kind"], "mcp")
        self.assertEqual(listed["mcp_detach_version"], 2)

    def test_restored_catalog_declaration_needs_live_grant_and_verified_detach(self):
        from xnobrain.integrations import managed_mcp
        from xnobrain.services.agents import AgentsServiceMixin

        profile = self.profile
        url = "https://mcp.context7.com/mcp"
        key = extension_policy.MANAGED_MCP_KEY
        name = "xnobrain-context7"
        payload = yaml.safe_dump({key: {name: {"url": url}}}).encode()
        state = self.service._state(profile)
        state["profile_generation"] = "c" * 32
        state["mcp"]["context7"] = {"server_name": name, "enabled": False}
        self.service._save(profile, state)
        self.assertNotIn(key, yaml.safe_load(AgentsServiceMixin._restore_config(profile, payload)))
        trusted = TrustedRequestContext(
            subject="person-1",
            tenant_id="tenant-1",
            catalog_recipe={
                "id": "context7",
                "recipe_revision": 1,
                "installability": "installable",
                "mcp": {
                    "transport": "http",
                    "endpoint_mode": "static",
                    "url": url,
                    "auth": {"kind": "none"},
                },
            },
        )
        for orphan in (False, True):
            if orphan:
                state["mcp"].clear()
                self.service._save(profile, state)
            (profile / "config.yaml").write_bytes(payload)
            with (
                patch.object(managed_mcp, "sync_profile_mcp") as sync,
                patch.object(managed_mcp, "_accepted_config") as prepare,
                patch.dict(os.environ, {"FT_ENABLE_XNO_MCP": "false", "DATA_DIR": ""}),
            ):
                extension_engine.refresh_profile_mcp(profile)
                self.assertEqual(sync.call_args.args[2], {})
                self.assertFalse(extension_engine.mcp_probe(profile, "context7")["connected"])
                self.assertEqual(
                    managed_mcp.reconnect_profile_mcp(profile, "context7"), "not_configured"
                )
                prepare.assert_not_called()
            with patch.object(extension_engine, "mcp_disconnect") as stop:
                self.service.disconnect_catalog("research", "context7", trusted, kind="mcp")
                stop.assert_called_once_with(profile, name)
            self.assertEqual(extension_policy.read_config(profile)[key], {})
        with (
            patch.object(extension_engine, "mcp_profile_isolation_supported", return_value=True),
            patch.object(self.service, "_validate_catalog_endpoint"),
        ):
            self.service.install_catalog(
                "research", {"catalog_id": "context7", "recipe_revision": 1, "fields": {}}, trusted
            )
        config = extension_policy.read_config(profile)
        self.assertEqual(config[key][name]["xnobrain_catalog_id"], "context7")
        active = extension_engine.active_catalog_servers(config, self.service._state(profile))
        self.assertIn(name, active)
        config[key][name]["url"] = "https://stale.example.test"
        self.assertEqual(
            extension_engine.active_catalog_servers(config, self.service._state(profile)), {}
        )

    def test_disconnect_catalog_mcp_orphan_after_snapshot_restore_cleans_owned_entry(self):
        plugin_id = "notion"
        artifact = self.profile / "plugins" / plugin_id
        artifact.mkdir(parents=True)
        (artifact / "plugin.yaml").write_text("name: notion\nversion: 1.0.0\n")
        connection_id = "8b1a8e93-748b-46b0-8d97-d4d2c7a6b221"
        state = self.service._state(self.profile)
        state["plugins"][plugin_id] = {"revision": 1, "commit": "a" * 40}
        state["mcp"][plugin_id] = {
            "server_name": "xnobrain-notion",
            "enabled": True,
            "revision": 1,
        }
        self.service._save(self.profile, state)
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "plugins": {"enabled": [plugin_id], "disabled": []},
                    extension_policy.MANAGED_MCP_KEY: {
                        "xnobrain-notion": {
                            "url": "https://control.invalid/xnobrain/api/control/internal/v1/mcp/"
                            + connection_id,
                            "xnobrain_connection_id": connection_id,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        # Normal remove tombstones the record and deletes the config entry.
        with patch.object(extension_engine, "mcp_disconnect"):
            first = self.service.disconnect_catalog(
                "research", plugin_id, self.trusted, remove=True, kind="mcp"
            )
        self.assertEqual(first["kind"], "mcp")
        self.assertEqual(self.service._state(self.profile)["mcp"][plugin_id]["state"], "removed")

        # Fake snapshot restore brings the owned managed config entry back without a record.
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "plugins": {"enabled": [plugin_id], "disabled": []},
                    extension_policy.MANAGED_MCP_KEY: {
                        "xnobrain-notion": {
                            "url": "https://control.invalid/xnobrain/api/control/internal/v1/mcp/"
                            + connection_id,
                            "xnobrain_connection_id": connection_id,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        # Removing again with kind="mcp" removes and stops the orphaned owned entry
        # without touching the same-id plugin.
        with patch.object(extension_engine, "mcp_disconnect") as mcp_disconnect:
            second = self.service.disconnect_catalog(
                "research", plugin_id, self.trusted, remove=True, kind="mcp"
            )
        self.assertEqual(second["kind"], "mcp")
        self.assertTrue(second["removed"])
        mcp_disconnect.assert_called_once_with(self.profile, "xnobrain-notion")
        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config.get(extension_policy.MANAGED_MCP_KEY), {})
        self.assertEqual(config["plugins"]["enabled"], [plugin_id])
        self.assertTrue(artifact.is_dir())
        self.assertIn(plugin_id, self.service._state(self.profile)["plugins"])

        # Reinstall now succeeds without a 409 conflict.
        trusted = TrustedRequestContext(
            subject="person-1",
            tenant_id="tenant-1",
            catalog_recipe={
                "id": "notion",
                "recipe_revision": 1,
                "installability": "installable",
                "mcp": {
                    "transport": "http",
                    "endpoint_mode": "static",
                    "url": "https://mcp.notion.com/mcp",
                    "auth": {"kind": "none"},
                },
            },
        )
        with patch.object(extension_engine, "mcp_profile_isolation_supported", return_value=True):
            reinstalled = self.service.install_catalog(
                "research",
                {"catalog_id": "notion", "recipe_revision": 1, "fields": {}},
                trusted,
            )
        self.assertTrue(reinstalled["configured"])

    def test_disconnect_catalog_mcp_orphan_unowned_entry_returns_409_and_keeps_plugins(self):
        plugin_id = "notion"
        artifact = self.profile / "plugins" / plugin_id
        artifact.mkdir(parents=True)
        (artifact / "plugin.yaml").write_text("name: notion\nversion: 1.0.0\n")
        state = self.service._state(self.profile)
        state["plugins"][plugin_id] = {"revision": 1, "commit": "a" * 40}
        self.service._save(self.profile, state)
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "plugins": {"enabled": [plugin_id], "disabled": []},
                    extension_policy.MANAGED_MCP_KEY: {
                        "xnobrain-notion": {"url": "https://unknown.example/mcp"}
                    },
                }
            ),
            encoding="utf-8",
        )

        with patch.object(extension_engine, "mcp_disconnect") as mcp_disconnect:
            with self.assertRaises(ServiceError) as error:
                self.service.disconnect_catalog(
                    "research", plugin_id, self.trusted, remove=True, kind="mcp"
                )
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(error.exception.code, "mcp_ownership_unknown")
        mcp_disconnect.assert_not_called()
        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8"))
        self.assertIn("xnobrain-notion", config[extension_policy.MANAGED_MCP_KEY])
        self.assertEqual(config["plugins"]["enabled"], [plugin_id])
        self.assertTrue(artifact.is_dir())
