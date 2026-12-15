"""Focused tests for FT0016 integration mutation contract (Section 2: Runtime)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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

    def mutate_mcp(self, raw_name, body, **kwargs):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin.mutate_mcp(self, raw_name, body, **kwargs)

    def _save_mcp_config(self, raw_name, profile_dir, config, servers, **kwargs):
        from xnobrain.integrations.mcp import MCPIntegrationMixin

        return MCPIntegrationMixin._save_mcp_config(
            self, raw_name, profile_dir, config, servers, **kwargs
        )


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
        # Inventory reports integration_ops_version: 3.
        with (
            patch.object(extension_engine, "plugin_inventory", return_value=[]),
            patch.object(extension_engine, "mcp_status", return_value=[]),
        ):
            inv = self.ext_service.list_plugins("research", self.trusted)
        self.assertEqual(inv["integration_ops_version"], 3)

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

    def test_custom_mcp_create_replay_conflict_invalid_and_route_404_code(self):
        import asyncio
        import hashlib
        import hmac
        from types import SimpleNamespace

        import httpx
        from fastapi import FastAPI

        from xnobrain.handlers import APIHandlers
        from xnobrain.handlers.extension_validation import install_extension_validation_handler
        from xnobrain.handlers.operations.extensions import operations as extension_operations
        from xnobrain.routes import setup_routes
        from xnobrain.trusted_context import (
            CHANNEL_MANAGE_AGENT_HEADER,
            CHANNEL_MANAGE_SIGNATURE_HEADER,
            TRUSTED_ORGANIZATION_HEADER,
            TRUSTED_SIGNATURE_HEADER,
            TRUSTED_SUBJECT_HEADER,
            TRUSTED_TENANT_HEADER,
            principal_signature,
        )

        conn_id = "11111111-2222-3333-4444-555555555555"
        payload = {
            "op_id": "op-create-1:research",
            "kind": "custom_mcp",
            "target_id": "my-custom",
            "action": "create",
            "expected_revision": 0,
            "server": {
                "url": "https://custom.example.com/mcp",
                "xnobrain_connection_id": conn_id,
            },
        }
        res = self.ext_service.apply_integration_operation("research", payload, self.trusted)
        self.assertEqual(res["outcome"], "applied")
        self.assertEqual(res["revision"], 1)

        cfg = extension_policy.read_config(self.profile)
        self.assertEqual(list((cfg.get("mcp_servers") or {}).keys()), ["my-custom"])
        self.assertEqual(cfg["mcp_servers"]["my-custom"]["xnobrain_connection_id"], conn_id)
        ledger = self.ext_service._load_integration_ops(self.profile)
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["state"], "done")

        # Same op_id retried -> stored result, still one entry.
        replay = self.ext_service.apply_integration_operation("research", payload, self.trusted)
        self.assertEqual(replay, res)
        self.assertEqual(len(self.ext_service._load_integration_ops(self.profile)), 1)
        self.assertEqual(
            list((extension_policy.read_config(self.profile).get("mcp_servers") or {}).keys()),
            ["my-custom"],
        )

        # Different op_id same name -> 409 runtime_revision_conflict.
        with self.assertRaises(ServiceError) as dup_err:
            self.ext_service.apply_integration_operation(
                "research",
                {**payload, "op_id": "op-create-2:research"},
                self.trusted,
            )
        self.assertEqual(dup_err.exception.status, 409)
        self.assertEqual(dup_err.exception.code, "runtime_revision_conflict")

        # Invalid URL -> 4xx with a code.
        with self.assertRaises(ServiceError) as url_err:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-create-bad-url:research",
                    "kind": "custom_mcp",
                    "target_id": "bad-url",
                    "action": "create",
                    "expected_revision": 0,
                    "server": {"url": "http://insecure.example.com/mcp"},
                },
                self.trusted,
            )
        self.assertGreaterEqual(url_err.exception.status, 400)
        self.assertLess(url_err.exception.status, 500)
        self.assertTrue(bool(url_err.exception.code))

        # Route test: business 404 body contains "code", and invalid create body returns 422 code.
        class _Handlers(APIHandlers):
            def _operation(self, name, request, body):
                return extension_operations(self, request, body)[name]

        token = "ft0016-route-token"
        app = FastAPI()
        install_extension_validation_handler(app)
        with patch.dict(
            os.environ,
            {
                "RUNTIME_INTERNAL_SERVICE_TOKEN": token,
                "FT_ENABLE_AGENT_EXTENSIONS": "true",
            },
            clear=False,
        ):
            setup_routes(app, _Handlers(SimpleNamespace(extensions=self.ext_service)))
            sig = principal_signature(token, "user-1", "tenant-1", "org-1")
            op_path = "/xnobrain/api/runtime/v1/agents-integrations/research/operations"
            material = "\n".join(
                (
                    "organization-channel-management-v1",
                    "POST",
                    op_path,
                    "user-1",
                    "tenant-1",
                    "org-1",
                    "research",
                )
            )
            manage_sig = hmac.new(token.encode(), material.encode(), hashlib.sha256).hexdigest()
            headers = {
                TRUSTED_SUBJECT_HEADER: "user-1",
                TRUSTED_TENANT_HEADER: "tenant-1",
                TRUSTED_ORGANIZATION_HEADER: "org-1",
                TRUSTED_SIGNATURE_HEADER: sig,
                CHANNEL_MANAGE_AGENT_HEADER: "research",
                CHANNEL_MANAGE_SIGNATURE_HEADER: manage_sig,
            }

            async def _run():
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    r404 = await client.post(
                        "/xnobrain/api/runtime/v1/agents-integrations/research/operations",
                        headers=headers,
                        json={
                            "op_id": "op-missing-srv:research",
                            "kind": "custom_mcp",
                            "target_id": "does-not-exist",
                            "action": "enable",
                            "expected_revision": 0,
                        },
                    )
                    r422 = await client.post(
                        "/xnobrain/api/runtime/v1/agents-integrations/research/operations",
                        headers=headers,
                        json={
                            "op_id": "op-bad-create:research",
                            "kind": "plugin",
                            "target_id": "some-plugin",
                            "action": "create",
                            "expected_revision": 0,
                            "server": {"url": "https://example.com/mcp"},
                        },
                    )
                    return r404, r422

            r404, r422 = asyncio.run(_run())
        self.assertEqual(r404.status_code, 404)
        self.assertEqual(r404.json()["error"]["code"], "mcp_server_not_found")
        self.assertEqual(r422.status_code, 422)
        self.assertEqual(r422.json()["error"]["code"], "invalid_integration_operation")

    def test_legacy_custom_mcp_revision_baseline_and_first_disable(self):
        extension_policy.update_config(
            self.profile,
            lambda cfg: cfg.update(
                {"mcp_servers": {"legacy-srv": {"url": "https://legacy.example.com/mcp"}}}
            ),
            preserve_mcp=False,
            normalize_router=False,
        )
        with (
            patch.object(extension_engine, "plugin_inventory", return_value=[]),
            patch.object(extension_engine, "mcp_status", return_value=[]),
        ):
            inv = self.ext_service.list_plugins("research", self.trusted)
        self.assertEqual(inv["custom_mcp_revisions"]["legacy-srv"], 1)
        by_name = {row["name"]: row for row in inv["custom_mcp_servers"]}
        self.assertEqual(by_name["legacy-srv"]["revision"], 1)

        res = self.ext_service.apply_integration_operation(
            "research",
            {
                "op_id": "op-legacy-disable:research",
                "kind": "custom_mcp",
                "target_id": "legacy-srv",
                "action": "disable",
                "expected_revision": 1,
            },
            self.trusted,
        )
        self.assertEqual(res["outcome"], "applied")
        self.assertEqual(res["revision"], 2)

    def test_receipt_gap_final_ledger_write_failure_recovers_once(self):
        conn_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        payload = {
            "op_id": "op-gap-commit:research",
            "kind": "custom_mcp",
            "target_id": "gap-srv",
            "action": "create",
            "expected_revision": 0,
            "server": {
                "url": "https://gap.example.com/mcp",
                "xnobrain_connection_id": conn_id,
            },
        }
        orig_save = self.ext_service._save_integration_ops
        orig_update = extension_policy.update_config
        save_calls = 0
        config_writes = 0

        def counting_update(*args, **kwargs):
            nonlocal config_writes
            config_writes += 1
            return orig_update(*args, **kwargs)

        def flaky_save(profile, entries):
            nonlocal save_calls
            save_calls += 1
            if save_calls == 2:
                raise OSError("disk full on final receipt")
            return orig_save(profile, entries)

        with (
            patch.object(extension_policy, "update_config", side_effect=counting_update),
            patch.object(self.ext_service, "_save_integration_ops", side_effect=flaky_save),
        ):
            with self.assertRaises(OSError):
                self.ext_service.apply_integration_operation("research", payload, self.trusted)

        self.assertEqual(config_writes, 1)
        raw_ledger = self.ext_service._load_integration_ops(self.profile)
        self.assertEqual(len(raw_ledger), 1)
        self.assertEqual(raw_ledger[0]["state"], "applying")

        # GET resolves applying entry -> applied with revision 1 and ledger becomes done.
        got = self.ext_service.get_integration_operation(
            "research", "op-gap-commit:research", self.trusted
        )
        self.assertEqual(got["outcome"], "applied")
        self.assertEqual(got["revision"], 1)
        done_ledger = self.ext_service._load_integration_ops(self.profile)
        self.assertEqual(done_ledger[0]["state"], "done")

        # POST same op_id -> same stored result, config written only once.
        with patch.object(extension_policy, "update_config", side_effect=counting_update):
            replayed = self.ext_service.apply_integration_operation(
                "research", payload, self.trusted
            )
        self.assertEqual(replayed, got)
        self.assertEqual(config_writes, 1)

    def test_receipt_gap_effect_failure_drops_applying_and_retries(self):
        payload = {
            "op_id": "op-gap-effect:research",
            "kind": "custom_mcp",
            "target_id": "effect-srv",
            "action": "create",
            "expected_revision": 0,
            "server": {"url": "https://effect.example.com/mcp"},
        }
        with patch.object(
            self.ext_service, "_execute_integration_operation", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                self.ext_service.apply_integration_operation("research", payload, self.trusted)

        raw_ledger = self.ext_service._load_integration_ops(self.profile)
        self.assertEqual(len(raw_ledger), 1)
        self.assertEqual(raw_ledger[0]["state"], "applying")

        # GET sees effect never happened -> drops applying entry and returns 404 integration_op_unknown.
        with self.assertRaises(ServiceError) as err:
            self.ext_service.get_integration_operation(
                "research", "op-gap-effect:research", self.trusted
            )
        self.assertEqual(err.exception.status, 404)
        self.assertEqual(err.exception.code, "integration_op_unknown")
        self.assertEqual(self.ext_service._load_integration_ops(self.profile), [])

        # POST applies once.
        res = self.ext_service.apply_integration_operation("research", payload, self.trusted)
        self.assertEqual(res["outcome"], "applied")
        self.assertEqual(res["revision"], 1)

    def test_ledger_pruning_keeps_applying_and_recent_done_entries(self):
        from datetime import datetime, timedelta, timezone

        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        old_ts = (now - timedelta(days=45)).isoformat()
        recent_ts = (now - timedelta(days=5)).isoformat()

        entries = [
            {
                "op_id": "op-applying-old",
                "request_digest": "d0",
                "state": "applying",
                "kind": "custom_mcp",
                "target_id": "srv0",
                "action": "create",
                "before_revision": 0,
                "recorded_at": old_ts,
            }
        ]
        # 10 old done entries (>30 days) followed by 520 recent done entries (<30 days).
        for idx in range(10):
            entries.append(
                {
                    "op_id": f"op-old-{idx}",
                    "request_digest": f"old-{idx}",
                    "state": "done",
                    "result": {"op_id": f"op-old-{idx}", "outcome": "applied", "revision": 1},
                    "recorded_at": old_ts,
                }
            )
        for idx in range(520):
            entries.append(
                {
                    "op_id": f"op-recent-{idx}",
                    "request_digest": f"rec-{idx}",
                    "state": "done",
                    "result": {"op_id": f"op-recent-{idx}", "outcome": "applied", "revision": 1},
                    "recorded_at": recent_ts,
                }
            )

        pruned = ExtensionsService._prune_integration_ops(entries, now=now)
        kept_ids = {item["op_id"] for item in pruned}
        self.assertIn("op-applying-old", kept_ids)
        for idx in range(520):
            self.assertIn(f"op-recent-{idx}", kept_ids)
        for idx in range(10):
            self.assertNotIn(f"op-old-{idx}", kept_ids)
        self.assertEqual(len(pruned), 521)

    def test_binding_version_lock_blocks_stale_plugin_and_catalog_disconnects(self):
        # Set up an installed native plugin with provider.json at revision 1.
        plugin_dir = self.profile / "plugins" / "sepay"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "provider.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": "sepay",
                    "revision": 1,
                    "version": "1.0.0",
                    "name": {"en": "SePay"},
                    "description": {"en": "Bank webhook"},
                    "tools": [
                        {
                            "name": "list_tx",
                            "mode": "read",
                            "description": "List transactions",
                            "input_schema": {
                                "type": "object",
                                "properties": {"id": {"type": "string"}},
                            },
                        }
                    ],
                    "connection_fields": [
                        {
                            "name": "api_token",
                            "kind": "text",
                            "secret": True,
                            "required": True,
                            "max_length": 128,
                            "label": {"en": "API token"},
                        }
                    ],
                    "skill": {
                        "name": "sepay",
                        "path": "skills/sepay/SKILL.md",
                        "description": "Bank webhook",
                    },
                }
            ),
            encoding="utf-8",
        )
        digest = extension_policy.tree_digest(plugin_dir)
        state = extension_policy.load_state(self.profile)
        state["plugins"]["sepay"] = {
            "revision": 1,
            "artifact_digest": digest,
            "scan": {"status": "COMPLETED", "verdict": "clean", "artifact_digest": digest},
            "approval": {"approved": True, "artifact_digest": digest},
            "native_package": {
                "schema_version": 1,
                "definition_revision": 1,
                "package_sha256": "a" * 64,
            },
        }
        extension_policy.save_state(self.profile, state)
        extension_engine.plugin_set_enabled(self.profile, "sepay", True)

        conn_r2 = "22222222-2222-4222-8222-222222222222"
        conn_r3 = "33333333-3333-4333-8333-333333333333"
        with (
            patch.object(extension_engine, "plugin_inventory") as mock_inv,
            patch.object(extension_engine, "mcp_status", return_value=[]),
        ):
            mock_inv.return_value = [{"id": "sepay", "name": "SePay", "enabled": True}]
            bind_r2 = self.ext_service.set_provider_connection(
                "research",
                "sepay",
                {"connection_id": conn_r2, "connection_revision": 2},
                self.trusted,
            )
            self.assertEqual(bind_r2["revision"], 2)
            self.assertEqual(bind_r2["connection_revision"], 2)

            inv2 = self.ext_service.list_plugins("research", self.trusted)
            sepay_row = next(p for p in inv2["plugins"] if p["id"] == "sepay")
            self.assertEqual(sepay_row["revision"], 2)
            self.assertEqual(
                sepay_row["provider_connection"],
                {"connection_id": conn_r2, "connection_revision": 2},
            )

            for invalid, status in [
                ({"connection_id": conn_r2}, 409),
                ({"connection_id": conn_r2, "connection_revision": True}, 422),
                ({"connection_id": conn_r2, "connection_revision": 2.5}, 422),
                ({"connection_id": conn_r3, "connection_revision": 3}, 409),
            ]:
                with self.assertRaises(ServiceError) as rejected:
                    self.ext_service.set_provider_connection(
                        "research", "sepay", invalid, self.trusted
                    )
                self.assertEqual(rejected.exception.status, status)
            replay = self.ext_service.set_provider_connection(
                "research",
                "sepay",
                {"connection_id": conn_r2, "connection_revision": 2},
                self.trusted,
            )
            self.assertEqual(replay, bind_r2)
            # Replacing the ID requires an explicit resource and old binding pin.
            bind_r3 = self.ext_service.set_provider_connection(
                "research",
                "sepay",
                {
                    "connection_id": conn_r3,
                    "connection_revision": 3,
                    "expected_revision": 2,
                    "expected_connection_id": conn_r2,
                    "expected_connection_revision": 2,
                },
                self.trusted,
            )
            self.assertEqual(bind_r3["revision"], 3)

            # Stale same-connection downgrade on r3 -> r2 fails with 409 runtime_binding_conflict.
            with self.assertRaises(ServiceError) as stale_put:
                self.ext_service.set_provider_connection(
                    "research",
                    "sepay",
                    {"connection_id": conn_r3, "connection_revision": 2},
                    self.trusted,
                )
            self.assertEqual(stale_put.exception.status, 409)
            self.assertEqual(stale_put.exception.code, "runtime_binding_conflict")

        # Freezing native plugin detach with expected_revision -1 is rejected.
        with self.assertRaises(ServiceError) as neg_detach:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-native-neg:research",
                    "kind": "plugin",
                    "target_id": "sepay",
                    "action": "detach",
                    "expected_revision": -1,
                },
                self.trusted,
            )
        self.assertEqual(neg_detach.exception.status, 409)
        self.assertEqual(neg_detach.exception.code, "runtime_revision_conflict")

        # Stale disconnect for r2 with expected plugin revision 2 (while active is 3) fails with 409.
        with self.assertRaises(ServiceError) as stale_rev_rm:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-native-r2-rev:research",
                    "kind": "plugin",
                    "target_id": "sepay",
                    "action": "remove",
                    "expected_revision": 2,
                    "expected_connection_id": conn_r2,
                    "expected_connection_revision": 2,
                },
                self.trusted,
            )
        self.assertEqual(stale_rev_rm.exception.status, 409)
        self.assertEqual(stale_rev_rm.exception.code, "runtime_revision_conflict")

        # Even if caller saw plugin revision 3, mismatched expected_connection_id/revision for r2 fails 409.
        with self.assertRaises(ServiceError) as stale_bind_rm:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-native-r2-bind:research",
                    "kind": "plugin",
                    "target_id": "sepay",
                    "action": "remove",
                    "expected_revision": 3,
                    "expected_connection_id": conn_r2,
                    "expected_connection_revision": 2,
                },
                self.trusted,
            )
        self.assertEqual(stale_bind_rm.exception.status, 409)
        self.assertEqual(stale_bind_rm.exception.code, "runtime_binding_conflict")

        # Verify r3 stays bound and enabled on Runtime.
        current_state = extension_policy.load_state(self.profile)
        self.assertEqual(
            current_state["provider_connections"]["sepay"],
            {"connection_id": conn_r3, "connection_revision": 3},
        )
        self.assertTrue(self.ext_service._plugin_enabled(self.profile, "sepay"))

        # Catalog MCP: enable r2 -> enable/reconnect r3 -> stale remove for r2 fails 409 and keeps r3.
        notion_recipe = {
            "id": "notion",
            "installability": "installable",
            "recipe_revision": 1,
            "mcp": {
                "transport": "http",
                "endpoint_mode": "static",
                "auth": {"kind": "oauth"},
            },
        }
        cat_trusted = SimpleNamespace(
            subject="user-1",
            tenant_id="tenant-1",
            organization_id="org-1",
            channel_manage_agent_id="research",
            ownership_context={"owner_kind": "organization", "owner_id": "org-1"},
            catalog_recipe=notion_recipe,
        )
        with patch.dict("os.environ", {"RUNTIME_CONTROL_URL": "https://control.example.com"}):
            en_r2 = self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-cat-r2:research",
                    "kind": "catalog_mcp",
                    "target_id": "notion",
                    "action": "enable",
                    "expected_revision": 0,
                    "connection_id": conn_r2,
                    "connection_revision": 2,
                },
                cat_trusted,
            )
            self.assertEqual(en_r2["revision"], 1)
            with (
                patch(
                    "xnobrain.integrations.managed_mcp.reconnect_profile_mcp",
                    return_value="reconnected",
                ),
                patch.object(extension_engine, "mcp_status", return_value=[]),
            ):
                with self.assertRaises(ServiceError) as changed:
                    self.ext_service.reconnect_plugin_mcp(
                        "research",
                        cat_trusted,
                        {
                            "catalog_id": "notion",
                            "connection_id": conn_r3,
                            "connection_revision": 3,
                        },
                    )
                self.assertEqual(changed.exception.code, "runtime_binding_conflict")
                self.ext_service.apply_integration_operation(
                    "research",
                    {
                        "op_id": "op-cat-r3:research",
                        "kind": "catalog_mcp",
                        "target_id": "notion",
                        "action": "enable",
                        "expected_revision": 1,
                        "connection_id": conn_r3,
                        "connection_revision": 3,
                        "expected_connection_id": conn_r2,
                        "expected_connection_revision": 2,
                    },
                    cat_trusted,
                )
                config = extension_policy.read_config(self.profile)
                applied = config[extension_policy.MANAGED_MCP_KEY]["xnobrain-notion"]
                self.assertEqual(applied["xnobrain_connection_id"], conn_r3)
                self.assertTrue(applied["url"].endswith("/" + conn_r3))
        after_reconnect = extension_policy.load_state(self.profile)["mcp"]["notion"]
        self.assertEqual(after_reconnect["revision"], 2)
        self.assertEqual(after_reconnect["connection_id"], conn_r3)
        self.assertEqual(after_reconnect["connection_revision"], 3)

        # Offline-style stale remove (expected_revision -1 or stale revision 2 with r2 binding) fails 409!
        with self.assertRaises(ServiceError) as cat_stale_bind:
            self.ext_service.apply_integration_operation(
                "research",
                {
                    "op_id": "op-cat-rm-r2:research",
                    "kind": "catalog_mcp",
                    "target_id": "notion",
                    "action": "remove",
                    "expected_revision": 2,
                    "expected_connection_id": conn_r2,
                    "expected_connection_revision": 2,
                },
                cat_trusted,
            )
        self.assertEqual(cat_stale_bind.exception.status, 409)
        self.assertEqual(cat_stale_bind.exception.code, "runtime_binding_conflict")
        self.assertEqual(
            extension_policy.load_state(self.profile)["mcp"]["notion"]["connection_id"],
            conn_r3,
        )

    def test_explicit_disable_fences_a_delayed_enable_even_if_already_off(self):
        state = extension_policy.load_state(self.profile)
        state["plugins"]["reports"] = {"revision": 7}
        state["mcp"]["reports-mcp"] = {
            "revision": 7,
            "server_name": "xnobrain-reports-mcp",
            "state": "disabled",
            "enabled": False,
        }
        extension_policy.save_state(self.profile, state)
        for kind, target in (("plugin", "reports"), ("catalog_mcp", "reports-mcp")):
            request = {
                "kind": kind,
                "target_id": target,
                "action": "disable",
                "op_id": "disable-" + target,
                "expected_revision": 7,
            }
            self.assertEqual(self._apply(request)["revision"], 8)
            self.assertEqual(self._apply(request)["revision"], 8)
            with self.assertRaises(ServiceError) as stale:
                self._apply({**request, "op_id": "delayed-" + target, "action": "enable"})
            self.assertEqual(stale.exception.code, "runtime_revision_conflict")

    def _custom_request(self, action="create", revision=0, **kwargs):
        request = {
            "op_id": f"binding-{action}-{revision}",
            "kind": "custom_mcp",
            "target_id": "reports",
            "action": action,
            "expected_revision": revision,
            "custom_mcp_binding_version": 1,
        }
        if action == "create":
            request["server"] = {
                "url": "https://reports.example.com/mcp",
                "xnobrain_connection_id": "11111111-2222-3333-4444-555555555555",
                "xnobrain_connection_revision": 4,
            }
        return {**request, **kwargs}

    def _apply(self, request):
        return self.ext_service.apply_integration_operation("research", request, self.trusted)

    def test_custom_pins_validate_before_mutation_and_disable_is_always_available(self):
        create = self._custom_request()
        server = create["server"]
        cid = server["xnobrain_connection_id"]
        for invalid in (
            {**server, "xnobrain_connection_revision": None},
            {**server, "xnobrain_connection_revision": True},
            {**server, "xnobrain_connection_id": None},
        ):
            with self.assertRaises(ServiceError) as rejected:
                self._apply(self._custom_request(server=invalid))
            self.assertEqual(rejected.exception.status, 422)
        self.assertEqual(self.ext_service._load_integration_ops(self.profile), [])
        self.assertEqual(self._apply(create)["revision"], 1)
        with (
            patch.object(extension_engine, "plugin_inventory", return_value=[]),
            patch.object(extension_engine, "mcp_status", return_value=[]),
        ):
            inventory = self.ext_service.list_plugins("research", self.trusted)
        self.assertEqual(inventory["custom_mcp_binding_version"], 1)
        self.assertEqual(inventory["binding_cas_version"], 1)
        row = inventory["custom_mcp_servers"][0]
        self.assertEqual((row["connection_id"], row["connection_revision"]), (cid, 4))
        stale = {"expected_connection_id": cid, "expected_connection_revision": 3}
        self.assertEqual(self._apply(self._custom_request("disable", 1, **stale))["revision"], 2)
        before = extension_policy.load_state(self.profile)
        for action in ("enable", "detach", "remove"):
            for pins in (
                stale,
                {},
                {"expected_connection_id": ""},
                {"expected_connection_id": cid},
            ):
                with self.assertRaises(ServiceError) as rejected:
                    self._apply(self._custom_request(action, 2, **pins))
                self.assertEqual(rejected.exception.code, "runtime_binding_conflict")
        self.assertEqual(extension_policy.load_state(self.profile), before)
        self.assertEqual(len(self.ext_service._load_integration_ops(self.profile)), 2)
        pins = {"expected_connection_id": cid, "expected_connection_revision": 4}
        for index, action in enumerate(("enable", "detach", "remove"), start=2):
            request = self._custom_request(action, index, **pins)
            result = self._apply(request)
            self.assertEqual(result["revision"], index + 1)
            self.assertEqual(self._apply(request), result)
            state = extension_policy.load_state(self.profile)
            self.assertEqual(
                state["custom_mcp_connection_revisions"].get("reports"),
                None if action == "remove" else 4,
            )
        self.assertNotIn(
            "reports", extension_policy.read_config(self.profile).get("mcp_servers", {})
        )

    def test_custom_legacy_unversioned_does_not_match_positive_pin(self):
        create = self._custom_request()
        del create["custom_mcp_binding_version"]
        del create["server"]["xnobrain_connection_revision"]
        self._apply(create)
        cid = create["server"]["xnobrain_connection_id"]
        with self.assertRaises(ServiceError) as mismatch:
            self._apply(
                self._custom_request(
                    "remove", 1, expected_connection_id=cid, expected_connection_revision=1
                )
            )
        self.assertEqual(mismatch.exception.code, "runtime_binding_conflict")
        self.assertEqual(self._apply(self._custom_request("disable", 1))["revision"], 2)

    def test_custom_explicit_empty_requires_proven_unbound_server(self):
        self._apply(self._custom_request(server={"url": "https://reports.example.com/mcp"}))
        self._apply(self._custom_request("disable", 1))
        self._apply(self._custom_request("enable", 2, expected_connection_id=""))
        self._apply(self._custom_request("remove", 3, expected_connection_id=""))
        with self.assertRaises(ServiceError) as absent:
            self._apply(self._custom_request("detach", -1, expected_connection_id=""))
        self.assertEqual(absent.exception.code, "runtime_binding_conflict")

    def test_custom_crash_after_config_without_pin_retains_pending_on_restart(self):
        create = self._custom_request()
        with patch.object(extension_policy, "save_state", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self._apply(create)
        self.assertIn("reports", extension_policy.read_config(self.profile)["mcp_servers"])
        self.ext_service = ExtensionsService(self.repository, self.agents)
        with patch.object(self.agents, "mutate_mcp") as mutate:
            for attempt in (
                lambda: self.ext_service.get_integration_operation(
                    "research", create["op_id"], self.trusted
                ),
                lambda: self._apply(create),
            ):
                with self.assertRaises(ServiceError) as pending:
                    attempt()
                self.assertEqual(pending.exception.code, "integration_operation_pending")
            mutate.assert_not_called()
        self.assertEqual(
            self.ext_service._load_integration_ops(self.profile)[0]["state"], "applying"
        )

    def test_custom_receipt_recovery_requires_exact_pin_and_config(self):
        create = self._custom_request()
        original = self.ext_service._save_integration_ops

        def fail_receipt(profile, entries):
            if entries[-1]["state"] == "done":
                raise OSError("interrupted")
            original(profile, entries)

        with patch.object(self.ext_service, "_save_integration_ops", side_effect=fail_receipt):
            with self.assertRaises(OSError):
                self._apply(create)
        state = extension_policy.load_state(self.profile)
        state["custom_mcp_connection_revisions"]["reports"] = 5
        extension_policy.save_state(self.profile, state)
        self.ext_service = ExtensionsService(self.repository, self.agents)
        with self.assertRaises(ServiceError) as pending:
            self._apply(create)
        self.assertEqual(pending.exception.code, "integration_operation_pending")
        state["custom_mcp_connection_revisions"]["reports"] = 4
        extension_policy.save_state(self.profile, state)

        def update_url(url):
            extension_policy.update_config(
                self.profile,
                lambda cfg: cfg["mcp_servers"]["reports"].update(url=url),
                preserve_mcp=False,
                normalize_router=False,
            )

        update_url("https://changed.example.com/mcp")
        with self.assertRaises(ServiceError):
            self._apply(create)
        update_url(create["server"]["url"])
        with patch.object(self.agents, "mutate_mcp") as mutate:
            self.assertEqual(self._apply(create)["revision"], 1)
            mutate.assert_not_called()
        self.assertEqual(len(self.ext_service._load_integration_ops(self.profile)), 1)

    def test_catalog_monotonic_replay_recipe_change_and_marker_recovery(self):
        recipe = {
            "id": "notion",
            "recipe_revision": 1,
            "installability": "installable",
            "mcp": {"transport": "http", "endpoint_mode": "static", "auth": {"kind": "oauth"}},
        }
        trusted = SimpleNamespace(subject="user-1", tenant_id="tenant-1", catalog_recipe=recipe)
        cid = "11111111-2222-3333-4444-555555555555"
        body = {
            "catalog_id": "notion",
            "recipe_revision": 1,
            "connection_id": cid,
            "connection_revision": 5,
        }

        def install(**kwargs):
            return self.ext_service.install_catalog("research", {**body, **kwargs}, trusted)

        with patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "https://control.example.com"}):
            original = install()
            state = extension_policy.load_state(self.profile)
            config = (self.profile / "config.yaml").read_bytes()
            self.assertEqual(install(), original)
            for revision, status in [
                (None, 409),
                (4, 409),
                (0, 422),
                (True, 422),
                (1.2, 422),
                ("5", 422),
            ]:
                with self.assertRaises(ServiceError) as rejected:
                    install(connection_revision=revision)
                self.assertEqual(rejected.exception.status, status)
            for revision in (None, 4):
                with self.assertRaises(ServiceError) as rejected:
                    self.ext_service.apply_integration_operation(
                        "research",
                        {
                            "kind": "catalog_mcp",
                            "action": "enable",
                            "target_id": "notion",
                            "expected_revision": 1,
                            "op_id": "stale",
                            "connection_id": cid,
                            "connection_revision": revision,
                        },
                        trusted,
                    )
                self.assertEqual(rejected.exception.code, "runtime_binding_conflict")
            self.assertEqual(self.ext_service._load_integration_ops(self.profile), [])
            self.assertEqual(extension_policy.load_state(self.profile), state)
            self.assertEqual((self.profile / "config.yaml").read_bytes(), config)
            recipe["recipe_revision"] = 2
            self.assertEqual(install(recipe_revision=2)["revision"], 2)
            with patch.object(self.ext_service, "_save", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    install(recipe_revision=2, connection_revision=6)
            marker = extension_policy.state_root(self.profile) / "mcp-recovery.json"
            intent = marker.read_bytes()
            self.ext_service._recover_mcp_mirror(self.profile)
            self.assertEqual(install(recipe_revision=2, connection_revision=6)["revision"], 3)
            self.assertEqual(install(recipe_revision=2, connection_revision=7)["revision"], 4)
            marker.write_bytes(intent)
            self.ext_service._recover_mcp_mirror(self.profile)
            after = extension_policy.load_state(self.profile)["mcp"]["notion"]
            self.assertEqual((after["revision"], after["connection_revision"]), (4, 7))

    def test_catalog_install_noop_tolerates_legacy_record_without_revision(self):
        recipe = {
            "id": "notion",
            "recipe_revision": 1,
            "installability": "installable",
            "mcp": {"transport": "http", "endpoint_mode": "static", "auth": {"kind": "oauth"}},
        }
        trusted = SimpleNamespace(subject="user-1", tenant_id="tenant-1", catalog_recipe=recipe)
        cid = "11111111-2222-3333-4444-555555555555"
        body = {"catalog_id": "notion", "recipe_revision": 1, "connection_id": cid}
        with patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "https://control.example.com"}):
            self.ext_service.install_catalog("research", body, trusted)
            state = extension_policy.load_state(self.profile)
            state["mcp"]["notion"].pop("revision", None)
            extension_policy.save_state(self.profile, state)
            replay = self.ext_service.install_catalog("research", body, trusted)
            self.assertEqual(replay["revision"], 1)
            self.assertTrue(replay["configured"])

    def test_custom_disable_receipt_recovery_tolerates_malformed_pin(self):
        self._apply(self._custom_request())
        state = extension_policy.load_state(self.profile)
        state["custom_mcp_connection_revisions"]["reports"] = "corrupt"
        extension_policy.save_state(self.profile, state)

        original = self.ext_service._save_integration_ops

        def fail_receipt(profile, entries):
            if entries[-1]["state"] == "done":
                raise OSError("interrupted")
            original(profile, entries)

        disable_req = self._custom_request("disable", 1)
        with patch.object(self.ext_service, "_save_integration_ops", side_effect=fail_receipt):
            with self.assertRaises(OSError):
                self._apply(disable_req)
        self.ext_service = ExtensionsService(self.repository, self.agents)
        got = self.ext_service.get_integration_operation(
            "research", disable_req["op_id"], self.trusted
        )
        self.assertEqual((got["outcome"], got["revision"]), ("applied", 2))
        self.assertEqual(self._apply(disable_req), got)

    def test_catalog_recovery_handles_legacy_record_without_revision(self):
        recipe = {
            "id": "notion",
            "recipe_revision": 1,
            "installability": "installable",
            "mcp": {"transport": "http", "endpoint_mode": "static", "auth": {"kind": "oauth"}},
        }
        trusted = SimpleNamespace(subject="user-1", tenant_id="tenant-1", catalog_recipe=recipe)
        old_cid = "11111111-2222-3333-4444-555555555555"
        new_cid = "66666666-7777-8888-9999-aaaaaaaaaaaa"
        with patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "https://control.example.com"}):
            self.ext_service.install_catalog(
                "research",
                {"catalog_id": "notion", "recipe_revision": 1, "connection_id": old_cid},
                trusted,
            )
            state = extension_policy.load_state(self.profile)
            state["mcp"]["notion"].pop("revision", None)
            extension_policy.save_state(self.profile, state)
            with patch.object(self.ext_service, "_save", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    self.ext_service.install_catalog(
                        "research",
                        {
                            "catalog_id": "notion",
                            "recipe_revision": 1,
                            "connection_id": new_cid,
                            "connection_revision": 1,
                            "expected_revision": 1,
                            "expected_connection_id": old_cid,
                        },
                        trusted,
                    )
            self.ext_service._recover_mcp_mirror(self.profile)
            recovered = extension_policy.load_state(self.profile)["mcp"]["notion"]
            self.assertEqual(
                (
                    recovered["revision"],
                    recovered["connection_id"],
                    recovered["connection_revision"],
                ),
                (2, new_cid, 1),
            )

    def test_list_plugins_degrades_corrupt_custom_binding_and_reads_legacy_catalog_id(self):
        self._apply(self._custom_request())
        state = extension_policy.load_state(self.profile)
        state["custom_mcp_connection_revisions"]["reports"] = None
        extension_policy.save_state(self.profile, state)

        recipe = {
            "id": "notion",
            "recipe_revision": 1,
            "installability": "installable",
            "mcp": {"transport": "http", "endpoint_mode": "static", "auth": {"kind": "oauth"}},
        }
        trusted = TrustedRequestContext(
            subject=self.trusted.subject,
            tenant_id=self.trusted.tenant_id,
            organization_id=self.trusted.organization_id,
            channel_manage_agent_id=self.trusted.channel_manage_agent_id,
            catalog_recipe=recipe,
        )
        legacy_cid = "11111111-2222-3333-4444-555555555555"
        with patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "https://control.example.com"}):
            self.ext_service.install_catalog(
                "research",
                {"catalog_id": "notion", "recipe_revision": 1, "connection_id": legacy_cid},
                trusted,
            )
        state = extension_policy.load_state(self.profile)
        state["mcp"]["notion"].pop("connection_id", None)
        extension_policy.save_state(self.profile, state)

        listing = self.ext_service.list_plugins("research", self.trusted)
        custom_rows = {row["name"]: row for row in listing["custom_mcp_servers"]}
        self.assertTrue(custom_rows["reports"]["binding_invalid"])
        self.assertEqual(custom_rows["reports"]["connection_id"], "")
        mcp_rows = {row["catalog_id"]: row for row in listing["mcp_servers"]}
        self.assertEqual(mcp_rows["notion"]["connection_id"], legacy_cid)
        # Disabling the corrupted custom server still works even with invalid pin.
        disabled = self._apply(self._custom_request("disable", 1))
        self.assertEqual((disabled["outcome"], disabled["revision"]), ("applied", 2))

    def test_custom_disable_fences_already_disabled_server(self):
        self._apply(self._custom_request(server={"url": "https://reports.example.com/mcp"}))
        self.assertEqual(self._apply(self._custom_request("disable", 1))["revision"], 2)
        fenced = self._apply(self._custom_request("disable", 2))
        self.assertEqual((fenced["outcome"], fenced["revision"]), ("applied", 3))
        with self.assertRaises(ServiceError) as stale:
            self._apply(self._custom_request("enable", 2, expected_connection_id=""))
        self.assertEqual(stale.exception.code, "runtime_revision_conflict")


if __name__ == "__main__":
    unittest.main()
