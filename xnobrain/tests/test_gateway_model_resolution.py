"""Gateway models resolve Auto and honor a saved platform channel model."""

import sys
import types
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest import mock

from xnobrain.integrations import gateway_cli
from xnobrain.integrations.conversation_runner import ConversationRunnerMixin


@dataclass
class _ChannelOverride:
    model: str | None = None
    provider: str | None = None
    system_prompt: str | None = None


class _FakeRouter:
    def __init__(self, model="ocg/deepseek-v4.1-flash", candidates=None):
        self.model = model
        self.candidates = list(candidates or [model])
        self.decisions = {}
        self.calls = []

    async def resolve_blend_route(self, name, message="", **kwargs):
        self.calls.append((name, message))
        if name in self.decisions:
            return self.decisions[name]
        return {"model": self.model, "candidates": list(self.candidates)}


def _fake_run_agent_module():
    module = types.ModuleType("run_agent")

    class AIAgent:
        def __init__(self, **kwargs):
            self.model = str(kwargs.get("model") or "")
            self.base_url = str(kwargs.get("base_url") or "")
            self.api_key = str(kwargs.get("api_key") or "")
            self.api_mode = str(kwargs.get("api_mode") or "chat_completions")

        def run_conversation(self, *args, **kwargs):
            return {}

    module.AIAgent = AIAgent
    return module, AIAgent


def _fake_gateway_modules(channel_override=None):
    run_module = types.ModuleType("gateway.run")
    config_module = types.ModuleType("gateway.config")
    package = types.ModuleType("gateway")
    config_module.ChannelOverride = _ChannelOverride

    class GatewayRunner:
        def __init__(self, config, default_model):
            self.config = config
            self.default_model = default_model

        def _resolve_session_agent_runtime(
            self, *, source=None, session_key=None, user_config=None
        ):
            model = self.default_model
            if source is not None:
                override = run_module._get_channel_override(
                    self.config, source.platform, source.chat_id
                )
                if override is not None and override.model:
                    model = override.model
            return model, {"provider": "custom:xnobrain", "session_key": session_key}

        def _resolve_model_for_channel(
            self, platform, chat_id, *, user_config=None, thread_id=None, parent_id=None
        ):
            override = run_module._get_channel_override(
                self.config,
                platform,
                chat_id,
                thread_id=thread_id,
                parent_id=parent_id,
            )
            return override.model if override and override.model else self.default_model

    run_module.GatewayRunner = GatewayRunner
    run_module._get_channel_override = channel_override or (
        lambda config, platform, chat_id, *, thread_id=None, parent_id=None: None
    )
    package.run = run_module
    package.config = config_module
    return {
        "gateway": package,
        "gateway.run": run_module,
        "gateway.config": config_module,
    }, GatewayRunner


class GatewayModelResolutionTests(unittest.TestCase):
    def setUp(self):
        self.router = _FakeRouter()
        self.router_patch = mock.patch.object(
            gateway_cli, "_gateway_model_router", return_value=self.router
        )
        self.router_patch.start()
        self.addCleanup(self.router_patch.stop)

    def install(self, config, default_model, channel_override=None, with_agent=False):
        modules, runner_class = _fake_gateway_modules(channel_override)
        agent_class = None
        if with_agent:
            run_agent_module, agent_class = _fake_run_agent_module()
            modules["run_agent"] = run_agent_module
        module_patch = mock.patch.dict(sys.modules, modules)
        module_patch.start()
        self.addCleanup(module_patch.stop)
        gateway_cli.install_gateway_model_resolution()
        if with_agent:
            gateway_cli.install_gateway_turns()
        self.agent_class = agent_class
        return runner_class(config, default_model)

    @staticmethod
    def source():
        return SimpleNamespace(platform="telegram", chat_id="chat-1")

    def test_gateway_turn_resolves_auto_to_a_concrete_model(self):
        runner = self.install(SimpleNamespace(platforms={}), "auto")

        model, runtime = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )

        self.assertEqual(model, "ocg/deepseek-v4.1-flash")
        self.assertEqual(runtime["provider"], "custom:xnobrain")
        self.assertEqual(self.router.calls, [("auto", "")])

    def test_channel_model_resolver_also_resolves_auto(self):
        runner = self.install(SimpleNamespace(platforms={}), "auto")

        self.assertEqual(
            runner._resolve_model_for_channel("telegram", "chat-1"),
            "ocg/deepseek-v4.1-flash",
        )
        self.assertEqual(self.router.calls, [("auto", "")])

    def test_platform_extra_model_wins_over_the_brain_default(self):
        config = SimpleNamespace(
            platforms={
                "telegram": SimpleNamespace(
                    extra={"model": "ocg/deepseek-v4.1-flash"},
                    channel_overrides={},
                )
            }
        )
        runner = self.install(config, "auto")

        model, _ = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )

        self.assertEqual(model, "ocg/deepseek-v4.1-flash")
        self.assertEqual(
            runner._resolve_model_for_channel("telegram", "chat-1"),
            "ocg/deepseek-v4.1-flash",
        )
        self.assertEqual(self.router.calls, [])

    def test_missing_platform_extra_model_keeps_the_previous_default(self):
        config = SimpleNamespace(
            platforms={
                "telegram": SimpleNamespace(extra={}, channel_overrides={}),
            }
        )
        runner = self.install(config, "anthropic/claude")

        model, _ = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )

        self.assertEqual(model, "anthropic/claude")
        self.assertEqual(
            runner._resolve_model_for_channel("telegram", "chat-1"),
            "anthropic/claude",
        )
        self.assertEqual(self.router.calls, [])

    def build_agent(self, model):
        with (
            mock.patch.object(gateway_cli, "_current_profile", return_value=mock.sentinel.profile),
            mock.patch.object(gateway_cli, "_binding_for_profile", return_value=None),
            mock.patch.object(
                ConversationRunnerMixin, "_install_provider_runtime_request_guard"
            ) as guard,
        ):
            agent = self.agent_class(
                model=model,
                base_url="https://router.invalid/v1",
                api_key="workload-key",
            )
        return agent, guard

    def test_auto_fallbacks_reach_the_gateway_agent_in_order(self):
        self.router.model = "ocg/selected"
        self.router.candidates = ["ocg/selected", "ocg/second", "ocg/third"]
        runner = self.install(SimpleNamespace(platforms={}), "auto", with_agent=True)

        model, _ = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )
        agent, guard = self.build_agent(model)

        guard.assert_called_once_with(agent)
        self.assertEqual(
            [entry["model"] for entry in agent._fallback_chain],
            ["ocg/second", "ocg/third"],
        )
        # The switch notice is dropped instead of being sent to the chat.
        agent._pending_fallback_notice = "Switched to fallback model"
        agent._emit_status = mock.Mock()
        agent._emit_pending_fallback_notice()
        agent._emit_status.assert_not_called()
        self.assertIsNone(agent._pending_fallback_notice)

    def test_named_blend_resolves_with_ordered_fallbacks(self):
        self.router.model = "ocg/blend-selected"
        self.router.candidates = ["ocg/blend-selected", "ocg/blend-second", "ocg/blend-third"]
        runner = self.install(SimpleNamespace(platforms={}), "duo", with_agent=True)

        model, _ = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )
        agent, guard = self.build_agent(model)

        self.assertEqual(model, "ocg/blend-selected")
        self.assertEqual(self.router.calls, [("duo", "")])
        guard.assert_called_once_with(agent)
        self.assertEqual(
            [entry["model"] for entry in agent._fallback_chain],
            ["ocg/blend-second", "ocg/blend-third"],
        )

    def test_unknown_blend_name_stays_unchanged_without_fallbacks(self):
        self.router.decisions["not-a-blend"] = None
        runner = self.install(SimpleNamespace(platforms={}), "not-a-blend", with_agent=True)

        model, _ = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )
        agent, guard = self.build_agent(model)

        self.assertEqual(model, "not-a-blend")
        self.assertEqual(self.router.calls, [("not-a-blend", "")])
        guard.assert_not_called()
        self.assertEqual(getattr(agent, "_fallback_chain", []), [])

    def test_explicit_model_gets_no_fallback_chain(self):
        runner = self.install(SimpleNamespace(platforms={}), "anthropic/claude", with_agent=True)

        model, _ = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )
        agent, guard = self.build_agent(model)

        guard.assert_not_called()
        self.assertEqual(self.router.calls, [])
        self.assertEqual(getattr(agent, "_fallback_chain", []), [])

    def test_platform_extra_model_gets_no_auto_fallbacks(self):
        config = SimpleNamespace(
            platforms={
                "telegram": SimpleNamespace(
                    extra={"model": "anthropic/claude"},
                    channel_overrides={},
                )
            }
        )
        runner = self.install(config, "auto", with_agent=True)

        model, _ = runner._resolve_session_agent_runtime(
            source=self.source(), session_key="session-1", user_config={}
        )
        agent, guard = self.build_agent(model)

        self.assertEqual(model, "anthropic/claude")
        guard.assert_not_called()
        self.assertEqual(getattr(agent, "_fallback_chain", []), [])


if __name__ == "__main__":
    unittest.main()
