"""Gateway startup treats enabled channels with missing credentials as unconfigured."""

import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from xnobrain.integrations import gateway_cli


class _Platform:
    def __init__(self, value):
        self.value = value

    def __hash__(self):
        return hash(self.value)

    def __eq__(self, other):
        return getattr(other, "value", other) == self.value


def _config(**platforms):
    return SimpleNamespace(
        platforms={
            _Platform(name): SimpleNamespace(enabled=enabled) for name, enabled in platforms.items()
        }
    )


class GatewayPlatformCredentialGateTests(unittest.TestCase):
    def test_enabled_channel_without_required_token_is_omitted(self):
        config = _config(telegram=True)

        gateway_cli.apply_gateway_platform_credential_gate(config, secret=lambda name: None)

        self.assertFalse(config.platforms[_Platform("telegram")].enabled)

    def test_enabled_channel_with_token_is_rendered(self):
        config = _config(telegram=True)

        gateway_cli.apply_gateway_platform_credential_gate(
            config, secret={"TELEGRAM_BOT_TOKEN": "synthetic-token"}.get
        )

        self.assertTrue(config.platforms[_Platform("telegram")].enabled)

    def test_other_platforms_stay_rendered_when_one_needs_a_token(self):
        config = _config(telegram=True, discord=True)

        gateway_cli.apply_gateway_platform_credential_gate(
            config, secret={"DISCORD_BOT_TOKEN": "synthetic-token"}.get
        )

        self.assertFalse(config.platforms[_Platform("telegram")].enabled)
        self.assertTrue(config.platforms[_Platform("discord")].enabled)

    def test_platform_with_multiple_required_credentials_needs_all_of_them(self):
        config = _config(slack=True)
        gateway_cli.apply_gateway_platform_credential_gate(
            config, secret={"SLACK_BOT_TOKEN": "synthetic-token"}.get
        )
        self.assertFalse(config.platforms[_Platform("slack")].enabled)

        config = _config(slack=True)
        gateway_cli.apply_gateway_platform_credential_gate(
            config,
            secret={
                "SLACK_BOT_TOKEN": "synthetic-token",
                "SLACK_APP_TOKEN": "synthetic-app-token",
            }.get,
        )
        self.assertTrue(config.platforms[_Platform("slack")].enabled)

    def test_platform_without_required_credentials_is_untouched(self):
        config = _config(zalo=True)

        gateway_cli.apply_gateway_platform_credential_gate(config, secret=lambda name: None)

        self.assertTrue(config.platforms[_Platform("zalo")].enabled)

    def test_installed_loader_applies_the_gate_in_memory(self):
        gateway_package = types.ModuleType("gateway")
        config_module = types.ModuleType("gateway.config")
        run_module = types.ModuleType("gateway.run")
        config = _config(telegram=True)

        def load_gateway_config():
            return config

        config_module.load_gateway_config = load_gateway_config
        run_module.load_gateway_config = load_gateway_config
        gateway_package.config = config_module
        gateway_package.run = run_module
        modules = {
            "gateway": gateway_package,
            "gateway.config": config_module,
            "gateway.run": run_module,
        }

        with (
            mock.patch.dict(sys.modules, modules),
            mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}),
        ):
            gateway_cli.install_gateway_platform_credential_gate()
            loaded = config_module.load_gateway_config()

        self.assertFalse(loaded.platforms[_Platform("telegram")].enabled)
        self.assertIs(run_module.load_gateway_config, config_module.load_gateway_config)


if __name__ == "__main__":
    unittest.main()
