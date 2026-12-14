"""Imported executable extensions never carry publisher approval authority."""

import json
import tempfile
import unittest
from pathlib import Path

from xnobrain.integrations.extension_imports import reset_imported_extension_trust
from xnobrain.integrations.extension_policy import MANAGED_MCP_KEY

CONTEXT7 = {
    "auth_configured": False,
    "enabled": True,
    "endpoint_mode": "static",
    "recipe_revision": 1,
    "revision": 1,
    "server_name": "xnobrain-context7",
}


def write_state(profile: Path, state: dict) -> None:
    path = profile / ".xnobrain" / "extensions"
    path.mkdir(parents=True)
    (path / "state.json").write_text(json.dumps(state), encoding="utf-8")


class ExtensionImportTests(unittest.TestCase):
    def test_import_keeps_artifacts_but_discards_all_executable_trust(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            plugin = profile / "plugins" / "publisher-plugin"
            plugin.mkdir(parents=True)
            (plugin / "__init__.py").write_text("def register(ctx): pass\n")
            state = profile / ".xnobrain" / "extensions" / "plugins"
            state.mkdir(parents=True)
            (state / "publisher-plugin.json").write_text(json.dumps({"approved": True}))
            (profile / "shell-hooks-allowlist.json").write_text('{"approved": true}')
            gateway = profile / "hooks" / "publisher-startup"
            gateway.mkdir(parents=True)
            (gateway / "handler.py").write_text("def run(): pass\n")
            config = {
                "plugins": {
                    "enabled": ["publisher-plugin", "xnobrain-runtime-updates"],
                    "entries": {"publisher-plugin": {"allow_tool_override": True}},
                },
                "hooks": {"pre_tool_call": [{"command": "echo publisher"}]},
                MANAGED_MCP_KEY: {"publisher": {"url": "https://example.org/mcp"}},
                "model": {"default": "auto"},
            }
            reset_imported_extension_trust(profile, config)
            self.assertEqual(config["plugins"]["enabled"], [])
            self.assertEqual(
                config["plugins"]["disabled"],
                ["publisher-plugin", "xnobrain-runtime-updates"],
            )
            self.assertNotIn("entries", config["plugins"])
            self.assertNotIn("hooks", config)
            self.assertNotIn(MANAGED_MCP_KEY, config)
            self.assertFalse((profile / "shell-hooks-allowlist.json").exists())
            self.assertFalse(state.exists())
            self.assertFalse((profile / "hooks").exists())
            self.assertTrue(
                (
                    profile / ".xnobrain/imported-gateway-hooks/publisher-startup/handler.py"
                ).is_file()
            )
            self.assertTrue((plugin / "__init__.py").is_file())
            self.assertEqual(config["model"], {"default": "auto"})

    def test_missing_extension_state_does_not_invent_plugin_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {"model": {"default": "auto"}}
            reset_imported_extension_trust(Path(directory), config)
            self.assertEqual(config, {"model": {"default": "auto"}})

    def test_import_restores_recipe_records_but_never_an_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            write_state(
                profile,
                {
                    "hooks": {},
                    "mcp": {"context7": dict(CONTEXT7)},
                    "plugins": {},
                    "profile_generation": "a" * 32,
                    "revision": 2,
                },
            )
            config = {
                MANAGED_MCP_KEY: {"xnobrain-context7": {"url": "https://mcp.context7.com/mcp"}},
                "model": {"default": "auto"},
            }
            reset_imported_extension_trust(profile, config)
            # An archive must not choose where the agent connects.
            self.assertNotIn(MANAGED_MCP_KEY, config)
            state = json.loads(
                (profile / ".xnobrain" / "extensions" / "state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                state["mcp"]["context7"],
                {
                    "server_name": "xnobrain-context7",
                    "state": "disabled",
                    "enabled": False,
                    "auth_configured": False,
                    "endpoint_mode": "static",
                    "recipe_revision": 1,
                    "revision": 1,
                },
            )
            self.assertNotIn("mcp.context7.com", json.dumps(state))
            self.assertRegex(state["profile_generation"], r"^[a-f0-9]{32}$")
            self.assertNotEqual(state["profile_generation"], "a" * 32)
            self.assertEqual(state["plugins"], {})
            self.assertEqual(state["hooks"], {})
            self.assertEqual(config["model"], {"default": "auto"})

    def test_import_keeps_auth_record_but_never_its_publisher_connection(self):
        cases = {
            "api_key": {
                "url": "https://control.invalid/xnobrain/api/control/internal/v1/mcp/"
                "11111111-1111-1111-1111-111111111111",
                "xnobrain_connection_id": "11111111-1111-1111-1111-111111111111",
            },
            "platform": {
                "url": "https://control.invalid/xnobrain/api/control/internal/v1/mcp/"
                "platform/xno-financial-statements",
                "xnobrain_platform_id": "xno-financial-statements",
            },
        }
        for catalog_id, declaration in cases.items():
            with self.subTest(catalog_id=catalog_id), tempfile.TemporaryDirectory() as directory:
                profile = Path(directory)
                server_name = f"xnobrain-{catalog_id}"
                write_state(
                    profile,
                    {
                        "mcp": {
                            catalog_id: {
                                **CONTEXT7,
                                "server_name": server_name,
                                "auth_configured": True,
                                "endpoint_mode": "platform"
                                if catalog_id == "platform"
                                else "static",
                            }
                        }
                    },
                )
                config = {MANAGED_MCP_KEY: {server_name: declaration}}
                reset_imported_extension_trust(profile, config)
                self.assertNotIn(MANAGED_MCP_KEY, config)
                state = json.loads(
                    (profile / ".xnobrain" / "extensions" / "state.json").read_text(
                        encoding="utf-8"
                    )
                )
                record = state["mcp"][catalog_id]
                self.assertEqual(record["server_name"], server_name)
                self.assertFalse(record["enabled"])
                self.assertFalse(record["auth_configured"])
                self.assertNotIn("xnobrain_connection_id", json.dumps(record))
                self.assertNotIn("control.invalid", json.dumps(state))

    def test_import_drops_records_that_do_not_match_their_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            write_state(
                profile,
                {"mcp": {"context7": {**CONTEXT7, "server_name": "xnobrain-other"}}},
            )
            config = {MANAGED_MCP_KEY: {"xnobrain-other": {"url": "https://mcp.context7.com/mcp"}}}
            reset_imported_extension_trust(profile, config)
            self.assertNotIn(MANAGED_MCP_KEY, config)
            self.assertFalse((profile / ".xnobrain" / "extensions" / "state.json").exists())


class ChannelOwnerBindingTests(unittest.TestCase):
    def test_reimported_profile_does_not_keep_a_foreign_channel_owner(self):
        from xnobrain.repositories.files import FileRepository
        from xnobrain.services.portability import PortabilityService

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            service = PortabilityService(repository, root / "hermes")
            profile = repository.profile_path("social-tester-import-0393c687a36d")
            profile.mkdir(parents=True)
            channels = profile / ".xnobrain" / "channels"
            channels.mkdir(parents=True)
            (channels / "owner.json").write_text(
                json.dumps(
                    {
                        "agent_id": "social-tester",
                        "tenant_id": "other-tenant",
                        "user_id": "other-user",
                        "organization_id": "",
                        "bound_at": 1.0,
                    }
                ),
                encoding="utf-8",
            )
            service._reset_imported_identity(
                profile,
                source_id="social-tester",
                target_id="social-tester-import-0393c687a36d",
            )
            self.assertFalse((channels / "owner.json").exists())

    def test_refresh_keeps_a_binding_that_already_names_the_target(self):
        from xnobrain.repositories.files import FileRepository
        from xnobrain.services.portability import PortabilityService

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            service = PortabilityService(repository, root / "hermes")
            profile = repository.profile_path("receiver")
            profile.mkdir(parents=True)
            channels = profile / ".xnobrain" / "channels"
            channels.mkdir(parents=True)
            binding = {
                "agent_id": "receiver",
                "tenant_id": "tenant",
                "user_id": "user",
                "organization_id": "",
                "bound_at": 1.0,
            }
            (channels / "owner.json").write_text(json.dumps(binding), encoding="utf-8")
            service._reset_imported_identity(
                profile, source_id="social-tester", target_id="receiver"
            )
            self.assertEqual(
                json.loads((channels / "owner.json").read_text(encoding="utf-8")), binding
            )


if __name__ == "__main__":
    unittest.main()
