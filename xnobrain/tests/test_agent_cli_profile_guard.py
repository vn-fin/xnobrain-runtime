"""The agent CLI refuses profile creation from an agent run."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REFUSAL = (
    "Refusing to create an agent profile from an agent run; use Agent Maker "
    "(agent_maker_inspect, agent_maker_prepare, agent_maker_build)."
)


class AgentCliProfileGuardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.project = self.base / "installation"
        runtime = self.project / "runtime"
        runtime.mkdir(parents=True)
        shutil.copy2(ROOT / "runtime" / "agent-cli.sh", runtime / "agent-cli.sh")
        linker = runtime / "link-native-profiles.sh"
        linker.write_text("#!/usr/bin/env bash\nset -euo pipefail\nexit 0\n", encoding="utf-8")
        linker.chmod(0o755)
        hermes = self.project / ".tools/hermes-agent/venv/bin/hermes"
        hermes.parent.mkdir(parents=True)
        hermes.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
        hermes.chmod(0o755)
        python = hermes.parent / "python"
        python.write_text("#!/usr/bin/env bash\nshift 2\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
        python.chmod(0o755)
        self.agent = runtime / "agent-cli.sh"
        self.environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.base / "home"),
            "XNOBRAIN_ACTIVITY_FD": "1",
        }

    def run_cli(self, *arguments, session=None):
        environment = dict(self.environment)
        if session is not None:
            environment["HERMES_SESSION_ID"] = session
        return subprocess.run(
            ["bash", str(self.agent), *arguments],
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_agent_run_refuses_profile_creation(self):
        for arguments in (
            ("profile", "create", "x"),
            ("-p", "brain", "profile", "clone", "brain", "copy"),
            ("profile", "import", "bundle.zip"),
        ):
            with self.subTest(arguments=arguments):
                result = self.run_cli(*arguments, session="agent-session")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr.strip(), REFUSAL)

    def test_agent_run_can_still_read_profiles(self):
        result = self.run_cli("profile", "list", session="agent-session")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["profile", "list"])

    def test_operator_shell_can_still_create_profiles(self):
        result = self.run_cli("profile", "create", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["profile", "create", "x"])


if __name__ == "__main__":
    unittest.main()
