"""Gateway launcher installs the same correlation and credentials as Runtime turns."""

import json
import os
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from xnobrain.integrations import gateway_cli
from xnobrain.integrations.conversation_credentials import (
    install_workspace_router_key_scope,
)
from xnobrain.integrations.llm_router_support import LLM_ROUTER_KEY_ENV


class FakeAIAgent:
    def __init__(self, *args, **kwargs):
        self.init_kwargs = kwargs
        self.session_id = kwargs.get("session_id", "")
        self.client = types.SimpleNamespace(_custom_headers={})
        self.async_client = types.SimpleNamespace(_custom_headers={})
        self._build_api_kwargs = lambda messages: messages

    def run_conversation(self, *args, **kwargs):
        from xnobrain.integrations.accounting_context import current_accounting

        context = current_accounting()
        return {
            "accounting": dict(context["headers"]) if context else {},
            "client": dict(self.client._custom_headers),
            "request": self._build_api_kwargs([]),
        }


class GatewayCliTests(unittest.TestCase):
    def test_turns_get_profile_headers_router_credentials_and_fresh_runs(self):
        fake_module = types.ModuleType("run_agent")
        fake_module.AIAgent = FakeAIAgent
        profile = Path("/opt/data/agent/worker-a")
        environment = {
            "RUNTIME_ACCOUNTING_MODE": "router",
            "RUNTIME_LLM_API_KEY": "synthetic-workload",
            "RUNTIME_LLM_API_KEY_FILE": "",
            "RUNTIME_LLM_ROUTER_URL": "https://router.invalid/v1",
        }
        with (
            mock.patch.dict(sys.modules, {"run_agent": fake_module}),
            mock.patch.dict(os.environ, environment),
            mock.patch.object(gateway_cli, "_current_profile", return_value=profile),
            mock.patch("xnobrain.integrations.image_tools.install_image_tools"),
            mock.patch(
                "xnobrain.integrations.conversation_runner.ConversationRunnerMixin."
                "_install_provider_runtime_request_guard"
            ),
        ):
            gateway_cli.install_gateway_turns()
            agent = fake_module.AIAgent(model="synthetic/model", session_id="conversation-1")

            first = agent.run_conversation("first")
            second = agent.run_conversation("second")

        self.assertEqual(agent.init_kwargs["api_key"], "synthetic-workload")
        self.assertEqual(agent.init_kwargs["base_url"], "https://router.invalid/v1")
        self.assertEqual(agent.init_kwargs["provider"], "custom:xnobrain")
        self.assertEqual(agent._xnobrain_gateway_binding["agent_id"], "worker-a")
        self.assertEqual(first["accounting"]["X-GoRouter-Agent-Id"], "worker-a")
        self.assertEqual(
            first["accounting"]["X-GoRouter-Conversation-Id"], "conversation-1"
        )
        self.assertEqual(
            first["client"]["X-GoRouter-Conversation-Id"], "conversation-1"
        )
        self.assertNotEqual(
            first["accounting"]["X-GoRouter-Run-Id"],
            second["accounting"]["X-GoRouter-Run-Id"],
        )
        self.assertEqual(
            second["client"]["X-GoRouter-Run-Id"],
            second["accounting"]["X-GoRouter-Run-Id"],
        )

    def test_workspace_key_is_visible_in_every_profile_scope(self):
        from agent import secret_scope

        with TemporaryDirectory() as directory:
            profile = Path(directory) / "worker-a"
            profile.mkdir()
            (profile / ".env").write_text("PROFILE_LOCAL_KEY=own-profile\n", encoding="utf-8")
            original = install_workspace_router_key_scope()
            try:
                with mock.patch.dict(
                    os.environ,
                    {
                        "RUNTIME_LLM_API_KEY": "synthetic-workload",
                        "RUNTIME_LLM_API_KEY_FILE": "",
                        "FOREIGN_PROVIDER_KEY": "must-not-leak",
                    },
                ):
                    secrets = secret_scope.build_profile_secret_scope(profile)
                self.assertEqual(secrets[LLM_ROUTER_KEY_ENV], "synthetic-workload")
                self.assertEqual(secrets["PROFILE_LOCAL_KEY"], "own-profile")
                self.assertNotIn("FOREIGN_PROVIDER_KEY", secrets)
            finally:
                secret_scope.build_profile_secret_scope = original


class GatewayChannelCredentialTests(unittest.TestCase):
    """Root-profile Control credentials must exist before Hermes config loads."""

    TOKEN = "123456:abcdefghijklmnop"

    def setUp(self):
        from xnobrain.integrations import control_channel_credentials as store

        self.store = store
        store.reset_for_tests()

    def tearDown(self):
        self.store.reset_for_tests()

    def _client(self, statuses=("available",), values=None):
        store = self.store
        token_values = dict(values or {"TELEGRAM_BOT_TOKEN": self.TOKEN})
        pending = list(statuses)

        class _Client:
            def configured(self):
                return True

            def status(self, *, refresh=False):
                return pending.pop(0) if pending else "available"

            def fetch(self, profile_ids=None):
                return [
                    store.CredentialRecord(
                        profile_id="root",
                        platform="telegram",
                        values=dict(token_values),
                        masked={"TELEGRAM_BOT_TOKEN": "\u2026mnop"},
                        revision=1,
                    )
                ]

            def put(self, profile_id, platform, values):  # pragma: no cover
                raise AssertionError("unexpected put")

            def delete(self, profile_id, platform=None):  # pragma: no cover
                return 0

        return _Client()

    def _environment(self, root, profiles):
        return {
            "HERMES_ROOT_PROFILE": str(root),
            "HERMES_HOME": str(root),
            "HERMES_PROFILES_ROOT": str(profiles),
            "RUNTIME_CONTROL_URL": "https://control.test",
            "RUNTIME_WORKSPACE_ID": "workspace-1",
            "RUNTIME_INTERNAL_SERVICE_TOKEN": "internal-test-token",
            "RUNTIME_WORKLOAD_ID": "",
            "RUNTIME_WORKLOAD_TOKEN": "",
            "RUNTIME_WORKSPACE_OWNER_TENANT_ID": "",
            "RUNTIME_WORKLOAD_IDENTITY_FILE": "",
        }

    def test_root_token_from_control_reaches_gateway_config_and_not_tool_env(self):
        from xnobrain.integrations import credential_guard

        with TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            profiles = Path(directory) / "profiles"
            root.mkdir()
            profiles.mkdir()
            (root / ".env").write_text("PROFILE_LOCAL_KEY=1\n", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, self._environment(root, profiles)),
                mock.patch.object(
                    self.store,
                    "ChannelCredentialClient",
                    lambda: self._client(),
                ),
            ):
                result = gateway_cli.sync_gateway_channel_credentials(
                    migrate=False, retry=False
                )
                self.assertEqual(result["root_environment"], 1)
                self.assertNotIn("TELEGRAM_BOT_TOKEN", (root / ".env").read_text())

                from gateway import config as gateway_config
                from gateway.config import Platform

                with (
                    mock.patch.object(gateway_config, "get_hermes_home", return_value=root),
                    mock.patch.object(
                        gateway_config, "current_secret_scope", return_value=None
                    ),
                ):
                    config = gateway_config.load_gateway_config()
                self.assertEqual(config.platforms[Platform.TELEGRAM].token, self.TOKEN)

                try:
                    credential_guard._install_subprocess_env_guard()
                    from tools import code_execution_tool
                    from tools.environments import local

                    base = {"TELEGRAM_BOT_TOKEN": self.TOKEN, "PATH": "/bin"}
                    self.assertNotIn(
                        "TELEGRAM_BOT_TOKEN",
                        local._sanitize_subprocess_env(dict(base)),
                    )
                    self.assertNotIn(
                        "TELEGRAM_BOT_TOKEN",
                        code_execution_tool._scrub_child_env(dict(base)),
                    )
                finally:
                    credential_guard.reset_for_tests()

    def test_unreachable_control_is_retried_before_giving_up(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            profiles = Path(directory) / "profiles"
            root.mkdir()
            profiles.mkdir()
            client = self._client(("error", "available"))
            with (
                mock.patch.dict(os.environ, self._environment(root, profiles)),
                mock.patch.object(
                    self.store,
                    "ChannelCredentialClient",
                    lambda: client,
                ),
                mock.patch.object(gateway_cli.time, "sleep") as sleep,
            ):
                result = gateway_cli.sync_gateway_channel_credentials(
                    migrate=False, retry=True
                )
                self.assertEqual(result["status"], "available")
                self.assertEqual(result["root_environment"], 1)
                self.assertEqual(os.environ["TELEGRAM_BOT_TOKEN"], self.TOKEN)
            sleep.assert_called_once()


class GatewayGroupAccessTests(unittest.TestCase):
    """The gateway approval cache must honor a platform's open group access."""

    def _write(self, profile: Path, *, access=None, approved=()):
        record = {
            "daily_limit": 7,
            "groups": {
                group_id: {"status": "approved", "name": ""}
                for group_id in approved
            },
        }
        if access is not None:
            record["group_access"] = access
        path = profile / "zalo" / "groups.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"schema_version": 1, "platforms": {"telegram": record}}),
            encoding="utf-8",
        )

    def test_open_group_access_admits_any_group_and_cache_refreshes(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            gateway_cli._GROUP_APPROVED_CACHE.clear()
            self._write(profile, access="open")
            approved, limit, access = gateway_cli._read_group_state(
                profile, "telegram"
            )
            self.assertEqual((limit, access), (7, "open"))
            self.assertEqual(approved, frozenset())
            self.assertTrue(
                gateway_cli._group_is_approved(profile, "telegram", "-1001")
            )

            import time

            time.sleep(0.01)
            self._write(profile, access="approval")
            self.assertFalse(
                gateway_cli._group_is_approved(profile, "telegram", "-1001")
            )

    def test_missing_group_access_keeps_approval_behaviour(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            gateway_cli._GROUP_APPROVED_CACHE.clear()
            self._write(profile, approved=("-1001",))
            self.assertTrue(
                gateway_cli._group_is_approved(profile, "telegram", "-1001")
            )
            self.assertFalse(
                gateway_cli._group_is_approved(profile, "telegram", "-1002")
            )
            _, _, access = gateway_cli._read_group_state(profile, "telegram")
            self.assertEqual(access, "approval")


class GatewayBotIsolationTests(unittest.TestCase):
    def test_multiplex_filters_blocked_bot_and_emptied_allowlist_disables_multiplex(self):
        from types import SimpleNamespace

        from gateway import config as gateway_config

        with TemporaryDirectory() as directory:
            root = Path(directory)
            profiles = root / "profiles"
            good = profiles / "good-agent"
            blocked = profiles / "legacy-bot"
            good.mkdir(parents=True)
            blocked.mkdir(parents=True)
            (blocked / "channel_bot.json").write_text('{"channel":"telegram"}', encoding="utf-8")

            original_load = gateway_config.load_gateway_config
            try:
                fake_cfg = SimpleNamespace(
                    multiplex_profiles=True,
                    multiplex_profile_allowlist=["good-agent", "legacy-bot"],
                    platforms={},
                )
                gateway_config.load_gateway_config = lambda *a, **kw: fake_cfg
                gateway_cli.install_gateway_platform_credential_gate()
                with mock.patch.dict(
                    "os.environ",
                    {
                        "HERMES_HOME": str(root),
                        "HERMES_PROFILES_ROOT": str(profiles),
                        "RUNTIME_WORKSPACE_OWNER_KIND": "personal",
                    },
                    clear=False,
                ):
                    loaded = gateway_config.load_gateway_config()
                    self.assertTrue(loaded.multiplex_profiles)
                    self.assertEqual(loaded.multiplex_profile_allowlist, ["good-agent"])

                    fake_cfg.multiplex_profile_allowlist = ["legacy-bot"]
                    loaded_empty = gateway_config.load_gateway_config()
                    self.assertFalse(loaded_empty.multiplex_profiles)
                    self.assertEqual(loaded_empty.multiplex_profile_allowlist, [])
            finally:
                gateway_config.load_gateway_config = original_load

    def test_blocked_bot_profile_disables_adapters_without_deleting_files(self):
        from types import SimpleNamespace

        from gateway import config as gateway_config

        with TemporaryDirectory() as directory:
            profile = Path(directory) / "legacy-bot"
            profile.mkdir(parents=True)
            bot_file = profile / "channel_bot.json"
            bot_file.write_text('{"channel":"telegram","status":"active"}', encoding="utf-8")

            original_load = gateway_config.load_gateway_config
            try:
                tg = SimpleNamespace(enabled=True)
                fake_cfg = SimpleNamespace(
                    multiplex_profiles=False,
                    multiplex_profile_allowlist=[],
                    platforms={"telegram": tg},
                )
                gateway_config.load_gateway_config = lambda *a, **kw: fake_cfg
                gateway_cli.install_gateway_platform_credential_gate()
                with mock.patch.dict(
                    "os.environ",
                    {
                        "HERMES_HOME": str(profile),
                        "RUNTIME_WORKSPACE_OWNER_KIND": "personal",
                    },
                    clear=False,
                ):
                    loaded = gateway_config.load_gateway_config()
                    self.assertFalse(loaded.platforms["telegram"].enabled)
                    self.assertTrue(bot_file.is_file())
            finally:
                gateway_config.load_gateway_config = original_load


if __name__ == "__main__":
    unittest.main()
