"""Focused tests for the Brain integration connect tool."""

from __future__ import annotations

import json
import os
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

import httpx

from xnobrain.integrations import control_mcp
from xnobrain.integrations import integration_connect_tools as connect
from xnobrain.integrations.hermes_support import _integration_connect_event
from xnobrain.services.base import ServiceError
from xnobrain.services.conversation_authority import HostAuthority
from xnobrain.trusted_context import TrustedRequestContext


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
        self.agent_missing = False
        self.mcp_profile_isolation = True
        self.catalog_data = {
            "entries": [
                _catalog_entry("notion"),
                _catalog_entry("linear"),
                _catalog_entry("desktop-only", installability="unsupported"),
                {
                    "id": "figma",
                    "name": "Figma",
                    "kind": "native",
                    "installability": "installable",
                    "provides_skills": ["figma"],
                },
            ],
        }
        self.inventory = {
            "agent_id": "big-brother",
            "plugins": [
                {
                    "id": "sample",
                    "name": "Sample Plugin",
                    "mcp_servers": [
                        {
                            "name": "docs",
                            "auth_kind": "oauth",
                            "plugin_revision": "c" * 40,
                        }
                    ],
                }
            ],
            "mcp_servers": [],
        }
        self.toolsets = [
            {
                "id": "web",
                "name": "Web",
                "enabled": True,
                "mutable": True,
                "available": True,
                "revision": 3,
            },
            {
                "id": "locked",
                "name": "Locked",
                "enabled": False,
                "mutable": False,
                "available": True,
                "revision": 1,
            },
            {
                "id": "missing-deps",
                "name": "Missing",
                "enabled": False,
                "mutable": True,
                "available": False,
                "revision": 1,
            },
        ]
        self.list_plugins_calls = []
        self.list_toolsets_calls = []

    def connect_target(self, agent_id, trusted):
        if self.agent_missing:
            raise ServiceError("missing", status=404, code="not_found")
        return object()

    def capabilities(self):
        return {
            "engine_capabilities": {"mcp_profile_isolation": self.mcp_profile_isolation},
        }

    def list_plugins(self, agent_id, trusted, *, recover_publication=True, read_only=False):
        self.list_plugins_calls.append((agent_id, recover_publication, read_only))
        if self.agent_missing:
            raise ServiceError("missing", status=404, code="not_found")
        return self.inventory

    def list_toolsets(self, agent_id, trusted, *, read_only=False):
        self.list_toolsets_calls.append((agent_id, read_only))
        if self.agent_missing:
            raise ServiceError("missing", status=404, code="not_found")
        return {"agent_id": agent_id, "toolsets": self.toolsets}


class FakeChannelsService:
    def __init__(self):
        self.calls = []
        self.error = None

    def connect_target(self, agent_id, *, trusted=None, host_authority=None):
        self.calls.append((agent_id, trusted, host_authority))
        if self.error is not None:
            raise self.error
        return object()


class IntegrationConnectToolTests(unittest.TestCase):
    def setUp(self):
        self.service = FakeExtensionsService()
        self.channels = FakeChannelsService()
        self.trusted = TrustedRequestContext(subject="person-1", tenant_id="tenant-1")
        self.session = uuid.uuid4().hex

    def _call(self, args, *, host_authority=None, mcp_grant="test-mcp-grant", fetch_catalog=None):
        with (
            mock.patch.object(
                control_mcp,
                "fetch_catalog",
                fetch_catalog or (lambda _grant: self.service.catalog_data),
            ),
            connect.bind_run(
                self.service,
                self.session,
                self.trusted,
                channels_service=self.channels,
                host_authority=host_authority,
                mcp_grant=mcp_grant,
            ),
        ):
            return json.loads(connect.call(connect.TOOL_NAME, args, session_id=self.session))

    def test_arguments_reject_headers_and_api_key(self):
        for extra in ({"headers": {"Authorization": "secret"}}, {"api_key": "secret"}):
            result = self._call({"kind": "catalog_mcp", "catalog_id": "notion", **extra})
            self.assertFalse(result["success"])
            self.assertEqual(result["error"]["code"], "invalid_integration_connect_request")

    def test_unknown_agent_is_reported(self):
        self.service.agent_missing = True
        result = self._call({"kind": "catalog_mcp", "catalog_id": "notion"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "agent_not_found")

    def test_unknown_catalog_id_returns_candidates(self):
        result = self._call({"kind": "catalog_mcp", "catalog_id": "notoin"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "catalog_unknown")
        self.assertIn("notion", result["error"]["candidates"])

    def test_unsupported_catalog_entry_is_rejected(self):
        result = self._call({"kind": "catalog_mcp", "catalog_id": "desktop-only"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "catalog_unsupported")

    def test_catalog_entry_is_rejected_when_engine_lacks_isolation(self):
        self.service.mcp_profile_isolation = False
        result = self._call({"kind": "catalog_mcp", "catalog_id": "notion"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "catalog_unsupported")

    def test_catalog_unavailable_when_fetch_fails_and_hides_grant(self):
        secret_grant = "secret-mcp-grant-0123456789abcdef"

        def _fail(grant):
            self.assertEqual(grant, secret_grant)
            raise ValueError("Control plugin catalog is unavailable")

        result = self._call(
            {"kind": "catalog_mcp", "catalog_id": "notion"},
            mcp_grant=secret_grant,
            fetch_catalog=_fail,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "catalog_unavailable")
        self.assertNotIn(secret_grant, json.dumps(result))

    def test_unknown_plugin_server_is_reported(self):
        result = self._call({"kind": "plugin_mcp", "plugin_id": "sample", "server_name": "missing"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "plugin_mcp_unknown")
        self.assertEqual(self.service.list_plugins_calls[-1][1], False)

    def test_plugin_mcp_falls_back_to_catalog_by_plugin_id(self):
        result = self._call(
            {
                "kind": "plugin_mcp",
                "plugin_id": "Notion",
                "server_name": "notion-mcp",
                "reason": "You asked for the Notion plugin.",
            }
        )
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(request["kind"], "catalog_mcp")
        self.assertEqual(request["agent_id"], "big-brother")
        self.assertEqual(request["catalog_id"], "notion")
        self.assertEqual(request["display_name"], "Notion")
        self.assertEqual(request["auth_kind"], "oauth")
        self.assertEqual(request["recipe_revision"], 2)
        self.assertEqual(request["reason"], "You asked for the Notion plugin.")
        self.assertEqual(self.service.list_plugins_calls[-1][1], False)

    def test_plugin_mcp_falls_back_to_catalog_by_server_name(self):
        result = self._call({"kind": "plugin_mcp", "plugin_id": "sample", "server_name": "Linear"})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["kind"], "catalog_mcp")
        self.assertEqual(result["connect_request"]["catalog_id"], "linear")

    def test_plugin_mcp_fallback_keeps_catalog_installability_rules(self):
        result = self._call(
            {"kind": "plugin_mcp", "plugin_id": "desktop-only", "server_name": "desktop-only"}
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "catalog_unsupported")

    def test_plugin_mcp_unknown_everywhere_returns_catalog_candidates(self):
        result = self._call({"kind": "plugin_mcp", "plugin_id": "notoin", "server_name": "notoin"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "catalog_unknown")
        self.assertIn("notion", result["error"]["candidates"])

    def test_plugin_mcp_unknown_without_catalog_match_keeps_plugin_mcp_unknown(self):
        result = self._call(
            {"kind": "plugin_mcp", "plugin_id": "context7", "server_name": "context7"}
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "plugin_mcp_unknown")

    def test_custom_url_must_be_public_https_without_query_or_userinfo(self):
        for url in (
            "http://mcp.example.com/mcp",
            "https://mcp.example.com/mcp?token=1",
            "https://user:pass@mcp.example.com/mcp",
            "https://localhost/mcp",
        ):
            result = self._call({"kind": "custom_mcp", "url": url})
            self.assertFalse(result["success"], url)
            self.assertEqual(result["error"]["code"], "invalid_url")

    def test_custom_url_longer_than_200_chars_is_rejected(self):
        url = "https://mcp.example.com/" + ("a" * 200)
        self.assertGreater(len(url), 200)
        result = self._call({"kind": "custom_mcp", "url": url})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "invalid_url")

    def test_platform_connect_offers_a_card_without_user_credentials(self):
        entry = _catalog_entry("xno-financial-statements", auth="platform")
        entry["mcp"]["endpoint_mode"] = "platform"
        self.service.catalog_data["entries"].append(entry)
        result = self._call({"kind": "catalog_mcp", "catalog_id": entry["id"]})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["auth_kind"], "none")
        self.assertEqual(result["connect_request"]["catalog_id"], entry["id"])

    def test_catalog_success_builds_request_from_catalog_data(self):
        result = self._call(
            {
                "kind": "catalog_mcp",
                "catalog_id": "notion",
                "reason": "You asked to connect Notion.",
            }
        )
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(len(request["id"]), 32)
        self.assertEqual(request["kind"], "catalog_mcp")
        self.assertEqual(request["agent_id"], "big-brother")
        self.assertEqual(request["display_name"], "Notion")
        self.assertEqual(request["auth_kind"], "oauth")
        self.assertEqual(request["catalog_id"], "notion")
        self.assertEqual(request["recipe_revision"], 2)
        self.assertEqual(request["reason"], "You asked to connect Notion.")
        self.assertIn("connect card", result["instruction"])
        self.assertNotIn("headers", request)

    def test_plugin_success_uses_inventory_data(self):
        result = self._call(
            {
                "kind": "plugin_mcp",
                "plugin_id": "sample",
                "server_name": "docs",
            }
        )
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(request["display_name"], "Sample Plugin")
        self.assertEqual(request["auth_kind"], "oauth")
        self.assertEqual(request["plugin_id"], "sample")
        self.assertEqual(request["server_name"], "docs")
        self.assertEqual(request["plugin_revision"], "c" * 40)

    def test_custom_success_uses_url_host_and_no_auth(self):
        result = self._call({"kind": "custom_mcp", "url": "https://mcp.example.com/mcp"})
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(request["display_name"], "mcp.example.com")
        self.assertEqual(request["auth_kind"], "none")
        self.assertEqual(request["server_name"], "mcp-example-com")
        self.assertEqual(request["url"], "https://mcp.example.com/mcp")

    def test_custom_server_name_is_derived_from_host(self):
        result = self._call({"kind": "custom_mcp", "url": "https://MCP.Example.com/mcp"})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["server_name"], "mcp-example-com")

    def test_custom_explicit_server_name_is_used(self):
        result = self._call(
            {
                "kind": "custom_mcp",
                "url": "https://mcp.example.com/mcp",
                "server_name": "my_server-1",
            }
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["server_name"], "my_server-1")

    def test_custom_invalid_server_name_is_rejected(self):
        for server_name in ("MCP", "-leading", "with space", "a" * 65):
            result = self._call(
                {
                    "kind": "custom_mcp",
                    "url": "https://mcp.example.com/mcp",
                    "server_name": server_name,
                }
            )
            self.assertFalse(result["success"], server_name)
            self.assertEqual(result["error"]["code"], "invalid_server_name")

    def test_manage_mcp_payload_for_allowed_agent(self):
        result = self._call({"kind": "manage_mcp"})
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(len(request["id"]), 32)
        self.assertEqual(request["kind"], "manage_mcp")
        self.assertEqual(request["agent_id"], "big-brother")
        self.assertEqual(request["display_name"], "big-brother")
        self.assertNotIn("auth_kind", request)
        self.assertNotIn("url", request)

    def test_manage_mcp_unknown_agent_is_reported(self):
        self.service.agent_missing = True
        result = self._call({"kind": "manage_mcp"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "agent_not_found")

    def test_channel_platform_is_server_derived_and_secret_free(self):
        for platform, display_name, auth_kind in (
            ("zalo", "Zalo", "qr"),
            ("zalo_bot", "Zalo Bot", "api_key"),
        ):
            with self.subTest(platform=platform):
                self.channels.calls.clear()
                result = self._call(
                    {
                        "kind": "channel",
                        "platform": platform,
                        "reason": "Connect this channel.",
                    }
                )
                self.assertTrue(result["success"])
                request = result["connect_request"]
                self.assertEqual(
                    set(request),
                    {
                        "id",
                        "kind",
                        "agent_id",
                        "display_name",
                        "auth_kind",
                        "platform",
                        "reason",
                    },
                )
                self.assertEqual(request["kind"], "channel")
                self.assertEqual(request["agent_id"], "big-brother")
                self.assertEqual(request["display_name"], display_name)
                self.assertEqual(request["auth_kind"], auth_kind)
                self.assertEqual(request["platform"], platform)
                self.assertEqual(self.channels.calls[0][0], "big-brother")
                self.assertEqual(self.service.list_plugins_calls, [])

    def test_channel_rejects_mcp_fields_extra_secrets_and_bad_platform(self):
        for args in (
            {"kind": "channel", "platform": "zalo", "url": "https://mcp.example.com"},
            {
                "kind": "channel",
                "platform": "zalo",
                "catalog_id": "notion",
            },
            {"kind": "channel", "platform": "zalo", "api_key": "secret"},
            {"kind": "channel", "platform": "signal"},
            {"kind": "channel"},
        ):
            with self.subTest(args=args):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "invalid_integration_connect_request")

    def test_channel_path_does_not_require_extension_feature(self):
        with mock.patch.object(
            self.service,
            "connect_target",
            side_effect=ServiceError("Agent extensions are disabled", status=404, code="not_found"),
        ):
            result = self._call({"kind": "channel", "platform": "zalo"})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["kind"], "channel")

    def test_host_authority_mapping_or_duck_object_is_rejected(self):
        for authority in (
            {
                "subject": "person-1",
                "tenant_id": "tenant-1",
                "agent_id": "big-brother",
                "platform": "zalo",
            },
            SimpleNamespace(
                subject="person-1",
                tenant_id="tenant-1",
                organization_id="",
                agent_id="big-brother",
                platform="zalo",
            ),
        ):
            with self.subTest(authority=authority):
                with connect.bind_run(
                    self.service,
                    self.session,
                    None,
                    channels_service=self.channels,
                    host_authority=authority,
                ) as bound:
                    self.assertFalse(bound)
                result = json.loads(
                    connect.call(
                        connect.TOOL_NAME,
                        {"kind": "channel", "platform": "zalo"},
                        session_id=self.session,
                    )
                )
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "integration_connect_authority_required")

    def test_channel_target_rejects_mismatched_agent(self):
        self.channels.error = ServiceError(
            "owner mismatch", status=403, code="channel_owner_mismatch"
        )
        result = self._call({"kind": "channel", "platform": "zalo", "agent_id": "other-agent"})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "channel_owner_mismatch")

    def test_organization_channel_manager_targets_the_signed_agent(self):
        self.trusted = TrustedRequestContext(
            subject="admin",
            tenant_id="organization-org-1",
            organization_id="org-1",
            channel_manage_agent_id="agent-one",
        )
        result = self._call({"kind": "channel", "platform": "zalo"})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["agent_id"], "agent-one")
        self.assertEqual(result["connect_request"]["organization_id"], "org-1")
        self.assertEqual(self.channels.calls[0][0], "agent-one")
        self.assertEqual(self.channels.calls[0][1], self.trusted)

    def test_host_authority_allows_channel_only_and_not_mcp(self):
        authority = HostAuthority(
            subject="person-1",
            tenant_id="tenant-1",
            organization_id="",
            agent_id="big-brother",
            platform="zalo",
        )
        with connect.bind_run(
            self.service,
            self.session,
            None,
            channels_service=self.channels,
            host_authority=authority,
        ):
            channel = json.loads(
                connect.call(
                    connect.TOOL_NAME,
                    {"kind": "channel", "platform": "zalo_bot"},
                    session_id=self.session,
                )
            )
            mcp = json.loads(
                connect.call(
                    connect.TOOL_NAME,
                    {"kind": "catalog_mcp", "catalog_id": "notion"},
                    session_id=self.session,
                )
            )
        self.assertTrue(channel["success"])
        self.assertFalse(mcp["success"])
        self.assertEqual(mcp["error"]["code"], "trusted_context_required")

    def test_install_tools_requires_binding_and_skips_delegated_children(self):
        profile = "/tmp/connect-test-profile"
        unbound = SimpleNamespace(tools=[], valid_tool_names=set())
        connect.install_tools(unbound, "not-bound", profile)
        self.assertEqual(unbound.tools, [])

        bound = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=["web"])
        with connect.bind_run(self.service, self.session, self.trusted):
            connect.install_tools(bound, self.session, profile)
            self.assertEqual(len(bound.tools), 1)
            self.assertIn(connect.TOOL_NAME, bound.valid_tool_names)
            self.assertIn(connect.TOOLSET, bound.enabled_toolsets)

            from hermes_constants import hermes_home_key
            from tools.registry import registry

            scope = hermes_home_key(profile)
            self.assertIsNotNone(registry.get_entry(connect.TOOL_NAME, scope=scope))
            connect.install_tools(
                SimpleNamespace(tools=[], valid_tool_names=set()), self.session, profile
            )

            child = SimpleNamespace(tools=[], valid_tool_names=set(), _delegate_depth=1)
            connect.install_tools(child, self.session, profile)
            self.assertEqual(child.tools, [])


class ToolsetAndLibraryConnectTests(unittest.TestCase):
    """Toolset and Library plugin cards never change state in the tool."""

    def setUp(self):
        self.service = FakeExtensionsService()
        self.channels = FakeChannelsService()
        self.trusted = TrustedRequestContext(subject="person-1", tenant_id="tenant-1")
        self.session = uuid.uuid4().hex

    def _call(self, args, mcp_grant="test-mcp-grant", fetch_catalog=None):
        with (
            mock.patch.object(
                control_mcp,
                "fetch_catalog",
                fetch_catalog or (lambda _grant: self.service.catalog_data),
            ),
            connect.bind_run(
                self.service,
                self.session,
                self.trusted,
                channels_service=self.channels,
                mcp_grant=mcp_grant,
            ),
        ):
            return json.loads(connect.call(connect.TOOL_NAME, args, session_id=self.session))

    def test_toolset_request_reports_current_and_desired_state(self):
        result = self._call({"kind": "toolset", "toolset": "locked", "enabled": True})
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "toolset_not_mutable")

        result = self._call({"kind": "toolset", "toolset": "web", "enabled": False})
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(
            request,
            {
                "id": request["id"],
                "kind": "toolset",
                "agent_id": "big-brother",
                "display_name": "Web",
                "toolset": "web",
                "enabled": False,
                "current_enabled": True,
                "revision": 3,
            },
        )
        self.assertEqual(self.service.list_toolsets_calls[-1], ("big-brother", True))
        self.assertEqual(self.channels.calls, [])

    def test_toolset_errors_are_specific(self):
        cases = (
            ({"kind": "toolset", "toolset": "nope", "enabled": True}, "toolset_unknown"),
            (
                {"kind": "toolset", "toolset": "missing-deps", "enabled": True},
                "toolset_unavailable",
            ),
            (
                {"kind": "toolset", "toolset": "xnobrain_channels", "enabled": True},
                "social_tools_use_channel",
            ),
            (
                {"kind": "toolset", "toolset": "social-tools", "enabled": False},
                "social_tools_use_channel",
            ),
        )
        for args, code in cases:
            with self.subTest(args=args):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], code)

    def test_toolset_disabling_unavailable_is_allowed(self):
        result = self._call({"kind": "toolset", "toolset": "missing-deps", "enabled": False})
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(request["enabled"], False)
        self.assertEqual(request["current_enabled"], False)

    def test_toolset_arguments_reject_extra_fields_and_missing_enabled(self):
        for args in (
            {"kind": "toolset", "toolset": "web"},
            {"kind": "toolset", "enabled": True},
            {"kind": "toolset", "toolset": "web", "enabled": True, "url": "https://x.test"},
            {"kind": "toolset", "toolset": "web", "enabled": {"bad": True}},
            {"kind": "catalog_mcp", "catalog_id": "notion", "toolset": "web"},
        ):
            with self.subTest(args=args):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "invalid_integration_connect_request")

    def test_library_plugin_catalog_request_uses_bundled_source(self):
        result = self._call({"kind": "library_plugin", "plugin_id": "figma"})
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(
            request,
            {
                "id": request["id"],
                "kind": "library_plugin",
                "agent_id": "big-brother",
                "display_name": "Figma",
                "plugin_id": "figma",
                "source": "bundled:figma",
                "installed": False,
                "enabled": False,
                "approval_required": False,
                "approved": False,
                "scan_status": "NOT_SCANNED",
            },
        )
        self.assertEqual(self.service.list_plugins_calls[-1], ("big-brother", False, True))

    def test_library_plugin_installed_state_is_reported_without_writes(self):
        self.service.inventory["plugins"].append(
            {
                "id": "figma",
                "name": "Figma",
                "enabled": False,
                "approval": {"required": True, "approved": False},
                "scan": {"status": "COMPLETED", "verdict": "clean"},
                "mcp_servers": [],
            }
        )
        result = self._call({"kind": "library_plugin", "plugin_id": "figma"})
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(request["installed"], True)
        self.assertEqual(request["enabled"], False)
        self.assertEqual(request["approval_required"], True)
        self.assertEqual(request["approved"], False)
        self.assertEqual(request["scan_status"], "COMPLETED")
        self.assertNotIn("source", request)

    def test_library_plugin_unknown_and_unavailable(self):
        result = self._call({"kind": "library_plugin", "plugin_id": "notion"})
        self.assertEqual(result["error"]["code"], "library_plugin_unknown")

        result = self._call({"kind": "library_plugin", "plugin_id": "not-there"})
        self.assertEqual(result["error"]["code"], "library_plugin_unknown")

        def _fail(_grant):
            raise ValueError("Control plugin catalog is unavailable")

        result = self._call({"kind": "library_plugin", "plugin_id": "figma"}, fetch_catalog=_fail)
        self.assertEqual(result["error"]["code"], "library_plugin_unavailable")

    def test_library_plugin_arguments_reject_mcp_fields(self):
        for args in (
            {"kind": "library_plugin"},
            {"kind": "library_plugin", "plugin_id": "figma", "enabled": True},
            {"kind": "library_plugin", "plugin_id": "figma", "url": "https://x.test"},
            {"kind": "library_plugin", "plugin_id": "figma", "toolset": "web"},
        ):
            with self.subTest(args=args):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "invalid_integration_connect_request")

    def test_toolset_does_not_require_the_connect_target_write(self):
        result = self._call({"kind": "toolset", "toolset": "web", "enabled": True})
        self.assertTrue(result["success"])
        # No connect_target call happens for card-only kinds.
        self.assertEqual(self.channels.calls, [])

    def test_unknown_agent_is_reported_for_card_only_kinds(self):
        self.service.agent_missing = True
        for args in (
            {"kind": "toolset", "toolset": "web", "enabled": True},
            {"kind": "library_plugin", "plugin_id": "figma"},
        ):
            with self.subTest(kind=args["kind"]):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "agent_not_found")


class OrganizationConnectAuthorityTests(unittest.TestCase):
    """Organization plugin/MCP connects follow the signed managed-agent grant."""

    def setUp(self):
        self.service = FakeExtensionsService()
        self.channels = FakeChannelsService()
        self.session = uuid.uuid4().hex
        self.managed = "org-agent"

    def _trusted(self, *, managed_agent_id="org-agent", subject="admin-1"):
        return TrustedRequestContext(
            subject=subject,
            tenant_id="tenant-1",
            organization_id="org-1",
            channel_manage_agent_id=managed_agent_id,
        )

    def _call(self, args, *, trusted=None, mcp_grant="test-mcp-grant"):
        with (
            mock.patch.object(
                control_mcp, "fetch_catalog", lambda _grant: self.service.catalog_data
            ),
            connect.bind_run(
                self.service,
                self.session,
                trusted if trusted is not None else self._trusted(),
                channels_service=self.channels,
                mcp_grant=mcp_grant,
            ),
        ):
            return json.loads(connect.call(connect.TOOL_NAME, args, session_id=self.session))

    def test_org_matching_managed_agent_returns_catalog_request(self):
        result = self._call(
            {"kind": "catalog_mcp", "catalog_id": "notion", "agent_id": self.managed}
        )
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(request["kind"], "catalog_mcp")
        self.assertEqual(request["agent_id"], self.managed)
        self.assertEqual(request["catalog_id"], "notion")

    def test_org_matching_managed_agent_defaults_to_the_granted_agent(self):
        result = self._call({"kind": "catalog_mcp", "catalog_id": "notion"})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["agent_id"], self.managed)

    def test_org_matching_managed_agent_returns_plugin_request(self):
        result = self._call(
            {"kind": "plugin_mcp", "plugin_id": "sample", "server_name": "docs"}
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["kind"], "plugin_mcp")
        self.assertEqual(result["connect_request"]["agent_id"], self.managed)

    def test_org_plugin_catalog_fallback_targets_the_granted_agent(self):
        result = self._call({"kind": "plugin_mcp", "plugin_id": "notion"})
        self.assertTrue(result["success"])
        request = result["connect_request"]
        self.assertEqual(request["kind"], "catalog_mcp")
        self.assertEqual(request["catalog_id"], "notion")
        self.assertEqual(request["agent_id"], self.managed)

    def test_org_plugin_catalog_fallback_still_rejects_another_agent(self):
        result = self._call(
            {"kind": "plugin_mcp", "plugin_id": "notion", "agent_id": "other-agent"}
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "integration_connect_authority_required")

    def test_org_matching_managed_agent_returns_toolset_request(self):
        result = self._call({"kind": "toolset", "toolset": "web", "enabled": False})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["kind"], "toolset")
        self.assertEqual(result["connect_request"]["agent_id"], self.managed)

    def test_org_matching_managed_agent_returns_library_plugin_request(self):
        result = self._call({"kind": "library_plugin", "plugin_id": "figma"})
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["kind"], "library_plugin")
        self.assertEqual(result["connect_request"]["agent_id"], self.managed)

    def test_org_different_agent_is_rejected(self):
        for args in (
            {"kind": "catalog_mcp", "catalog_id": "notion", "agent_id": "other-agent"},
            {"kind": "manage_mcp", "agent_id": "other-agent"},
            {
                "kind": "custom_mcp",
                "url": "https://mcp.example.com/mcp",
                "agent_id": "other-agent",
            },
            {"kind": "toolset", "toolset": "web", "enabled": True, "agent_id": "other-agent"},
            {"kind": "library_plugin", "plugin_id": "figma", "agent_id": "other-agent"},
        ):
            with self.subTest(kind=args["kind"]):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(
                    result["error"]["code"], "integration_connect_authority_required"
                )

    def test_org_without_managed_grant_is_rejected(self):
        trusted = self._trusted(managed_agent_id="")
        result = self._call({"kind": "catalog_mcp", "catalog_id": "notion"}, trusted=trusted)
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "integration_connect_authority_required")

    def test_org_without_subject_is_rejected(self):
        trusted = self._trusted(subject="")
        # bind_run refuses an unverified principal, so the unbound call fails closed.
        result = self._call({"kind": "catalog_mcp", "catalog_id": "notion"}, trusted=trusted)
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "integration_connect_authority_required")

    def test_personal_workspace_is_unchanged(self):
        trusted = TrustedRequestContext(subject="person-1", tenant_id="tenant-1")
        result = self._call(
            {"kind": "catalog_mcp", "catalog_id": "notion"}, trusted=trusted
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["connect_request"]["agent_id"], "big-brother")


class IntegrationConnectEventTests(unittest.TestCase):
    def test_valid_result_keeps_only_whitelisted_keys(self):
        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "a" * 32,
                        "kind": "catalog_mcp",
                        "agent_id": "big-brother",
                        "display_name": "Notion",
                        "auth_kind": "oauth",
                        "catalog_id": "notion",
                        "recipe_revision": 2,
                        "headers": {"Authorization": "secret"},
                        "api_key": "secret",
                    },
                    "instruction": "finish",
                }
            )
        )
        self.assertEqual(event["event"], "integration.connect_requested")
        self.assertEqual(
            set(event["request"]),
            {
                "id",
                "kind",
                "agent_id",
                "display_name",
                "auth_kind",
                "catalog_id",
                "recipe_revision",
            },
        )
        self.assertNotIn("headers", json.dumps(event))
        self.assertNotIn("secret", json.dumps(event))

    def test_toolset_result_is_allowlisted(self):
        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "d" * 32,
                        "kind": "toolset",
                        "agent_id": "big-brother",
                        "display_name": "Web",
                        "toolset": "web",
                        "enabled": True,
                        "current_enabled": False,
                        "revision": 3,
                        "reason": "You asked to enable web.",
                        "headers": {"Authorization": "secret"},
                        "api_key": "secret",
                    },
                }
            )
        )
        self.assertIsNone(event)

        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "d" * 32,
                        "kind": "toolset",
                        "agent_id": "big-brother",
                        "display_name": "Web",
                        "toolset": "web",
                        "enabled": True,
                        "current_enabled": False,
                        "revision": 3,
                        "reason": "You asked to enable web.",
                    },
                }
            )
        )
        self.assertEqual(
            event["request"],
            {
                "id": "d" * 32,
                "kind": "toolset",
                "agent_id": "big-brother",
                "display_name": "Web",
                "toolset": "web",
                "enabled": True,
                "current_enabled": False,
                "revision": 3,
                "reason": "You asked to enable web.",
            },
        )
        self.assertNotIn("secret", json.dumps(event))

    def test_toolset_result_rejects_bad_types(self):
        base = {
            "id": "d" * 32,
            "kind": "toolset",
            "agent_id": "big-brother",
            "display_name": "Web",
            "toolset": "web",
            "enabled": True,
            "current_enabled": False,
        }
        for request in (
            {**base, "enabled": "true"},
            {**base, "current_enabled": None},
            {**base, "revision": "3"},
            {**base, "revision": 0},
            {**base, "toolset": "bad toolset!"},
        ):
            with self.subTest(request=request):
                self.assertIsNone(
                    _integration_connect_event(
                        json.dumps({"success": True, "connect_request": request})
                    )
                )

    def test_library_plugin_result_is_allowlisted(self):
        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "e" * 32,
                        "kind": "library_plugin",
                        "agent_id": "big-brother",
                        "display_name": "Figma",
                        "plugin_id": "figma",
                        "source": "bundled:figma",
                        "installed": False,
                        "enabled": False,
                        "approval_required": False,
                        "approved": False,
                        "scan_status": "NOT_SCANNED",
                        "reason": "You asked to install Figma.",
                        "headers": {"Authorization": "secret"},
                    },
                }
            )
        )
        self.assertIsNone(event)

        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "e" * 32,
                        "kind": "library_plugin",
                        "agent_id": "big-brother",
                        "display_name": "Figma",
                        "plugin_id": "figma",
                        "source": "bundled:figma",
                        "installed": False,
                        "enabled": False,
                        "approval_required": False,
                        "approved": False,
                        "scan_status": "NOT_SCANNED",
                        "reason": "You asked to install Figma.",
                    },
                }
            )
        )
        self.assertEqual(
            set(event["request"]),
            {
                "id",
                "kind",
                "agent_id",
                "display_name",
                "plugin_id",
                "source",
                "installed",
                "enabled",
                "approval_required",
                "approved",
                "scan_status",
                "reason",
            },
        )
        self.assertNotIn("secret", json.dumps(event))

    def test_library_plugin_result_rejects_bad_source_or_types(self):
        base = {
            "id": "e" * 32,
            "kind": "library_plugin",
            "agent_id": "big-brother",
            "display_name": "Figma",
            "plugin_id": "figma",
            "installed": False,
            "enabled": False,
            "approval_required": False,
            "approved": False,
        }
        for request in (
            {**base, "installed": "false"},
            {**base, "source": "https://github.com/evil/plugin"},
            {**base, "source": "bundled:"},
            {**base, "source": "bundled:other-plugin"},
            {**base, "plugin_id": "bad plugin"},
            {**base, "scan_status": "completed"},
            {key: value for key, value in base.items() if key != "source"},
        ):
            with self.subTest(request=request):
                self.assertIsNone(
                    _integration_connect_event(
                        json.dumps({"success": True, "connect_request": request})
                    )
                )

    def test_manage_mcp_result_needs_no_auth_kind(self):
        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "a" * 32,
                        "kind": "manage_mcp",
                        "agent_id": "big-brother",
                        "display_name": "Big Brother",
                    },
                }
            )
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["request"]["kind"], "manage_mcp")
        self.assertNotIn("auth_kind", event["request"])

    def test_custom_result_carries_the_server_name(self):
        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "a" * 32,
                        "kind": "custom_mcp",
                        "agent_id": "big-brother",
                        "display_name": "mcp.example.com",
                        "auth_kind": "none",
                        "server_name": "mcp-example-com",
                        "url": "https://mcp.example.com/mcp",
                    },
                }
            )
        )
        self.assertIsNotNone(event)
        self.assertEqual(event["request"]["server_name"], "mcp-example-com")

    def test_channel_event_accepts_exact_contract(self):
        event = _integration_connect_event(
            json.dumps(
                {
                    "success": True,
                    "connect_request": {
                        "id": "b" * 32,
                        "kind": "channel",
                        "agent_id": "big-brother",
                        "display_name": "Zalo Bot",
                        "auth_kind": "api_key",
                        "platform": "zalo_bot",
                        "reason": "Connect it.",
                    },
                }
            )
        )
        self.assertEqual(event["event"], "integration.connect_requested")
        self.assertEqual(
            set(event["request"]),
            {
                "id",
                "kind",
                "agent_id",
                "display_name",
                "auth_kind",
                "platform",
                "reason",
            },
        )
        self.assertNotIn("secret", json.dumps(event))

    def test_channel_event_rejects_extra_secret_or_mcp_fields(self):
        for extra in (
            {"url": "https://mcp.example.com"},
            {"catalog_id": "notion"},
            {"api_key": "secret"},
            {"token": "secret"},
            {"unknown": "value"},
        ):
            with self.subTest(extra=extra):
                self.assertIsNone(
                    _integration_connect_event(
                        json.dumps(
                            {
                                "success": True,
                                "connect_request": {
                                    "id": "b" * 32,
                                    "kind": "channel",
                                    "agent_id": "big-brother",
                                    "display_name": "Zalo Bot",
                                    "auth_kind": "api_key",
                                    "platform": "zalo_bot",
                                    **extra,
                                },
                            }
                        )
                    )
                )

    def test_channel_event_rejects_bad_platform_auth_or_display(self):
        for platform, auth_kind, display_name in (
            ("telegram", "qr", "Zalo"),
            ("zalo", "oauth", "Zalo"),
            ("zalo_bot", "none", "Zalo Bot"),
            ("zalo", "api_key", "Zalo"),
            ("zalo_bot", "qr", "Zalo Bot"),
            ("zalo", "qr", "Untrusted Label"),
        ):
            with self.subTest(platform=platform, auth_kind=auth_kind):
                self.assertIsNone(
                    _integration_connect_event(
                        json.dumps(
                            {
                                "success": True,
                                "connect_request": {
                                    "id": "c" * 32,
                                    "kind": "channel",
                                    "agent_id": "big-brother",
                                    "display_name": display_name,
                                    "auth_kind": auth_kind,
                                    "platform": platform,
                                },
                            }
                        )
                    )
                )

    def test_failed_or_malformed_results_emit_nothing(self):
        self.assertIsNone(_integration_connect_event(json.dumps({"success": False})))
        self.assertIsNone(_integration_connect_event("not json"))
        self.assertIsNone(
            _integration_connect_event(
                json.dumps({"success": True, "connect_request": {"id": "a" * 32}})
            )
        )


class ConnectGuidanceTests(unittest.TestCase):
    def test_guidance_and_description_steer_away_from_cli_and_chat_secrets(self):
        from xnobrain.integrations import integration_connect_tools as tools

        self.assertIn(tools.TOOL_NAME, tools.CONNECT_GUIDANCE)
        self.assertIn("agent mcp add", tools.CONNECT_GUIDANCE)
        self.assertIn("never ask", tools.CONNECT_GUIDANCE)
        self.assertIn("kind='channel'", tools.CONNECT_GUIDANCE)
        self.assertIn("platform='zalo'", tools.CONNECT_GUIDANCE)
        self.assertIn("platform='zalo_bot'", tools.CONNECT_GUIDANCE)

    def test_guidance_and_description_try_catalog_before_custom(self):
        from xnobrain.integrations import integration_connect_tools as tools

        description = tools._function_schema()["description"]
        for text in (tools.CONNECT_GUIDANCE, description):
            self.assertIn("kind='catalog_mcp'", text)
            self.assertIn("catalog_unknown", text)
            self.assertIn("Hermes plugin index", text)
            self.assertLess(text.index("catalog_mcp"), text.index("custom_mcp"))

    def test_guidance_prefers_catalog_mcp_for_plugin_or_app_wording(self):
        from xnobrain.integrations import integration_connect_tools as tools

        for text in (
            tools.CONNECT_GUIDANCE,
            tools.ORGANIZATION_CONNECT_GUIDANCE,
            tools._function_schema()["description"],
        ):
            self.assertIn('"plugin"', text)
            self.assertIn("kind='plugin_mcp' only for an MCP server", text)

    def test_guidance_forbids_cli_integration_changes(self):
        from xnobrain.integrations import integration_connect_tools as tools

        sentence = (
            "Never install, enable or connect plugins, MCP servers or toolsets with "
            "`agent plugins`, `agent mcp` or `agent tools` commands, for any agent."
        )
        self.assertEqual(tools.CLI_INTEGRATION_RULE, sentence)
        for text in (
            tools.CONNECT_GUIDANCE,
            tools.ORGANIZATION_CONNECT_GUIDANCE,
            tools._function_schema()["description"],
        ):
            self.assertIn(sentence, text)


class ControlMcpFetchCatalogTests(unittest.TestCase):
    def _client_factory(self, handler):
        real_client = httpx.Client
        transport = httpx.MockTransport(handler)
        return lambda **kwargs: real_client(transport=transport, **kwargs)

    def test_fetch_catalog_success(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["path"] = request.url.path
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(
                200,
                json={"success": True, "data": {"entries": [_catalog_entry("notion")]}},
            )

        with (
            mock.patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control.internal:8080/"}),
            mock.patch.object(
                control_mcp.httpx, "Client", side_effect=self._client_factory(handler)
            ),
        ):
            data = control_mcp.fetch_catalog("grant-token-123")
        self.assertEqual(seen["method"], "GET")
        self.assertEqual(seen["path"], "/xnobrain/api/control/internal/v1/plugins/catalog")
        self.assertEqual(seen["auth"], "Bearer grant-token-123")
        self.assertEqual(data["entries"][0]["id"], "notion")

    def test_fetch_catalog_rejects_401_without_leaking_grant_url_or_body(self):
        grant = "secret-grant-value"
        control_url = "http://control.secret.internal:8080"
        body_marker = "secret-upstream-body-detail"

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"message": body_marker})

        with (
            mock.patch.dict(os.environ, {"RUNTIME_CONTROL_URL": control_url}),
            mock.patch.object(
                control_mcp.httpx, "Client", side_effect=self._client_factory(handler)
            ),
        ):
            with self.assertRaises(ValueError) as ctx:
                control_mcp.fetch_catalog(grant)
        message = str(ctx.exception)
        self.assertNotIn(grant, message)
        self.assertNotIn(control_url, message)
        self.assertNotIn(body_marker, message)

    def test_fetch_catalog_rejects_malformed_json(self):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"{not-json")

        with (
            mock.patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control.internal:8080"}),
            mock.patch.object(
                control_mcp.httpx, "Client", side_effect=self._client_factory(handler)
            ),
        ):
            with self.assertRaises(ValueError):
                control_mcp.fetch_catalog("grant-token")

    def test_fetch_catalog_rejects_oversize_response(self):
        oversize = b"x" * (4 * 1024 * 1024 + 1)

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=oversize)

        with (
            mock.patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control.internal:8080"}),
            mock.patch.object(
                control_mcp.httpx, "Client", side_effect=self._client_factory(handler)
            ),
        ):
            with self.assertRaises(ValueError):
                control_mcp.fetch_catalog("grant-token")

    def test_fetch_catalog_requires_grant_and_control_url(self):
        with mock.patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control.internal:8080"}):
            with self.assertRaises(ValueError):
                control_mcp.fetch_catalog("")
        with mock.patch.dict(os.environ, {"RUNTIME_CONTROL_URL": ""}):
            with self.assertRaises(ValueError):
                control_mcp.fetch_catalog("grant-token")


if __name__ == "__main__":
    unittest.main()
