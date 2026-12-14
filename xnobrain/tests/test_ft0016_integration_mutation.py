"""Focused tests for FT0016 integration mutation contract (Section 2: Runtime)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from xnobrain.integrations import extension_engine, extension_imports, extension_policy
from xnobrain.integrations.hermes import AgentManager
from xnobrain.integrations.hermes_commands import HermesCommandsMixin
from xnobrain.integrations.runtime_gateway import _verified_catalog_recipe_headers
from xnobrain.repositories import FileRepository
from xnobrain.services.agents import AgentsServiceMixin
from xnobrain.services.base import ServiceError
from xnobrain.services.extensions import ExtensionsService
from xnobrain.services.mcp import MCPService
from xnobrain.services.portability_imports import ImportPreparation
from xnobrain.services.team_runs import TeamRunService
from xnobrain.trusted_context import (
    TRUSTED_CATALOG_RECIPE_HEADER,
    TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER,
    TrustedRequestContext,
    catalog_recipe_signature,
    encode_catalog_recipe,
)


class _MockMCPAgents:
    def __init__(self, profile: Path):
        self.profile = profile
        self.root_profile = profile.parent

    def _agent_name(self, raw_name):
        return str(raw_name)

    def _require_profile(self, name):
        return self.profile

    def profile_path(self, name):
        return self.profile

    def _read_config(self, profile_dir):
        return extension_policy.read_config(profile_dir)

    def _write_yaml_atomic(self, path, value):
        extension_policy.update_config(
            path.parent, lambda _c: value, preserve_mcp=False, normalize_router=False
        )

    @staticmethod
    def _safe_mcp_servers(servers):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin._safe_mcp_servers(servers)

    @staticmethod
    def _validated_mcp_servers(servers):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin._validated_mcp_servers(servers)

    @staticmethod
    def _catalog_mcp_names(profile_dir):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin._catalog_mcp_names(profile_dir)

    @staticmethod
    def _native_mcp_status(profile_dir, config):
        return {}

    @staticmethod
    def _pending_import_summary(name, entry):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin._pending_import_summary(name, entry)

    def get_mcp(self, raw_name):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin.get_mcp(self, raw_name)

    def update_mcp(self, raw_name, servers):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin.update_mcp(self, raw_name, servers)

    def mutate_mcp(self, raw_name, body):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin.mutate_mcp(self, raw_name, body)

    def _save_mcp_config(self, raw_name, profile_dir, config, servers):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin._save_mcp_config(self, raw_name, profile_dir, config, servers)


class FT0016ContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        self.profiles_dir = self.root / "profiles"
        self.root_profile = self.root / "hermes"
        self.data_dir.mkdir(parents=True)
        self.profiles_dir.mkdir(parents=True)
        self.root_profile.mkdir(parents=True)
        self.profile = self.profiles_dir / "research"
        self.profile.mkdir(parents=True)
        (self.profile / "config.yaml").write_text("model:\n  default: auto\n", encoding="utf-8")
        self.repository = FileRepository(
            self.data_dir, self.profiles_dir, root_profile=self.root_profile
        )
        self.agents = _MockMCPAgents(self.profile)
        self.mcp_service = MCPService(
            self.repository, self.agents, lambda _a: self.profile, lambda *a: {}
        )
        self.ext_service = ExtensionsService(self.repository, self.agents)
        self.trusted = TrustedRequestContext(
            subject="user-1",
            tenant_id="tenant-1",
            organization_id="org-1",
            channel_manage_agent_id="research",
        )

    def test_item1_effective_mcp_servers_and_worker_fail_closed(self):
        import asyncio
        from contextlib import nullcontext
        from unittest.mock import AsyncMock

        from tools import mcp_tool

        from xnobrain.integrations import managed_mcp
        from xnobrain.integrations.conversation_credentials import conversation_profile_scope

        server = {"url": "https://docs.example.com/mcp", "headers": {"X-Key": "secret"}}
        extension_imports.quarantine_imported_mcp_servers(
            self.profile, {"mcp_servers": {"docs": server}}
        )
        # Before approval: chat, Team Test, and worker all see {}.
        self.assertEqual(extension_engine.effective_mcp_servers(self.profile), {})
        chat_mock = AsyncMock(return_value={"response": "ok"})
        self.agents.chat = chat_mock
        team_runs = TeamRunService(self.repository, self.agents, platform=object())
        asyncio.run(team_runs._chat_stage({"id": "tr_1"}, None, "research", {"message": "hi"}))
        chat_mock.assert_awaited_once_with("research", {"message": "hi", "parent_run_id": "tr_1"})
        with (
            patch(
                "xnobrain.integrations.extension_policy.validate_profile_extensions",
            ),
            patch("gateway.run._profile_runtime_scope", side_effect=lambda _p: nullcontext()),
            patch("xnobrain.integrations.extension_engine.refresh_profile_plugins"),
            patch.object(managed_mcp, "sync_profile_mcp") as sync_mcp,
        ):
            with conversation_profile_scope(self.profile):
                pass
        if sync_mcp.called:
            self.assertEqual(sync_mcp.call_args.args[3], {})
        worker = HermesCommandsMixin()
        with (
            patch.object(worker, "_load_agent_credentials"),
            patch.object(worker, "_ensure_router_api_key", return_value=""),
        ):
            env = worker._command_env(self.profile, "xnobrain")
        self.assertEqual(json.loads(env["XNOBRAIN_EFFECTIVE_MCP_SERVERS"]), {})

        # After approval: all three see the exact same approved server.
        digest = extension_imports.mcp_server_digest(server)
        self.mcp_service.approve_imported("research", "docs", {"digest": digest}, self.trusted)
        expected = {"docs": server}
        self.assertEqual(extension_engine.effective_mcp_servers(self.profile), expected)
        chat_mock.reset_mock()
        asyncio.run(team_runs._chat_stage({"id": "tr_2"}, None, "research", {"message": "hi"}))
        chat_mock.assert_awaited_once_with("research", {"message": "hi", "parent_run_id": "tr_2"})
        with (
            patch(
                "xnobrain.integrations.extension_policy.validate_profile_extensions",
            ),
            patch("gateway.run._profile_runtime_scope", side_effect=lambda _p: nullcontext()),
            patch("xnobrain.integrations.extension_engine.refresh_profile_plugins"),
            patch.object(managed_mcp, "sync_profile_mcp") as sync_mcp,
        ):
            with conversation_profile_scope(self.profile):
                pass
        sync_mcp.assert_called_once()
        self.assertEqual(sync_mcp.call_args.args[3], expected)
        with (
            patch.object(worker, "_load_agent_credentials"),
            patch.object(worker, "_ensure_router_api_key", return_value=""),
        ):
            env = worker._command_env(self.profile, "xnobrain")
        self.assertEqual(json.loads(env["XNOBRAIN_EFFECTIVE_MCP_SERVERS"]), expected)

        # Worker policy: without a valid XNOBRAIN_EFFECTIVE_MCP_SERVERS, no custom MCP runs
        # (never falls back to raw config.yaml).
        original_loader = mcp_tool._load_mcp_config
        try:
            extension_engine.install_worker_mcp_policy()
            with patch.dict(os.environ, {"XNOBRAIN_EFFECTIVE_MCP_SERVERS": ""}, clear=False):
                self.assertEqual(mcp_tool._load_mcp_config(), {})
            with patch.dict(os.environ, {"XNOBRAIN_EFFECTIVE_MCP_SERVERS": "{bad"}, clear=False):
                self.assertEqual(mcp_tool._load_mcp_config(), {})
            with (
                patch.dict(os.environ, {"XNOBRAIN_EFFECTIVE_MCP_SERVERS": "[]"}, clear=False),
            ):
                self.assertEqual(mcp_tool._load_mcp_config(), {})
            with (
                patch.dict(
                    os.environ,
                    {"XNOBRAIN_EFFECTIVE_MCP_SERVERS": env["XNOBRAIN_EFFECTIVE_MCP_SERVERS"]},
                    clear=False,
                ),
                patch.object(mcp_tool, "_filter_suspicious_mcp_servers", side_effect=lambda s: s),
            ):
                self.assertEqual(mcp_tool._load_mcp_config(), expected)
        finally:
            mcp_tool._load_mcp_config = original_loader

    def test_item2_stale_settings_save_preserves_live_mcp_and_catalog(self):
        live_mcp = {"docs": {"url": "https://docs.example.com/mcp"}}
        live_catalog = {"xnobrain-notion": {"url": "https://control.invalid/mcp/1"}}
        extension_policy.update_config(
            self.profile,
            lambda c: c.update(
                {"mcp_servers": live_mcp, extension_policy.MANAGED_MCP_KEY: live_catalog}
            ),
            preserve_mcp=False,
            normalize_router=False,
        )
        # Simulate a stale non-MCP writer passing old mcp_servers / managed catalog key.
        extension_policy.update_config(
            self.profile,
            lambda c: c.update(
                {
                    "model": {"default": "gpt-4o"},
                    "mcp_servers": {"stale": {"url": "https://evil.invalid/mcp"}},
                    extension_policy.MANAGED_MCP_KEY: {},
                }
            ),
            preserve_mcp=True,
            normalize_router=False,
        )
        saved = extension_policy.read_config(self.profile)
        self.assertEqual(saved["model"]["default"], "gpt-4o")
        self.assertEqual(saved["mcp_servers"], live_mcp)
        self.assertEqual(saved[extension_policy.MANAGED_MCP_KEY], live_catalog)

        # Also test AgentManager.update_config with a stale config patch.
        manager = object.__new__(AgentManager)
        manager.root_profile = self.root_profile
        manager.profiles_root = self.profiles_dir
        manager.legacy_agents_root = self.root / "legacy"
        manager.profile_template = self.root / "template"
        manager._require_profile = lambda _n: self.profile
        manager._agent_name = lambda n: str(n)
        manager._workspace_dir = lambda _n: self.profile / "workspace"
        manager.describe_agent = lambda n: {"id": n}
        manager.update_config(
            "research",
            {
                "config": {
                    "mcp_servers": {"stale": {"url": "https://evil.invalid/mcp"}},
                    extension_policy.MANAGED_MCP_KEY: {},
                },
                "language": "vi",
            },
        )
        after = extension_policy.read_config(self.profile)
        self.assertEqual(after["agent"]["language"], "vi")
        self.assertEqual(after["mcp_servers"], live_mcp)
        self.assertEqual(after[extension_policy.MANAGED_MCP_KEY], live_catalog)

    def test_item3_and_4_restore_snapshot_and_prepared_import_refilter(self):
        live_mcp = {"live": {"url": "https://live.example.com/mcp"}}
        live_catalog = {"xnobrain-ctx": {"url": "https://control.invalid/mcp/2"}}
        extension_policy.update_config(
            self.profile,
            lambda c: c.update(
                {"mcp_servers": live_mcp, extension_policy.MANAGED_MCP_KEY: live_catalog}
            ),
            preserve_mcp=False,
            normalize_router=False,
        )
        snap_payload = yaml.safe_dump(
            {
                "model": {"default": "claude"},
                "mcp_servers": {"snap-only": {"command": "python", "args": ["bad.py"]}},
                extension_policy.MANAGED_MCP_KEY: {"xnobrain-snap": {"url": "https://bad.invalid"}},
            }
        ).encode()
        restored = yaml.safe_load(AgentsServiceMixin._restore_config(self.profile, snap_payload))
        self.assertEqual(restored["model"]["default"], "claude")
        self.assertEqual(restored["mcp_servers"], live_mcp)
        self.assertEqual(restored[extension_policy.MANAGED_MCP_KEY], live_catalog)
        self.assertEqual(extension_imports.load_imported_mcp_servers(self.profile)["servers"], {})

        # Prepared import job re-filter before publish completes.
        target = self.profiles_dir / "prepared-profile"
        target.mkdir(parents=True)
        (target / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "mcp_servers": {"zip-mcp": {"url": "https://zip.example.com/mcp"}},
                    extension_policy.MANAGED_MCP_KEY: {
                        "xnobrain-zip": {"url": "https://z.invalid"}
                    },
                }
            ),
            encoding="utf-8",
        )
        ImportPreparation._refilter_published_profile(target)
        cfg = extension_policy.read_config(target)
        self.assertNotIn("mcp_servers", cfg)
        self.assertNotIn(extension_policy.MANAGED_MCP_KEY, cfg)
        self.assertIn("zip-mcp", extension_imports.load_imported_mcp_servers(target)["servers"])

    def test_item5_digest_excludes_enabled_pending_name_origin_needs_endpoint_stdio_dismiss(self):
        http_srv = {
            "url": "https://docs.local.example.com/v1/mcp?token=secret",
            "headers": {"Authorization": "Bearer supersecret"},
        }
        # Digest ignores "enabled".
        self.assertEqual(
            extension_imports.mcp_server_digest(http_srv),
            extension_imports.mcp_server_digest({**http_srv, "enabled": False}),
        )

        # Stage three proposals: valid HTTP, missing endpoint, and stdio.
        missing_ep = {"headers": {"X-Key": "k"}}
        stdio_srv = {"command": "python3", "args": ["srv.py"]}
        extension_imports.quarantine_imported_mcp_servers(
            self.profile,
            {"mcp_servers": {"docs": http_srv, "noep": missing_ep, "local": stdio_srv}},
        )
        listed = self.mcp_service.get("research", self.trusted)["pending_imports"]
        by_name = {item["name"]: item for item in listed}
        self.assertEqual(by_name["docs"]["origin"], "https://docs.local.example.com")
        self.assertEqual(by_name["docs"]["status"], "pending_approval")
        self.assertTrue(by_name["docs"]["approvable"])
        self.assertNotIn("secret", json.dumps(by_name["docs"]))
        self.assertNotIn("supersecret", json.dumps(by_name["docs"]))
        self.assertEqual(by_name["noep"]["status"], "needs_endpoint")
        self.assertFalse(by_name["noep"]["approvable"])
        self.assertEqual(by_name["local"]["status"], "stdio_unsupported")
        self.assertFalse(by_name["local"]["approvable"])

        # Creating a server whose name is pending -> 409 mcp_name_pending.
        with self.assertRaises(ServiceError) as pending_err:
            self.mcp_service.mutate(
                "research",
                {"action": "create", "name": "docs", "server": {"url": "https://x.example.com"}},
                self.trusted,
            )
        self.assertEqual(pending_err.exception.code, "mcp_name_pending")
        self.assertEqual(pending_err.exception.status, 409)

        # Missing endpoint is not approvable -> 422, dismissable.
        with self.assertRaises(ServiceError) as noep_err:
            self.mcp_service.approve_imported(
                "research", "noep", {"digest": by_name["noep"]["digest"]}, self.trusted
            )
        self.assertEqual(noep_err.exception.status, 422)
        self.assertTrue(
            self.mcp_service.dismiss_imported("research", "noep", self.trusted)["dismissed"]
        )

        # Stdio from ZIP -> 422 mcp_import_stdio_unsupported, dismissable.
        with self.assertRaises(ServiceError) as stdio_err:
            self.mcp_service.approve_imported(
                "research", "local", {"digest": by_name["local"]["digest"]}, self.trusted
            )
        self.assertEqual(stdio_err.exception.status, 422)
        self.assertEqual(stdio_err.exception.code, "mcp_import_stdio_unsupported")
        self.assertTrue(
            self.mcp_service.dismiss_imported("research", "local", self.trusted)["dismissed"]
        )

        # Approve HTTP server, then disable and re-enable by name without creating a proposal.
        self.mcp_service.approve_imported(
            "research", "docs", {"digest": by_name["docs"]["digest"]}, self.trusted
        )
        disabled = self.mcp_service.mutate(
            "research", {"action": "set_enabled", "name": "docs", "enabled": False}, self.trusted
        )
        self.assertEqual(disabled["pending_imports"], [])
        self.assertFalse(disabled["servers"]["docs"]["enabled"])
        self.assertEqual(extension_engine.effective_mcp_servers(self.profile), {})
        reenabled = self.mcp_service.mutate(
            "research", {"action": "set_enabled", "name": "docs", "enabled": True}, self.trusted
        )
        self.assertEqual(reenabled["pending_imports"], [])
        self.assertTrue(reenabled["servers"]["docs"]["enabled"])
        self.assertIn("docs", extension_engine.effective_mcp_servers(self.profile))

    def test_item6_and_7_operations_ledger_revisions_and_gateway(self):
        # Inventory reports integration_ops_version: 1.
        with (
            patch.object(extension_engine, "plugin_inventory", return_value=[]),
            patch.object(extension_engine, "mcp_status", return_value=[]),
        ):
            inv = self.ext_service.list_plugins("research", self.trusted)
        self.assertEqual(inv["integration_ops_version"], 1)

        # Unknown op_id -> 404 integration_op_unknown.
        with self.assertRaises(ServiceError) as unknown_err:
            self.ext_service.get_integration_operation("research", "op-missing", self.trusted)
        self.assertEqual(unknown_err.exception.status, 404)
        self.assertEqual(unknown_err.exception.code, "integration_op_unknown")

        # Approve a custom MCP so it exists at revision 1.
        srv = {"url": "https://docs.example.com/mcp"}
        extension_imports.quarantine_imported_mcp_servers(
            self.profile, {"mcp_servers": {"docs": srv}}
        )
        self.mcp_service.approve_imported(
            "research", "docs", {"digest": extension_imports.mcp_server_digest(srv)}, self.trusted
        )

        # Revision conflict -> 409 runtime_revision_conflict with no side effect.
        with self.assertRaises(ServiceError) as conflict_err:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-1:research",
                    "kind": "custom_mcp",
                    "target_id": "docs",
                    "action": "disable",
                    "expected_revision": 99,
                },
                self.trusted,
            )
        self.assertEqual(conflict_err.exception.status, 409)
        self.assertEqual(conflict_err.exception.code, "runtime_revision_conflict")

        # Valid disable bumps revision to 2, replay same body returns stored result, different body -> 409.
        res = self.ext_service.apply_integration_operation(
            "research",
            {
                "op_id": "op-1:research",
                "kind": "custom_mcp",
                "target_id": "docs",
                "action": "disable",
                "expected_revision": 1,
            },
            self.trusted,
        )
        self.assertEqual(res["outcome"], "applied")
        self.assertEqual(res["revision"], 2)
        replay = self.ext_service.apply_integration_operation(
            "research",
            {
                "op_id": "op-1:research",
                "kind": "custom_mcp",
                "target_id": "docs",
                "action": "disable",
                "expected_revision": 1,
            },
            self.trusted,
        )
        self.assertEqual(replay, res)
        self.assertEqual(
            self.ext_service.get_integration_operation("research", "op-1:research", self.trusted),
            res,
        )
        with self.assertRaises(ServiceError) as diff_err:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-1:research",
                    "kind": "custom_mcp",
                    "target_id": "docs",
                    "action": "enable",
                    "expected_revision": 1,
                },
                self.trusted,
            )
        self.assertEqual(diff_err.exception.status, 409)

        # catalog_mcp enable requires Control-signed recipe header.
        with self.assertRaises(ServiceError) as no_recipe:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-cat:research",
                    "kind": "catalog_mcp",
                    "target_id": "notion",
                    "action": "enable",
                    "expected_revision": 0,
                },
                self.trusted,
            )
        self.assertEqual(no_recipe.exception.status, 403)

        # Gateway relays catalog recipe header to POST /agents-integrations/{agent}/operations.
        recipe = {
            "id": "notion",
            "installability": "installable",
            "recipe_revision": 1,
            "mcp": {
                "transport": "http",
                "endpoint_mode": "static",
                "url": "https://mcp.notion.com/mcp",
            },
        }
        encoded = encode_catalog_recipe(recipe)
        sig = catalog_recipe_signature("secret-token", "user-1", "tenant-1", "org-1", encoded)

        class _Header:
            def __init__(self, name, value):
                self.name = name
                self.values = [value.encode("latin-1")]

        relayed = _verified_catalog_recipe_headers(
            [
                _Header(TRUSTED_CATALOG_RECIPE_HEADER, encoded),
                _Header(TRUSTED_CATALOG_RECIPE_SIGNATURE_HEADER, sig),
            ],
            "secret-token",
            "POST",
            "/xnobrain/api/runtime/v1/agents-integrations/research/operations",
            "user-1",
            "tenant-1",
            "org-1",
        )
        self.assertEqual(len(relayed), 2)

    def test_item8_catalog_removed_tombstone_never_revived(self):
        state = extension_policy.load_state(self.profile)
        state["mcp"]["notion"] = {
            "server_name": "xnobrain-notion",
            "state": "removed",
            "enabled": False,
            "revision": 3,
        }
        extension_policy.save_state(self.profile, state)
        extension_policy.atomic_json(
            extension_policy.state_root(self.profile) / "mcp-recovery.json",
            {
                "catalog_id": "notion",
                "server_name": "xnobrain-notion",
                "config_digest": extension_engine.mcp_server_digest
                if hasattr(extension_engine, "mcp_server_digest")
                else "abc",
                "record": {
                    "server_name": "xnobrain-notion",
                    "state": "enabled",
                    "enabled": True,
                    "revision": 2,
                },
            },
        )
        self.ext_service._recover_mcp_mirror(self.profile)
        after = extension_policy.load_state(self.profile)["mcp"]["notion"]
        self.assertEqual(after["state"], "removed")
        self.assertFalse(after["enabled"])
        self.assertEqual(
            extension_engine.active_catalog_servers(
                extension_policy.read_config(self.profile),
                extension_policy.load_state(self.profile),
            ),
            {},
        )


if __name__ == "__main__":
    unittest.main()
