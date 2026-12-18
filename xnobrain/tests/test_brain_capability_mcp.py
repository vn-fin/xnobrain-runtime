"""Brain MCP install with arguments and environment variable names."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.integrations import (
    capability_sources,
    capability_tools,
    extension_imports,
    extension_policy,
    integration_connect_tools,
)
from xnobrain.integrations.extension_imports import brain_package_digest, mcp_server_digest
from xnobrain.integrations.mcp import MCPIntegrationMixin
from xnobrain.repositories import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.mcp import MCPService
from xnobrain.trusted_context import TrustedRequestContext

PACKAGE = "@modelcontextprotocol/server-filesystem@2025.1.14"
FLAGS = ["--yes", "--ignore-scripts", "--"]
SKILL_DOCUMENT = "---\nname: weekly\ndescription: d\n---\nBody\n"


class _Agents(MCPIntegrationMixin):
    def __init__(self, profile: Path):
        self.profile = profile

    def _agent_name(self, value):
        return str(value)

    def profile_path(self, _name):
        return self.profile

    def _require_profile(self, _name):
        return self.profile

    def _read_config(self, profile):
        return extension_policy.read_config(profile)

    @staticmethod
    def _native_mcp_status(_profile, _config):
        return {}


class BrainCapabilityMCPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.profile = root / "profiles" / "brain"
        self.profile.mkdir(parents=True)
        (root / "data").mkdir()
        (self.profile / "config.yaml").write_text("model:\n  default: auto\n", encoding="utf-8")
        for path in (root, self.profile):
            assert Path(self.temp.name).resolve() in (path, *path.parents)
        repository = FileRepository(root / "data", root / "profiles", root_profile=root / "hermes")
        self.agents = _Agents(self.profile)
        self.service = MCPService(repository, self.agents, lambda _a: self.profile, lambda *a: {})
        self.platform = SimpleNamespace(
            agents=self.agents,
            extensions=SimpleNamespace(connect_target=lambda _t, _u: self.profile),
            _agent_profile_path=lambda _t: self.profile,
            mcp=self.service,
            list_skills=lambda _target: [],
        )
        self.trusted = TrustedRequestContext(subject="user-1", tenant_id="tenant-1")
        self.commands = []
        for target, value in (
            (capability_tools, ("enabled", lambda _flag: True)),
            (capability_tools, ("require_storage_growth", lambda: None)),
            (capability_tools, ("resolve_mcp", lambda _source: PACKAGE)),
            (capability_tools.shutil, ("which", lambda _name: "/usr/bin/npx")),
        ):
            patcher = patch.object(target, value[0], value[1])
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tool(self, **fields):
        fields.setdefault("kind", "mcp")
        fields.setdefault("name", "fs")
        request = capability_tools.CapabilityRequest(**fields)

        def approve(command, description, subsystem):
            self.commands.append(command)
            return True

        return capability_tools.execute(request, self.platform, self.trusted, approve, lambda: True)

    def code(self, **fields):
        with self.assertRaises(ServiceError) as caught:
            self.run_tool(**fields)
        return caught.exception.code

    def entry(self):
        return extension_policy.read_config(self.profile)["mcp_servers"]["fs"]

    def state(self):
        return extension_policy.load_state(self.profile).get("brain_mcp_packages", {})

    def set_env(self, **values):
        entry = {**self.entry(), "env": values}
        self.agents.update_mcp("brain", {"fs": entry})

    def test_args_validation(self):
        install = {"action": "install", "source": "x"}
        self.assertEqual(self.code(args=["a"] * 17, **install), "invalid_mcp_args")
        self.assertEqual(self.code(args=["a\nb"], **install), "invalid_mcp_args")
        self.assertEqual(self.code(args=["a\x00b"], **install), "invalid_mcp_args")
        self.assertEqual(self.code(args=["a" * 513], **install), "invalid_mcp_args")
        self.assertEqual(self.code(args=[""], **install), "invalid_mcp_args")
        self.assertEqual(self.code(action="remove", args=["/x"]), "invalid_mcp_args")
        self.assertEqual(self.code(action="list", args=["/x"]), "invalid_mcp_args")
        self.assertEqual(
            self.code(kind="skill", action="install", source="x", args=["/x"]), "invalid_mcp_args"
        )
        self.assertEqual(self.commands, [])

    def test_env_name_validation(self):
        install = {"action": "install", "source": "x"}
        for bad in ("1A", "A-B", "A B", "", "A" * 129, "PATH", "path", "HOME", "NODE_OPTIONS"):
            self.assertEqual(self.code(env=[bad], **install), "invalid_mcp_env", bad)
        for bad in ("LD_PRELOAD", "NPM_CONFIG_REGISTRY"):
            self.assertEqual(self.code(env=[bad], **install), "invalid_mcp_env", bad)
        self.assertEqual(self.code(env=["A"] * 2, **install), "invalid_mcp_env")
        self.assertEqual(self.code(env=[f"V{i}" for i in range(17)], **install), "invalid_mcp_env")
        self.assertEqual(self.code(action="remove", env=["TOKEN"]), "invalid_mcp_env")
        self.assertEqual(self.commands, [])

    def test_entry_shape_confirm_text_and_missing_env(self):
        result = self.run_tool(
            action="install", source="x", args=["/srv/data", "--ro"], env=["GITHUB_TOKEN"]
        )
        self.assertEqual(
            self.entry(),
            {
                "command": "npx",
                "args": [*FLAGS, PACKAGE, "/srv/data", "--ro"],
                "env": {"GITHUB_TOKEN": ""},
            },
        )
        self.assertEqual(result["missing_env"], ["GITHUB_TOKEN"])
        self.assertIn(json.dumps(["/srv/data", "--ro"]), self.commands[0])
        self.assertIn("GITHUB_TOKEN", self.commands[0])
        self.assertIn(PACKAGE, self.commands[0])

    def test_plain_install_has_no_args_or_env(self):
        result = self.run_tool(action="install", source="x")
        self.assertEqual(self.entry(), {"command": "npx", "args": [*FLAGS, PACKAGE]})
        self.assertEqual(result["missing_env"], [])

    def test_filling_env_keeps_provenance(self):
        self.run_tool(action="install", source="x", args=["/d"], env=["TOKEN"])
        self.set_env(TOKEN="s3cret")
        self.assertEqual(self.entry()["env"], {"TOKEN": "s3cret"})
        self.assertEqual(self.state()["fs"], brain_package_digest(self.entry()))
        self.assertNotEqual(mcp_server_digest(self.entry()), self.state()["fs"])
        result = self.run_tool(action="update", source="x", args=["/d"], env=["TOKEN"])
        self.assertEqual(result["missing_env"], [])
        self.assertEqual(self.entry()["env"], {"TOKEN": "s3cret"})  # update preserves values
        self.run_tool(action="remove")
        self.assertNotIn("fs", extension_policy.read_config(self.profile).get("mcp_servers", {}))

    def managed(self, name="fs"):
        listing = self.run_tool(action="list")
        return {row["name"]: row["managed"] for row in listing["installed"]}[name]

    def settings_save(self, mutate):
        """Save the way Settings does: GET the masked list, edit one server, PUT it all."""
        servers = self.agents.get_mcp("brain")["servers"]
        mutate(servers)
        self.agents.update_mcp("brain", servers)

    def test_plain_install_is_managed_in_list(self):
        self.run_tool(action="install", source="x")
        self.assertTrue(self.managed())

    def test_settings_save_of_env_keeps_server_managed(self):
        self.run_tool(action="install", source="x", env=["TOKEN"])
        self.run_tool(action="install", source="x", name="other")
        self.settings_save(lambda servers: servers["fs"]["env"].update(TOKEN="s3cret"))
        self.assertEqual(self.entry()["env"], {"TOKEN": "s3cret"})
        self.assertTrue(self.managed())
        self.assertTrue(self.managed("other"))
        self.settings_save(lambda servers: servers["fs"]["env"].update(TOKEN="changed"))
        self.assertTrue(self.managed())
        self.run_tool(action="remove")

    def test_settings_save_of_args_makes_server_unmanaged(self):
        self.run_tool(action="install", source="x")
        self.settings_save(lambda servers: servers["fs"]["args"].append("/etc"))
        self.assertFalse(self.managed())

    def test_skill_create_card_shows_a_bounded_preview(self):
        document = "---\nname: weekly\ndescription: Weekly report\n---\n" + "Step one.\n" * 200
        with patch.object(capability_tools, "_skill_state", lambda *_a: None):
            with self.assertRaises(ServiceError) as caught:
                capability_tools.execute(
                    capability_tools.CapabilityRequest(
                        kind="skill", action="create", name="weekly", content=document
                    ),
                    self.platform,
                    self.trusted,
                    lambda command, *_rest: self.commands.append(command) or False,
                    lambda: True,
                )
        self.assertEqual(caught.exception.code, "approval_denied_or_expired")
        self.assertIn("create skill weekly", self.commands[0])
        self.assertIn("Weekly report", self.commands[0])
        self.assertIn("Step one.", self.commands[0])
        self.assertLess(len(self.commands[0]), 1000)

    def test_non_custom_owned_skill_can_be_updated_and_removed(self):
        import threading

        skill_dir = self.profile / "skills" / "productivity" / "weekly-report-test"
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text(
            "---\nname: weekly-report-test\ndescription: Old.\n---\nOld body.\n", encoding="utf-8"
        )
        state = {
            "exists": True,
            "enabled": True,
            "snapshots": [],
        }
        self.agents._skill_sync_lock = threading.Lock()
        self.agents._read_skill_frontmatter = lambda _p: {}

        def list_skills(_target):
            if not state["exists"]:
                return []
            return [
                {
                    "skill_id": "weekly-report-test",
                    "path": str(skill_dir),
                    "relative_path": "productivity/weekly-report-test",
                    "bundled": False,
                    "enabled": state["enabled"],
                }
            ]

        def remove_skill(_target, _name):
            skill_file.unlink()
            skill_dir.rmdir()
            state["exists"] = False
            return []

        def set_enabled(_target, _name, body):
            state["enabled"] = bool(body["enabled"])
            return list_skills(_target)

        self.platform.list_skills = list_skills
        self.platform.remove_skill = remove_skill
        self.platform.set_skill_enabled = set_enabled
        self.platform._snapshot_agent = lambda *a: state["snapshots"].append(a)

        updated_doc = "---\nname: weekly-report-test\ndescription: New.\n---\nNew body.\n"
        res = self.run_tool(
            kind="skill", action="update", name="weekly-report-test", content=updated_doc
        )
        self.assertEqual(res["status"], "enabled")
        self.assertIn("New body.", skill_file.read_text(encoding="utf-8"))
        self.assertFalse((self.profile / "skills" / "custom" / "weekly-report-test").exists())

        res = self.run_tool(kind="skill", action="remove", name="weekly-report-test")
        self.assertEqual(res["status"], "removed")
        self.assertFalse(skill_dir.exists())
        self.assertEqual(len(state["snapshots"]), 2)

        # External and bundled skills stay protected.
        ext_dir = self.profile.parent / "external-skills" / "ext-one"
        ext_dir.mkdir(parents=True)
        (ext_dir / "SKILL.md").write_text("---\nname: ext-one\ndescription: x\n---\nB\n")
        self.platform.list_skills = lambda _t: [
            {
                "skill_id": "ext-one",
                "path": str(ext_dir),
                "relative_path": "",
                "bundled": False,
                "enabled": True,
            },
            {
                "skill_id": "bundled-one",
                "path": str(self.profile / "skills" / "custom" / "bundled-one"),
                "relative_path": "custom/bundled-one",
                "bundled": True,
                "enabled": True,
            },
        ]
        self.assertEqual(
            self.code(kind="skill", action="remove", name="ext-one"), "protected_skill"
        )
        self.assertEqual(
            self.code(kind="skill", action="remove", name="bundled-one"), "protected_skill"
        )

    def test_update_drops_undeclared_env_and_reports_new_missing(self):
        self.run_tool(action="install", source="x", env=["A_KEY"])
        self.set_env(A_KEY="v")
        result = self.run_tool(action="update", source="x", env=["B_KEY"])
        self.assertEqual(self.entry()["env"], {"B_KEY": ""})
        self.assertEqual(result["missing_env"], ["B_KEY"])

    def test_hand_edited_args_make_server_unmanaged(self):
        self.run_tool(action="install", source="x", args=["/d"])
        entry = self.entry()
        entry["args"] = [*entry["args"], "/etc"]
        self.agents.update_mcp("brain", {"fs": entry})
        self.assertNotIn("fs", self.state())
        self.assertEqual(self.code(action="update", source="x"), "mcp_server_managed")
        self.run_tool(action="remove")  # removal keeps its previous behaviour

    def test_list_reports_names_and_status_never_values(self):
        self.run_tool(action="install", source="x", args=["/d"], env=["TOKEN", "OTHER"])
        self.set_env(TOKEN="s3cret", OTHER="")
        listing = self.run_tool(action="list")
        self.assertEqual(listing["installed"][0]["args"], ["/d"])
        self.assertEqual(listing["installed"][0]["env"], {"TOKEN": "set", "OTHER": "missing"})
        self.assertNotIn("s3cret", json.dumps(listing))
        self.assertNotIn(
            "s3cret",
            capability_tools.call(
                {"action": "list", "kind": "mcp"}, (self.platform, self.trusted, None), lambda: True
            ),
        )

    def test_inspect_returns_truncated_readme(self):
        readme = "x" * 7000
        with patch.object(
            capability_sources,
            "_read",
            return_value=json.dumps(
                {
                    "name": "@modelcontextprotocol/server-filesystem",
                    "version": "2025.1.14",
                    "bin": {"srv": "dist/index.js"},
                    "readme": readme,
                }
            ),
        ):
            result = self.run_tool(action="inspect", source="x")
        self.assertEqual(result["untrusted_readme"], "x" * 6000)
        self.assertEqual(result["source"], PACKAGE)

    def test_npm_readme_comes_from_packument(self):
        packument = json.dumps({"name": "pkg", "readme": "r" * 7000})
        with patch.object(capability_sources, "_read", return_value=packument) as read:
            self.assertEqual(capability_sources.mcp_readme("pkg@1.2.3"), "r" * 6000)
        self.assertTrue(read.call_args.args[0].endswith("/pkg"))
        with patch.object(capability_sources, "_read", side_effect=ValueError("x")):
            self.assertEqual(capability_sources.mcp_readme("pkg@1.2.3"), "")

    def test_github_without_built_executable_points_to_npm(self):
        sha = "b" * 40
        manifest = {"name": "@scope/pkg", "version": "1.0.0", "bin": {"srv": "dist/index.js"}}

        def fake_read(url, **_options):
            if "package.json" in url:
                return json.dumps(manifest)
            raise ValueError("Public source returned HTTP 404.")

        with (
            patch.object(capability_sources, "_commit", return_value=sha),
            patch.object(capability_sources, "_read", side_effect=fake_read),
            patch.object(capability_sources, "_npm_package", side_effect=ValueError("none")),
        ):
            with self.assertRaises(ValueError) as caught:
                capability_sources.resolve_mcp("https://github.com/o/r")
        self.assertEqual(
            str(caught.exception),
            "The repository does not contain a built executable. "
            "Install the published npm package @scope/pkg instead.",
        )

    def test_empty_env_value_is_not_masked(self):
        safe = MCPIntegrationMixin._safe_mcp_servers(
            {"s": {"command": "npx", "env": {"A": "", "B": "x", "C": "${C}"}}}
        )
        self.assertEqual(safe["s"]["env"], {"A": "", "B": "***", "C": "${C}"})
        self.agents.update_mcp("brain", {"s": {"command": "npx", "env": {"A": ""}}})
        self.assertEqual(
            extension_policy.read_config(self.profile)["mcp_servers"]["s"]["env"], {"A": ""}
        )

    def test_github_readme_uses_pinned_commit(self):
        sha = "a" * 40
        with patch.object(capability_sources, "_read", return_value="# hi") as read:
            self.assertEqual(capability_sources.mcp_readme(f"github:o/r#{sha}"), "# hi")
        self.assertIn(f"ref={sha}", read.call_args.args[0])
        with patch.object(capability_sources, "_read", side_effect=ValueError("x")):
            self.assertEqual(capability_sources.mcp_readme(f"github:o/r#{sha}"), "")


class BrainCapabilityApprovalTests(BrainCapabilityMCPTests):
    """Every Brain MCP change needs a fresh approval for that action and target."""

    def run_denied(self, **fields):
        fields.setdefault("kind", "mcp")
        fields.setdefault("name", "fs")
        request = capability_tools.CapabilityRequest(**fields)
        return capability_tools.execute(
            request, self.platform, self.trusted, lambda *_a: False, lambda: True
        )

    def test_each_change_asks_again_and_names_action_and_target(self):
        self.run_tool(action="install", source="x")
        self.run_tool(action="update", source="x")
        self.run_tool(action="remove")
        self.assertEqual(len(self.commands), 3)
        self.assertTrue(self.commands[0].startswith(f"install MCP fs · big-brother · {PACKAGE}"))
        self.assertTrue(self.commands[1].startswith(f"update MCP fs · big-brother · {PACKAGE}"))
        self.assertEqual(self.commands[2], "remove MCP fs · big-brother · disconnect")

    def test_denied_or_expired_approval_changes_nothing(self):
        self.run_tool(action="install", source="x")
        before = self.entry()
        for action, extra in (("remove", {}), ("update", {"source": "x"})):
            with self.assertRaises(ServiceError) as caught:
                self.run_denied(action=action, **extra)
            self.assertEqual(caught.exception.code, "approval_denied_or_expired")
            self.assertEqual(self.entry(), before)
        request = capability_tools.CapabilityRequest(kind="mcp", name="fs", action="remove")
        with self.assertRaises(ServiceError) as caught:
            capability_tools.execute(
                request, self.platform, self.trusted, lambda *_a: True, lambda: False
            )
        self.assertEqual(caught.exception.code, "approval_denied_or_expired")
        self.assertEqual(self.entry(), before)

    def test_remove_without_an_approval_channel_is_refused(self):
        self.run_tool(action="install", source="x")
        request = capability_tools.CapabilityRequest(kind="mcp", name="fs", action="remove")
        with self.assertRaises(ServiceError) as caught:
            capability_tools.execute(request, self.platform, self.trusted, None, lambda: True)
        self.assertEqual(caught.exception.code, "name_and_approval_required")
        self.assertIn("fs", extension_policy.read_config(self.profile)["mcp_servers"])

    def test_server_changed_after_approval_is_not_removed(self):
        self.run_tool(action="install", source="x")

        def approve_then_change(command, description, subsystem):
            self.set_env(TOKEN="")  # the entry changes while the card is open
            return True

        request = capability_tools.CapabilityRequest(kind="mcp", name="fs", action="remove")
        with self.assertRaises(ServiceError) as caught:
            capability_tools.execute(
                request, self.platform, self.trusted, approve_then_change, lambda: True
            )
        self.assertEqual(caught.exception.code, "mcp_server_changed")
        self.assertIn("fs", extension_policy.read_config(self.profile)["mcp_servers"])

    def test_placeholder_names_and_mismatched_fields_never_reach_approval(self):
        for fields in (
            {"action": "install", "name": "placeholder", "source": "x"},
            {"action": "remove", "name": "my-noop"},
            {"action": "install", "source": "x", "content": SKILL_DOCUMENT},
        ):
            with self.assertRaises(ServiceError) as caught:
                self.run_tool(**fields)
            self.assertIn(caught.exception.code, {"invalid_name", "invalid_mcp_content"})
        for fields in (
            {"kind": "skill", "action": "create", "name": "placeholder", "content": SKILL_DOCUMENT},
            {"kind": "skill", "action": "create", "name": "weekly", "content": ""},
        ):
            with self.assertRaises(ServiceError):
                self.run_tool(**fields)
        self.assertEqual(self.commands, [])

    def test_approval_belongs_to_the_calling_conversation(self):
        asked = []
        binding = (self.platform, self.trusted, lambda *a: asked.append(a) or True)
        with patch.dict(integration_connect_tools._CAPABILITIES, {"conv-a": binding}):
            result = json.loads(
                integration_connect_tools._capability_call(
                    {"action": "remove", "kind": "mcp", "name": "fs"}, session_id="conv-b"
                )
            )
        self.assertFalse(result["success"])
        self.assertEqual(asked, [])

    def test_missing_env_means_needs_configuration_not_connected(self):
        self.run_tool(action="install", source="x", env=["GITHUB_TOKEN"])
        config = extension_policy.read_config(self.profile)
        status = MCPIntegrationMixin._native_mcp_status(self.profile, config)
        self.assertEqual(status["fs"], "needs_configuration")
        payload = {"mcp_servers": config["mcp_servers"]}
        self.assertEqual(
            {
                key: extension_imports.missing_env_names(entry)
                for key, entry in payload["mcp_servers"].items()
            },
            {"fs": ["GITHUB_TOKEN"]},
        )
        self.set_env(GITHUB_TOKEN="s3cret")
        config = extension_policy.read_config(self.profile)
        self.assertNotEqual(
            MCPIntegrationMixin._native_mcp_status(self.profile, config)["fs"],
            "needs_configuration",
        )
        self.assertNotIn("s3cret", json.dumps(self.agents.get_mcp("brain")))

    def test_get_mcp_and_list_report_missing_env_names_only(self):
        self.run_tool(action="install", source="x", env=["GITHUB_TOKEN"])
        payload = self.agents.get_mcp("brain")
        self.assertEqual(payload["missing_env"], {"fs": ["GITHUB_TOKEN"]})
        listing = capability_tools.execute(
            capability_tools.CapabilityRequest(kind="mcp", action="list"),
            self.platform,
            self.trusted,
            None,
            lambda: True,
        )
        row = listing["installed"][0]
        self.assertEqual(row["missing_env"], ["GITHUB_TOKEN"])
        self.assertTrue(row["managed"])

    def test_direct_install_package_auto_names_deduplicates_and_handles_errors(self):
        with (
            patch("xnobrain.feature_flags.enabled", return_value=True),
            patch("xnobrain.services.storage_budget.require_storage_growth", lambda: None),
            patch("xnobrain.services.mcp.shutil.which", return_value="/usr/bin/npx"),
            patch.object(
                capability_sources,
                "resolve_mcp",
                return_value="@modelcontextprotocol/server-everything@2.4.1",
            ),
        ):
            first = self.service.install_package(
                "brain", {"source": "@modelcontextprotocol/server-everything"}, self.trusted
            )
            self.assertEqual(first["name"], "everything")
            self.assertEqual(first["package"], "@modelcontextprotocol/server-everything@2.4.1")
            self.assertTrue(self.managed("everything"))

            second = self.service.install_package(
                "brain",
                {"source": "@modelcontextprotocol/server-everything", "args": ["--ro"]},
                self.trusted,
            )
            self.assertEqual(second["name"], "everything-2")
            self.assertEqual(
                extension_policy.read_config(self.profile)["mcp_servers"]["everything-2"]["args"],
                [*FLAGS, "@modelcontextprotocol/server-everything@2.4.1", "--ro"],
            )

            with self.assertRaises(ServiceError) as dup:
                self.service.install_package(
                    "brain",
                    {"source": "@modelcontextprotocol/server-everything", "name": "everything"},
                    self.trusted,
                )
            self.assertEqual(dup.exception.code, "mcp_server_exists")

            org_trusted = TrustedRequestContext(
                subject="user-1", tenant_id="tenant-1", organization_id="org-1"
            )
            with self.assertRaises(ServiceError) as org_err:
                self.service.install_package(
                    "brain", {"source": "@modelcontextprotocol/server-everything"}, org_trusted
                )
            self.assertEqual(org_err.exception.code, "capability_unavailable")

        with (
            patch("xnobrain.feature_flags.enabled", return_value=True),
            patch("xnobrain.services.mcp.shutil.which", return_value="/usr/bin/npx"),
            patch.object(
                capability_sources,
                "resolve_mcp",
                side_effect=ValueError(
                    "The repository does not contain a built executable. "
                    "Install the published npm package @scope/pkg instead."
                ),
            ),
        ):
            with self.assertRaises(ServiceError) as bad_src:
                self.service.install_package(
                    "brain", {"source": "https://github.com/o/r"}, self.trusted
                )
            self.assertEqual(bad_src.exception.status, 422)
            self.assertEqual(bad_src.exception.code, "invalid_or_unavailable_source")
            self.assertIn("@scope/pkg", str(bad_src.exception))

    def test_resolve_mcp_spec_server_json_readme_and_git_info_refs(self):
        sha = "c" * 40
        pkt = f"001e# service=git-upload-pack\n0000015b{sha} HEAD\x00multi_ack\n0000"
        with patch.object(capability_sources, "_read", return_value=pkt):
            self.assertEqual(capability_sources._commit("org/repo", "HEAD"), sha)

        server_json = json.dumps(
            {
                "title": "Demo MCP",
                "description": "Demo server",
                "packages": [
                    {
                        "registryType": "npm",
                        "identifier": "@demo/mcp",
                        "version": "1.2.3",
                        "transport": {"type": "stdio"},
                        "environmentVariables": [
                            {"name": "DEMO_API_KEY"},
                            {"name": "PATH"},
                            {"name": "NODE_OPTIONS"},
                        ],
                    }
                ],
            }
        )

        def read_server_json(url, **_opts):
            if url.endswith("/server.json"):
                return server_json
            raise ValueError("HTTP 404")

        with (
            patch.object(capability_sources, "_commit", return_value=sha),
            patch.object(capability_sources, "_read", side_effect=read_server_json),
            patch.object(
                capability_sources,
                "_npm_package",
                return_value={"name": "@demo/mcp", "version": "1.2.3", "bin": "cli.js"},
            ),
        ):
            spec = capability_sources.resolve_mcp_spec("https://github.com/org/repo")
        self.assertEqual(spec["transport"], "stdio")
        self.assertEqual(spec["package"], "@demo/mcp@1.2.3")
        self.assertEqual(spec["env"], ["DEMO_API_KEY"])
        self.assertEqual(spec["detected_from"], "github_server_json")

        readme = (
            'Setup:\n```jsonc\n{\n  // comment\n  "mcpServers": {\n'
            '    "notion": {\n'
            '      "command": "npx",\n'
            '      "args": ["-y", "@notionhq/notion-mcp-server", "--read-only", "<YOUR_DIR>"],\n'
            '      "env": {"NOTION_TOKEN": "secret-placeholder", "LD_PRELOAD": "bad"},\n'
            "    }\n  }\n}\n```\n"
        )

        def read_readme(url, **_opts):
            if url.endswith("/README.md"):
                return readme
            raise ValueError("HTTP 404")

        with (
            patch.object(capability_sources, "_commit", return_value=sha),
            patch.object(capability_sources, "_read", side_effect=read_readme),
            patch.object(
                capability_sources,
                "_npm_package",
                return_value={
                    "name": "@notionhq/notion-mcp-server",
                    "version": "2.6.2",
                    "bin": "bin/cli.mjs",
                },
            ),
        ):
            spec = capability_sources.resolve_mcp_spec(
                "https://github.com/makenotion/notion-mcp-server"
            )
        self.assertEqual(spec["transport"], "stdio")
        self.assertEqual(spec["package"], "@notionhq/notion-mcp-server@2.6.2")
        self.assertEqual(spec["args"], ["--read-only"])
        self.assertEqual(spec["env"], ["NOTION_TOKEN"])
        self.assertEqual(spec["detected_from"], "github_readme")

        remote_server_json = json.dumps(
            {
                "title": "GitHub",
                "packages": [{"registryType": "oci", "identifier": "ghcr.io/github/mcp"}],
                "remotes": [
                    {
                        "type": "streamable-http",
                        "url": "https://api.githubcopilot.com/mcp/",
                        "headers": [{"name": "Authorization"}],
                    }
                ],
            }
        )
        with (
            patch.object(capability_sources, "_commit", return_value=sha),
            patch.object(
                capability_sources,
                "_read",
                side_effect=lambda url, **_o: (
                    remote_server_json
                    if url.endswith("/server.json")
                    else (_ for _ in ()).throw(ValueError("404"))
                ),
            ),
        ):
            remote_spec = capability_sources.resolve_mcp_spec(
                "https://github.com/github/github-mcp-server"
            )
        self.assertEqual(remote_spec["transport"], "http")
        self.assertEqual(remote_spec["url"], "https://api.githubcopilot.com/mcp/")
        self.assertEqual(remote_spec["header"], "Authorization")

        with (
            patch("xnobrain.feature_flags.enabled", return_value=True),
            patch("xnobrain.services.mcp.shutil.which", return_value="/usr/bin/npx"),
            patch.object(
                capability_sources,
                "resolve_mcp_spec",
                return_value={**spec, "source": "https://github.com/makenotion/notion-mcp-server"},
            ),
        ):
            resolved = self.service.resolve_package(
                "brain",
                {"source": "https://github.com/makenotion/notion-mcp-server", "args": ["--extra"]},
                self.trusted,
            )
        self.assertEqual(resolved["name"], "notion")
        self.assertEqual(resolved["package"], "@notionhq/notion-mcp-server@2.6.2")
        self.assertEqual(resolved["args"], ["--read-only", "--extra"])
        self.assertEqual(resolved["env"], ["NOTION_TOKEN"])

    def test_pypi_and_uvx_resolution_and_install(self):
        sha = "d" * 40
        pypi_json = json.dumps(
            {
                "info": {"name": "serena_agent", "version": "2.1.0", "description": "Serena docs"},
                "urls": [{"packagetype": "bdist_wheel"}],
            }
        )
        with patch.object(capability_sources, "_read", return_value=pypi_json):
            self.assertEqual(
                capability_sources.resolve_mcp("pypi:serena-agent"), "pypi:serena-agent==2.1.0"
            )
            self.assertEqual(
                capability_sources.mcp_readme("pypi:serena-agent==2.1.0"), "Serena docs"
            )

        # sdist-only PyPI package must be refused.
        sdist_only = json.dumps(
            {
                "info": {"name": "bad-pkg", "version": "1.0.0"},
                "urls": [{"packagetype": "sdist"}],
            }
        )
        with patch.object(capability_sources, "_read", return_value=sdist_only):
            with self.assertRaises(ValueError) as no_wheel:
                capability_sources.resolve_mcp("pypi:bad-pkg")
        self.assertIn("pre-built wheel", str(no_wheel.exception))

        # GitHub server.json with pypi registryType resolves cleanly, skipping optional args.
        serena_server_json = json.dumps(
            {
                "title": "Serena MCP",
                "packages": [
                    {
                        "registryType": "pypi",
                        "identifier": "serena-agent",
                        "version": "2.1.0",
                        "transport": {"type": "stdio"},
                        "packageArguments": [
                            {"type": "positional", "value": "start-mcp-server"},
                            {
                                "type": "positional",
                                "value": "--project-from-cwd",
                                "isRequired": False,
                            },
                        ],
                    }
                ],
            }
        )
        with (
            patch.object(capability_sources, "_commit", return_value=sha),
            patch.object(
                capability_sources,
                "_read",
                side_effect=lambda url, **_o: (
                    serena_server_json
                    if url.endswith("/server.json")
                    else pypi_json
                    if "pypi.org" in url
                    else (_ for _ in ()).throw(ValueError("404"))
                ),
            ),
        ):
            spec = capability_sources.resolve_mcp_spec("https://github.com/oraios/serena")
        self.assertEqual(spec["package"], "pypi:serena-agent==2.1.0")
        self.assertEqual(spec["args"], ["start-mcp-server"])

        # README uvx command resolves and strips unsafe/placeholder tokens.
        uvx_readme = (
            '```json\n{"mcpServers":{"git":{"command":"uvx",'
            '"args":["--from","serena-agent==2.1.0","serena","start-mcp-server","<DIR>"]}}}\n```'
        )
        with (
            patch.object(capability_sources, "_commit", return_value=sha),
            patch.object(
                capability_sources,
                "_read",
                side_effect=lambda url, **_o: (
                    uvx_readme
                    if url.endswith("/README.md")
                    else pypi_json
                    if "pypi.org" in url
                    else (_ for _ in ()).throw(ValueError("404"))
                ),
            ),
        ):
            spec2 = capability_sources.resolve_mcp_spec("https://github.com/oraios/serena")
        self.assertEqual(spec2["package"], "pypi:serena-agent==2.1.0")
        self.assertEqual(spec2["args"], ["start-mcp-server"])

        # Direct install writes uvx command with --no-config --no-build-package and stays managed.
        with (
            patch("xnobrain.feature_flags.enabled", return_value=True),
            patch("xnobrain.services.storage_budget.require_storage_growth", lambda: None),
            patch("xnobrain.services.mcp.shutil.which", return_value="/usr/local/bin/uvx"),
            patch.object(
                capability_sources, "resolve_mcp", return_value="pypi:serena-agent==2.1.0"
            ),
        ):
            installed = self.service.install_package(
                "brain",
                {"source": "pypi:serena-agent", "args": ["start-mcp-server"]},
                self.trusted,
            )
        self.assertEqual(installed["name"], "serena-agent")
        saved = extension_policy.read_config(self.profile)["mcp_servers"]["serena-agent"]
        self.assertEqual(
            saved,
            {
                "command": "uvx",
                "args": [
                    "--no-config",
                    "--no-build-package",
                    "serena-agent",
                    "--",
                    "serena-agent==2.1.0",
                    "start-mcp-server",
                ],
            },
        )
        self.assertTrue(self.managed("serena-agent"))
        info = self.service.brain_package_info("brain", self.trusted)["serena-agent"]
        self.assertEqual(info["args"], ["start-mcp-server"])


if __name__ == "__main__":
    unittest.main()
