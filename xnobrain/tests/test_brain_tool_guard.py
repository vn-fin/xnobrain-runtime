"""Brain cannot change skills, configuration or MCP servers without approval."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.integrations import brain_skill_approval as approval
from xnobrain.integrations import brain_tool_guard as guard

SKILL_TEXT = "---\nname: weekly\ndescription: d\n---\nBody\n"


class ToolGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.profile = root / "profile"
        self.workspace = root / "workspace"
        (self.profile / "skills" / "custom" / "x").mkdir(parents=True)
        (self.profile / "skills" / "custom" / "x" / "SKILL.md").write_text(SKILL_TEXT)
        (self.profile / "config.yaml").write_text("mcp_servers: {}\n")
        self.workspace.mkdir()
        self.cwd = self.workspace
        for target, value in (
            (guard, ("_task_cwd", lambda _task: self.cwd)),
            (guard, ("_root_profile", lambda: self.profile)),
        ):
            patcher = patch.object(target, value[0], value[1])
            patcher.start()
            self.addCleanup(patcher.stop)

    def denied(self, name, **args):
        return guard.check_call(name, args, "task", self.profile) == guard.MESSAGE

    def test_file_tools_refuse_protected_paths(self):
        skill = self.profile / "skills" / "custom" / "x" / "SKILL.md"
        self.assertTrue(self.denied("write_file", path=str(skill), content="x"))
        self.assertTrue(self.denied("write_file", path=str(self.profile / "config.yaml")))
        self.assertTrue(self.denied("write_file", path=str(self.profile / "mcp.json")))
        self.assertTrue(self.denied("write_file", path=str(self.profile / "skills" / "new" / "a")))
        self.assertTrue(self.denied("patch", mode="replace", path=str(skill), old_string="a"))
        self.assertTrue(
            self.denied(
                "patch",
                mode="patch",
                patch="*** Begin Patch\n*** Delete File: " + str(skill) + "\n*** End Patch",
            )
        )
        self.assertTrue(
            self.denied(
                "patch",
                mode="patch",
                patch="*** Begin Patch\n*** Move File: a.md -> "
                + str(self.profile / "config.yaml")
                + "\n*** End Patch",
            )
        )

    def test_relative_paths_and_symlinks_resolve_before_checking(self):
        self.cwd = self.profile
        self.assertTrue(self.denied("write_file", path="skills/custom/x/SKILL.md"))
        self.assertTrue(self.denied("write_file", path="./config.yaml"))
        self.assertTrue(self.denied("write_file", path="../profile/config.yaml"))
        self.cwd = self.workspace
        link = self.workspace / "link"
        link.symlink_to(self.profile / "skills")
        self.assertTrue(self.denied("write_file", path="link/custom/x/SKILL.md"))

    def test_ordinary_files_stay_writable(self):
        self.assertFalse(self.denied("write_file", path="notes.md", content="x"))
        self.assertFalse(self.denied("write_file", path=str(self.workspace / "skills" / "a.md")))
        self.assertFalse(self.denied("write_file", path=str(self.workspace / "config.yaml")))
        self.assertFalse(self.denied("patch", mode="replace", path="notes.md", old_string="a"))
        self.assertFalse(self.denied("read_file", path=str(self.profile / "config.yaml")))

    def test_terminal_refuses_skill_and_config_changes(self):
        skill_dir = self.profile / "skills" / "custom" / "x"
        for command in (
            f"rm -rf {skill_dir}",
            f"mv {skill_dir}/SKILL.md {skill_dir}/SKILL.md.disabled",
            f"cd {self.profile} && rm -rf skills/custom/x",
            f"cd {skill_dir} && mv SKILL.md SKILL.md.disabled",
            f"sed -i 's/a/b/' {self.profile}/config.yaml",
            "sed -i 's/a/b/' $HERMES_HOME/config.yaml",
            "echo x > ${HERMES_HOME}/skills/custom/y/SKILL.md",
            f"rm -rf {self.profile}/sk*",
            f"python3 -c \"open('{self.profile}/config.yaml','w').write('')\"",
            "hermes config set skills.disabled []",
            "hermes -p brain skills uninstall brand-guidelines",
            "agent mcp remove memory",
            "rm -rf ~/.hermes/skills/brain",
            f"cat {self.profile}",
        ):
            with self.subTest(command=command):
                self.assertTrue(self.denied("terminal", command=command))

    def test_terminal_uses_workdir_and_leaves_normal_work_alone(self):
        self.assertTrue(
            self.denied("terminal", command="mv SKILL.md off", workdir=str(self.profile / "skills"))
        )
        for command in (
            "ls -la",
            "cat config.yaml",
            "rm -rf build && mkdir skills",
            "hermes --version",
            "hermes config show",
            f"cp notes.md {self.workspace}/copy.md",
            "grep -rn mcp_servers src",
        ):
            with self.subTest(command=command):
                self.assertFalse(self.denied("terminal", command=command))

    def test_execute_code_refuses_protected_paths(self):
        code = f"open('{self.profile}/config.yaml', 'w').write('')"
        self.assertTrue(self.denied("execute_code", code=code))
        home = "import os\np = os.path.join(os.environ['HERMES_HOME'], 'skills')"
        self.assertTrue(self.denied("execute_code", code=home))
        self.assertTrue(
            self.denied(
                "execute_code",
                code="import subprocess\nsubprocess.run('hermes skills rm x'.split())",
            )
        )
        self.assertFalse(self.denied("execute_code", code="print(1 + 1)"))

    def test_installed_tools_refuse_before_the_native_handler_runs(self):
        from tools.registry import registry

        calls = []

        def native(args, **kwargs):
            calls.append(args)
            return json.dumps({"ok": True})

        from hermes_constants import hermes_home_key

        scope = hermes_home_key(self.profile)
        self.addCleanup(registry._scoped_tools.pop, scope, None)
        for name in guard.GUARDED_TOOLS:
            registry.register(
                name=name,
                toolset="file" if name in {"write_file", "patch"} else name,
                schema={"name": name, "parameters": {"type": "object", "properties": {}}},
                handler=native,
                scope=scope,
                override=True,
            )
        guard.install(self.profile)  # wraps the entries found in this profile's scope
        entry = registry.get_entry("write_file", scope=scope)
        self.assertTrue(entry.handler._xnobrain_brain_guard)
        blocked = json.loads(
            registry.dispatch(
                "write_file",
                {"path": str(self.profile / "config.yaml"), "content": "x"},
                scope=scope,
                task_id="task",
            )
        )
        self.assertEqual(blocked["error"], guard.MESSAGE)
        self.assertEqual(calls, [])
        allowed = json.loads(
            registry.dispatch(
                "write_file",
                {"path": str(self.workspace / "a.md"), "content": "x"},
                scope=scope,
                task_id="task",
            )
        )
        self.assertEqual(allowed, {"ok": True})
        self.assertEqual(len(calls), 1)


class SkillApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.profile = Path(self.temp.name).resolve()
        self.native_calls = []

        def native(args, **kwargs):
            self.native_calls.append(args)
            return json.dumps({"success": True})

        from contextvars import ContextVar

        from tools import registry as registry_module

        self.registry = registry_module.registry
        # Never import the real skill manager: importing it registers a tool in the
        # shared registry, which other test modules expect to find empty.
        fake_module = SimpleNamespace(_skill_gate_bypass=ContextVar("bypass", default=False))
        sys_modules = patch.dict(sys.modules, {"tools.skill_manager_tool": fake_module})
        sys_modules.start()
        self.addCleanup(sys_modules.stop)
        for patcher in (
            patch.object(
                self.registry,
                "snapshot_registration",
                return_value=SimpleNamespace(handler=native),
            ),
            patch("hermes_constants.get_hermes_home", return_value=self.profile),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.asked = []

    def approver(self, answer):
        def approve(command, description, subsystem):
            self.asked.append((command, subsystem))
            return answer

        return approve

    def call(self, args, session="conv-1"):
        return json.loads(approval._manage_skill(args, session_id=session))

    def test_placeholder_probe_never_raises_an_approval(self):
        with approval.bind_approval("conv-1", self.approver(True)):
            for args in (
                {"action": "create", "name": "placeholder"},
                {"action": "create", "name": "placeholder", "content": SKILL_TEXT},
                {"action": "create", "name": "_noop_placeholder"},
                {"action": "create", "name": "weekly"},
                {"action": "create", "name": "weekly", "content": "no frontmatter"},
                {"action": "patch", "name": "weekly", "old_string": "a"},
                {"action": "write_file", "name": "weekly", "file_path": "references/a.md"},
                {"action": "explode", "name": "weekly"},
            ):
                with self.subTest(args=args):
                    self.assertFalse(self.call(args).get("success"))
        self.assertEqual(self.asked, [])
        self.assertEqual(self.native_calls, [])

    def test_approval_is_bound_to_the_conversation(self):
        long_body = "Step one. " * 200
        long_skill = f"---\nname: weekly\ndescription: Short summary.\n---\n{long_body}\n"
        args = {"action": "create", "name": "weekly", "content": long_skill}
        self.assertIn("unavailable", self.call(args)["error"])
        with approval.bind_approval("conv-1", self.approver(True)):
            self.assertIn("unavailable", self.call(args, session="conv-2")["error"])
            self.assertEqual(self.asked, [])
            self.assertTrue(self.call(args)["success"])
        self.assertEqual(len(self.asked), 1)
        command, subsystem = self.asked[0]
        self.assertEqual(subsystem, "skills")
        parsed = json.loads(command)
        self.assertEqual(parsed["name"], "weekly")
        self.assertEqual(parsed["description"], "Short summary.")
        self.assertIn("Step one.", parsed["preview"])
        self.assertLessEqual(len(parsed["preview"]), 600)
        self.assertIn("unavailable", self.call(args)["error"])  # binding ended with the run

    def test_background_review_never_hijacks_interactive_approval(self):
        fake_prov = SimpleNamespace(is_background_review=lambda: True)
        args = {"action": "patch", "name": "skill-authoring", "old_string": "a", "new_string": "b"}
        with (
            patch.dict(sys.modules, {"tools.skill_provenance": fake_prov}),
            approval.bind_approval("conv-1", self.approver(True)),
        ):
            res = self.call(args)
        self.assertFalse(res["success"])
        self.assertIn("Background", res["error"])
        self.assertEqual(self.asked, [])
        self.assertEqual(self.native_calls, [])

    def test_prevalidation_rejects_invalid_frontmatter_before_approval(self):
        fake_sm = sys.modules["tools.skill_manager_tool"]
        fake_sm._validate_frontmatter = lambda _c, new_skill=False: (
            "Description exceeds 60-char budget" if new_skill else None
        )
        args = {"action": "create", "name": "weekly", "content": SKILL_TEXT}
        with approval.bind_approval("conv-1", self.approver(True)):
            res = self.call(args)
        self.assertFalse(res["success"])
        self.assertIn("60-char", res["error"])
        self.assertEqual(self.asked, [])
        self.assertEqual(self.native_calls, [])

    def test_approved_create_and_delete_clear_skills_disabled(self):
        import yaml

        cfg_path = self.profile / "config.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "skills": {"disabled": ["weekly", "keep-off"]},
                    "mcp_servers": {"deepwiki": {"url": "https://mcp.deepwiki.com/mcp"}},
                }
            ),
            encoding="utf-8",
        )
        with approval.bind_approval("conv-1", self.approver(True)):
            self.assertTrue(
                self.call({"action": "create", "name": "weekly", "content": SKILL_TEXT})["success"]
            )
        after_create = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(after_create["skills"]["disabled"], ["keep-off"])
        self.assertIn("deepwiki", after_create["mcp_servers"])

        cfg_path.write_text(
            yaml.safe_dump({"skills": {"disabled": ["weekly", "keep-off"]}}), encoding="utf-8"
        )
        with (
            approval.bind_approval("conv-1", self.approver(True)),
            patch("xnobrain.integrations.default_skills.bundled_skill_ids", return_value=set()),
        ):
            self.assertTrue(self.call({"action": "delete", "name": "weekly"})["success"])
        after_delete = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(after_delete["skills"]["disabled"], ["keep-off"])

    def test_denied_write_does_not_run(self):
        args = {"action": "create", "name": "weekly", "content": SKILL_TEXT}
        with approval.bind_approval("conv-1", self.approver(False)):
            self.assertIn("not approved", self.call(args)["error"])
        self.assertEqual(self.native_calls, [])

    def test_system_skills_cannot_be_deleted(self):
        with (
            approval.bind_approval("conv-1", self.approver(True)),
            patch(
                "xnobrain.integrations.default_skills.bundled_skill_ids",
                return_value={"pdf", "agent-maker"},
            ),
        ):
            for name in ("brain-control", "brain-integrations", "runtime-skill", "pdf"):
                with self.subTest(name=name):
                    self.assertIn(
                        "Protected", self.call({"action": "delete", "name": name})["error"]
                    )
            self.assertTrue(self.call({"action": "delete", "name": "mine"})["success"])
        self.assertEqual(len(self.asked), 1)

    def test_is_system_skill(self):
        with patch("xnobrain.integrations.default_skills.bundled_skill_ids", return_value={"pdf"}):
            self.assertTrue(approval.is_system_skill("pdf", self.profile))
            self.assertTrue(approval.is_system_skill("brain-integrations", self.profile))
            self.assertTrue(approval.is_system_skill("anything", self.profile, "brain/anything"))
            self.assertFalse(approval.is_system_skill("mine", self.profile))


class RunModeTests(unittest.TestCase):
    def test_brain_chat_is_never_demoted_by_the_word_guess(self):
        from xnobrain.defaults import BRAIN_AGENT_ID
        from xnobrain.services.conversation_runs import ConversationRunService

        mode = ConversationRunService._mode
        message = {"message": "Tạo skill weekly-report-test viết báo cáo"}
        self.assertEqual(mode(message, BRAIN_AGENT_ID), "interactive")
        self.assertEqual(mode({"run_mode": "auto", **message}, BRAIN_AGENT_ID), "interactive")
        # An explicit background request stays background, and so keeps no approver.
        self.assertEqual(mode({"run_mode": "background", **message}, BRAIN_AGENT_ID), "background")
        # Other agents keep the existing guess.
        self.assertEqual(mode(message, "other"), "background")
        self.assertEqual(mode({"message": "hello"}, "other"), "interactive")

    def test_disable_new_skills_keeps_explicitly_approved_skills_enabled(self):
        import yaml

        from xnobrain.integrations.agent_skills import AgentSkillsMixin

        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "big-brother"
            (profile / "skills" / "custom" / "approved-one").mkdir(parents=True)
            (profile / "skills" / "custom" / "approved-one" / "SKILL.md").write_text(
                "---\nname: approved-one\ndescription: ok.\n---\nBody\n", encoding="utf-8"
            )
            (profile / "skills" / "custom" / "unapproved-one").mkdir(parents=True)
            (profile / "skills" / "custom" / "unapproved-one" / "SKILL.md").write_text(
                "---\nname: unapproved-one\ndescription: ok.\n---\nBody\n", encoding="utf-8"
            )
            (profile / "config.yaml").write_text("skills:\n  disabled: []\n", encoding="utf-8")

            class _Mixin(AgentSkillsMixin):
                root_profile = profile

                @staticmethod
                def _skill_id(value):
                    return str(value).strip()

                @staticmethod
                def _read_skill_frontmatter(path):
                    return approval._frontmatter(path)

                @staticmethod
                def _get_nested(cfg, keys, default=None):
                    cur = cfg
                    for k in keys:
                        if not isinstance(cur, dict) or k not in cur:
                            return default
                        cur = cur[k]
                    return cur

            disabled = _Mixin()._disable_new_skills(profile, {"approved-one"})
            self.assertEqual(disabled, {"unapproved-one"})
            cfg = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(cfg["skills"]["disabled"], ["unapproved-one"])


if __name__ == "__main__":
    unittest.main()
