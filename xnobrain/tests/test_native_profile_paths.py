"""CLI layout enforcement with isolated filesystem fixtures."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class NativeProfilePathsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.project = self.base / "installation"
        runtime = self.project / "runtime"
        runtime.mkdir(parents=True)
        for name in ("agent-cli.sh", "link-native-profiles.sh"):
            shutil.copy2(ROOT / "runtime" / name, runtime / name)
        self.root = self.base / "data" / "root"
        self.profiles = self.base / "data" / "profiles"
        self.root.mkdir(parents=True)
        self.profiles.mkdir()
        self.agent = self.base / "agent"
        self.agent.symlink_to(runtime / "agent-cli.sh")
        self.hermes = self.project / ".tools/hermes-agent/venv/bin/hermes"
        self.hermes.parent.mkdir(parents=True)
        self.hermes.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "print(json.dumps({'home': os.environ.get('HERMES_HOME'), "
            "'args': sys.argv[1:]}))\n",
            encoding="utf-8",
        )
        self.hermes.chmod(0o755)
        python = self.hermes.parent / "python"
        python.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "if len(sys.argv) >= 3 and sys.argv[1] == '-c' and 'capacity_cli' in sys.argv[2]:\n"
            "    print(json.dumps({'home': os.environ.get('HERMES_HOME'), 'args': sys.argv[3:]}))\n"
            "else:\n"
            f"    os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        python.chmod(0o755)
        activity = self.base / "activity"
        activity.mkdir()
        self.environment = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": os.pathsep.join(filter(None, (str(ROOT), os.getenv("PYTHONPATH")))),
            "DATA_DIR": str(activity),
            "HOME": str(self.base / "home"),
            "RUNTIME_HERMES_HOME": str(self.root),
            "RUNTIME_HERMES_PROFILES_ROOT": str(self.profiles),
            "HERMES_HOME": str(self.root),
        }

    def run_agent(self, *arguments):
        return subprocess.run(
            ["bash", str(self.agent), *arguments],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_fresh_and_empty_cli_root_link_to_runtime(self):
        (self.root / "profiles").mkdir()
        for _ in range(2):
            result = self.run_agent("profile", "create", "math")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((self.root / "profiles").resolve(), self.profiles)
            self.assertEqual(json.loads(result.stdout)["home"], str(self.root))

    def test_concurrent_first_invocations_share_one_link(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.run_agent("profile", "list"), range(6)))
        self.assertTrue(all(result.returncode == 0 for result in results))
        self.assertEqual((self.root / "profiles").resolve(), self.profiles)
        self.assertEqual(list(self.profiles.iterdir()), [])

    def test_conflicts_block_writes_but_preserve_data_and_reads(self):
        nested = self.root / "profiles" / "math"
        nested.mkdir(parents=True)
        (nested / "SOUL.md").write_text("existing", encoding="utf-8")
        for command in ("create", "import", "rename"):
            result = self.run_agent("-p", "default", "profile", command, "math")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("migration required", result.stderr)
        self.assertEqual((nested / "SOUL.md").read_text(encoding="utf-8"), "existing")
        self.assertFalse((self.profiles / "math").exists())
        self.assertEqual(self.run_agent("profile", "list").returncode, 0)
        self.assertEqual(self.run_agent("profile", "create", "--help").returncode, 0)

    def test_wrong_symlink_is_not_replaced_or_followed_for_creation(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "profiles").symlink_to(outside, target_is_directory=True)
        result = self.run_agent("profile", "create", "math")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.root / "profiles").resolve(), outside)
        self.assertEqual(list(outside.iterdir()), [])

    def test_dangling_legacy_symlink_is_repointed_to_runtime_root(self):
        native = self.root / "profiles"
        native.symlink_to(self.base / "srv/xnobrain-data/profiles", target_is_directory=True)
        linker = self.project / "runtime" / "link-native-profiles.sh"
        result = subprocess.run(
            ["bash", str(linker), "--strict"],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(native.is_symlink())
        self.assertEqual(native.resolve(), self.profiles)

    def test_wrong_existing_symlink_still_fails_strict_linking(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.root / "profiles").symlink_to(outside, target_is_directory=True)
        linker = self.project / "runtime" / "link-native-profiles.sh"
        result = subprocess.run(
            ["bash", str(linker), "--strict"],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.root / "profiles").resolve(), outside)

    def test_occupied_file_and_nested_destination_fail_without_data_loss(self):
        native = self.root / "profiles"
        native.write_text("existing file", encoding="utf-8")
        self.assertNotEqual(self.run_agent("profile", "create", "math").returncode, 0)
        self.assertEqual(native.read_text(encoding="utf-8"), "existing file")
        native.unlink()
        self.environment["RUNTIME_HERMES_PROFILES_ROOT"] = str(native / "nested")
        self.assertNotEqual(self.run_agent("profile", "create", "math").returncode, 0)
        self.assertFalse(native.is_symlink())

    def test_named_profile_scope_and_explicit_override_are_preserved(self):
        selected = self.profiles / "analyst"
        selected.mkdir()
        self.environment["HERMES_HOME"] = str(selected)
        result = self.run_agent("profile", "list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["args"], ["-p", "analyst", "profile", "list"])
        result = self.run_agent("-p", "writer", "profile", "list")
        self.assertEqual(json.loads(result.stdout)["args"], ["-p", "writer", "profile", "list"])

    def test_native_install_and_startup_use_shared_wrapper_and_linker(self):
        installer = (ROOT / "scripts/install-linux.sh").read_text(encoding="utf-8")
        wrapper_link = 'ln -sfn "$project_dir/runtime/agent-cli.sh" "$npm_prefix/bin/agent"'
        self.assertIn(wrapper_link, installer)
        self.assertLess(installer.index("npm install --global"), installer.index(wrapper_link))
        systemd = (ROOT / "scripts/install-systemd-services.sh").read_text(encoding="utf-8")
        cli_link = systemd.split("ln -sfn", 1)[1].split("\n\n", 1)[0]
        self.assertIn('"$install_root/runtime/agent-cli.sh"', cli_link)
        self.assertNotIn(".tools/hermes-agent/venv/bin/hermes", cli_link)
        prepare = (ROOT / "scripts/prepare-service-data.sh").read_text(encoding="utf-8")
        self.assertLess(
            prepare.index("link-native-profiles.sh"), prepare.index("apply-profile-templates.sh")
        )

    def test_installed_cli_creates_profile_discoverable_by_runtime(self):
        engine = Path("/usr/local/lib/hermes-agent/venv/bin/hermes")
        if not engine.is_file():
            self.skipTest("installed development engine is unavailable")
        self.hermes.unlink()
        self.hermes.symlink_to(engine)
        python = self.hermes.parent / "python"
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        python.chmod(0o755)
        result = self.run_agent("profile", "create", "math", "--no-skills", "--no-alias")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.profiles / "math" / "workspace").is_dir())
        self.assertEqual((self.root / "profiles" / "math").resolve(), self.profiles / "math")
        from xnobrain.integrations.hermes import AgentManager

        manager = AgentManager(root_profile=self.root, profiles_root=self.profiles)
        self.assertIn("math", manager.list_agent_names())
        self.assertEqual(manager.profile_path("math"), self.profiles / "math")
        self.environment["HERMES_HOME"] = str(self.profiles / "math")
        result = self.run_agent("profile", "create", "science", "--no-skills", "--no-alias")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.profiles / "science" / "workspace").is_dir())
        self.assertIn("science", manager.list_agent_names())

    def test_workspace_and_skills_use_each_profile_root(self):
        from xnobrain.integrations.hermes import AgentManager

        named = self.profiles / "math"
        for profile, skill_id in ((self.root, "root-skill"), (named, "math-skill")):
            (profile / "workspace").mkdir(parents=True)
            skill = profile / "skills" / skill_id
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                f"---\nname: {skill_id}\ndescription: Test skill\n---\nTest instructions.\n",
                encoding="utf-8",
            )
        manager = AgentManager(root_profile=self.root, profiles_root=self.profiles)
        for agent, profile, skill_id in (
            ("big-brother", self.root, "root-skill"),
            ("math", named, "math-skill"),
        ):
            with self.subTest(agent=agent):
                self.assertEqual(manager.workspace_dir(agent), profile / "workspace")
                skill_names = {item["name"] for item in manager.list_skills(agent)["skills"]}
                self.assertIn(skill_id, skill_names)
                self.assertNotIn(
                    "math-skill" if agent == "big-brother" else "root-skill", skill_names
                )

    def test_fresh_native_data_seeds_bundled_skills_before_reapplying_templates(self):
        project = self.base / "native"
        hermes = project / ".tools" / "hermes-agent"
        (hermes / "tools").mkdir(parents=True)
        (hermes / "tools" / "skills_sync.py").write_text("", encoding="utf-8")
        calls = self.base / "calls.log"
        stub = '#!/usr/bin/env bash\nprintf "%s|%s|%s\\n" "$(basename "$0")" "${HERMES_HOME:-}" "$PWD" >>"$CALLS"\n'
        for relative in (
            ".tools/python/bin/python",
            "scripts/apply-profile-templates.sh",
            "runtime/link-native-profiles.sh",
        ):
            path = project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(stub, encoding="utf-8")
            path.chmod(0o755)
        shutil.copy2(ROOT / "scripts/prepare-service-data.sh", project / "scripts")
        (self.profiles / "analyst").mkdir()
        data = self.base / "data"
        environment = {
            "PATH": os.environ["PATH"],
            "CALLS": str(calls),
            "RUNTIME_HERMES_HOME": str(self.root),
            "RUNTIME_HERMES_PROFILES_ROOT": str(self.profiles),
            "RUNTIME_DATA_DIR": str(data / "xnobrain"),
            "RUNTIME_HOME": str(data / "home"),
        }

        result = subprocess.run(
            ["bash", str(project / "scripts/prepare-service-data.sh")],
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        steps = calls.read_text(encoding="utf-8").splitlines()
        syncs = [line for line in steps if line == f"python|{self.root}|{hermes}"]
        syncs += [line for line in steps if line == f"python|{self.profiles / 'analyst'}|{hermes}"]
        self.assertEqual(len(syncs), 2, steps)
        templates = [
            index
            for index, line in enumerate(steps)
            if line.startswith("apply-profile-templates.sh|")
        ]
        self.assertEqual(len(templates), 2, steps)
        self.assertTrue(all(templates[0] < steps.index(line) < templates[1] for line in syncs))
