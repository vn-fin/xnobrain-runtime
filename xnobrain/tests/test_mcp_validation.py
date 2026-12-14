"""Strict MCP server schema regression tests."""

import tempfile
import unittest
from pathlib import Path

from xnobrain.integrations.hermes_support import AgentAPIError
from xnobrain.integrations.mcp import MCPIntegrationMixin
from xnobrain.services.base import ServiceError
from xnobrain.services.mcp import MCPService
from xnobrain.trusted_context import TrustedRequestContext


class _MCPAdapter(MCPIntegrationMixin):
    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def config(self) -> dict:
        from xnobrain.integrations import extension_policy

        return extension_policy.read_config(self.root)

    @config.setter
    def config(self, value: dict) -> None:
        from xnobrain.integrations import extension_policy

        extension_policy.update_config(
            self.root, lambda _current: value, preserve_mcp=False, normalize_router=False
        )

    def _agent_name(self, value):
        return str(value)

    def _require_profile(self, _name):
        return self.root

    def _read_config(self, profile):
        from xnobrain.integrations import extension_policy

        return extension_policy.read_config(profile)


class MCPValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.adapter = _MCPAdapter(Path(self.temp.name))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_accepts_strict_stdio_and_https_entries(self) -> None:
        result = self.adapter.update_mcp(
            "agent",
            {
                "local": {"command": "npx", "args": ["-y"], "env": {"MODE": "safe"}},
                "remote": {
                    "url": "https://example.com/mcp",
                    "headers": {"Authorization": "${MCP_TOKEN}"},
                    "tools": {"include": ["search"]},
                },
            },
        )
        self.assertEqual(set(result["servers"]), {"local", "remote"})

    def test_accepts_control_connection_entry(self) -> None:
        connection_id = "13ac11ac-a8cf-e8cc-b483-ba397507195a"
        self.adapter.update_mcp(
            "agent",
            {"remote": {"url": "https://example.com/mcp", "xnobrain_connection_id": connection_id}},
        )
        self.assertEqual(
            self.adapter.config["mcp_servers"]["remote"]["xnobrain_connection_id"], connection_id
        )

    def test_accepts_platform_entry(self) -> None:
        self.adapter.update_mcp(
            "agent",
            {
                "xno": {
                    "url": "https://example.com/mcp",
                    "xnobrain_platform_id": "xno-financial-statements",
                }
            },
        )
        self.assertEqual(
            self.adapter.config["mcp_servers"]["xno"]["xnobrain_platform_id"],
            "xno-financial-statements",
        )

    def test_rejects_invalid_transport_fields_without_persisting(self) -> None:
        invalid = (
            {"probe": {"command": 123}},
            {"probe": {"url": "not-a-url"}},
            {"probe": {"command": "run", "url": "https://example.com"}},
            {"probe": {"command": "run", "args": [1]}},
            {"probe": {"command": "run", "env": {"TOKEN": 2}}},
            {"probe": {"command": "run", "tools": {"include": [""]}}},
            {"probe": {"command": "run", "unexpected": True}},
            {"probe": {"url": "https://example.com", "xnobrain_connection_id": "nope"}},
            {
                "probe": {
                    "url": "https://example.com",
                    "headers": {"Authorization": "x"},
                    "xnobrain_connection_id": "13ac11ac-a8cf-e8cc-b483-ba397507195a",
                }
            },
            {"probe": {"url": "https://example.com", "xnobrain_platform_id": "../admin"}},
            {
                "probe": {
                    "url": "https://example.com",
                    "headers": {"Authorization": "x"},
                    "xnobrain_platform_id": "xno-financial-statements",
                }
            },
            {
                "probe": {
                    "url": "https://example.com",
                    "xnobrain_platform_id": "xno-financial-statements",
                    "xnobrain_connection_id": "13ac11ac-a8cf-e8cc-b483-ba397507195a",
                }
            },
        )
        for servers in invalid:
            with self.subTest(servers=servers), self.assertRaises(AgentAPIError):
                self.adapter.update_mcp("agent", servers)
            self.assertEqual(self.adapter.config, {})

    def test_stdio_idle_timeout_round_trips_and_is_bounded(self) -> None:
        for extra in ({"idle_timeout_seconds": 30}, {"lifecycle": {"idle_timeout_seconds": 86400}}):
            with self.subTest(extra=extra):
                self.adapter.update_mcp("agent", {"local": {"command": "npx", **extra}})
                self.assertEqual(
                    self.adapter.get_mcp("agent")["servers"]["local"], {"command": "npx", **extra}
                )
        url = "https://example.com/mcp"
        invalid = (
            {"command": "npx", "idle_timeout_seconds": 0},
            {"command": "npx", "idle_timeout_seconds": 86401},
            {"command": "npx", "idle_timeout_seconds": True},
            {"command": "npx", "idle_timeout_seconds": "5"},
            {"command": "npx", "lifecycle": {"idle_timeout_seconds": -1}},
            {"command": "npx", "lifecycle": {"other": 1}},
            {"command": "npx", "lifecycle": 5},
            {"url": url, "idle_timeout_seconds": 30},
            {"url": url, "lifecycle": {"idle_timeout_seconds": 30}},
        )
        for entry in invalid:
            with self.subTest(entry=entry), self.assertRaises(AgentAPIError):
                self.adapter.update_mcp("agent", {"bad": entry})

    def test_shadow_servers_are_hidden_and_preserved_on_edit(self) -> None:
        self.adapter.config = {
            "mcp_servers": {"plugin__docs": {"enabled": False, "xnobrain_plugin_shadow": True}}
        }
        self.assertEqual(self.adapter.get_mcp("agent")["servers"], {})
        with self.assertRaises(AgentAPIError) as raised:
            self.adapter.update_mcp("agent", {"plugin__docs": {"url": "https://example.com/mcp"}})
        self.assertEqual(raised.exception.code, "mcp_server_managed")
        result = self.adapter.update_mcp("agent", {"custom": {"url": "https://example.com/mcp"}})
        self.assertEqual(set(result["servers"]), {"custom"})
        self.assertTrue(
            self.adapter.config["mcp_servers"]["plugin__docs"]["xnobrain_plugin_shadow"]
        )

    def test_masked_env_is_kept_on_stdio_edit(self) -> None:
        self.adapter.update_mcp(
            "agent",
            {"local": {"command": "npx", "env": {"API_KEY": "secret", "MODE": "a"}}},
        )
        masked = self.adapter.get_mcp("agent")["servers"]["local"]
        self.assertEqual(masked["env"], {"API_KEY": "***", "MODE": "***"})
        masked["args"] = ["-y"]
        masked["env"]["MODE"] = "b"
        self.adapter.update_mcp("agent", {"local": masked})
        saved = self.adapter.config["mcp_servers"]["local"]
        self.assertEqual(saved["env"], {"API_KEY": "secret", "MODE": "b"})
        self.assertEqual(self.adapter.get_mcp("agent")["servers"]["local"]["env"]["API_KEY"], "***")

    def test_masked_value_without_saved_counterpart_is_rejected(self) -> None:
        self.adapter.update_mcp("agent", {"local": {"command": "npx", "env": {"A": "x"}}})
        before = dict(self.adapter.config)
        cases = (
            {"local": {"command": "npx", "env": {"NEW_KEY": "***"}}},
            {"renamed": {"command": "npx", "env": {"A": "***"}}},
            {"remote": {"url": "https://example.com/mcp", "headers": {"Authorization": "***"}}},
            {"local": {"url": "https://example.com/mcp", "headers": {"A": "***"}}},
        )
        for servers in cases:
            with self.subTest(servers=servers), self.assertRaises(AgentAPIError) as raised:
                self.adapter.update_mcp("agent", servers)
            self.assertEqual(raised.exception.code, "invalid_mcp_config")
            self.assertEqual(self.adapter.config, before)

    def test_remote_literal_headers_are_unchanged(self) -> None:
        remote = {"url": "https://example.com/mcp", "headers": {"X-Key": "literal"}}
        self.adapter.update_mcp("agent", {"remote": remote})
        self.assertEqual(self.adapter.config["mcp_servers"]["remote"], remote)
        self.assertEqual(
            self.adapter.get_mcp("agent")["servers"]["remote"]["headers"], {"X-Key": "***"}
        )


class MCPOrganizationGrantTests(unittest.TestCase):
    def test_organization_mcp_management_requires_the_signed_agent(self):
        organization = TrustedRequestContext(
            subject="admin-1",
            tenant_id="organization-org-1",
            organization_id="org-1",
        )
        with self.assertRaises(ServiceError) as raised:
            MCPService._require_organization_grant("research", organization)
        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(raised.exception.code, "permission_denied")

        signed = TrustedRequestContext(
            subject="admin-1",
            tenant_id="organization-org-1",
            organization_id="org-1",
            channel_manage_agent_id="research",
        )
        MCPService._require_organization_grant("research", signed)
        with self.assertRaises(ServiceError):
            MCPService._require_organization_grant("writer", signed)

        personal = TrustedRequestContext(subject="person-1", tenant_id="tenant-1")
        MCPService._require_organization_grant("research", personal)


if __name__ == "__main__":
    unittest.main()
