"""Host-bound tools survive the engine prologue; agent profiles come from Agent Maker."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from xnobrain.integrations.run_tool_policy import (
    PROFILE_CREATION_REFUSAL,
    assemble_run_tool_surface,
    block_terminal_profile_creation,
    install_profile_creation_guard,
    keep_run_tool_surface,
)

HOST_TOOL = {
    "type": "function",
    "function": {
        "name": "agent_maker_build",
        "description": "Create the agent",
        "parameters": {"type": "object", "properties": {}},
    },
}


def _agent(home):
    from run_agent import AIAgent

    return AIAgent(
        base_url="https://example.test/v1",
        api_key="synthetic",
        provider="custom:xnobrain",
        model="cc/claude-test",
        enabled_toolsets=["file"],
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        skip_background_review=True,
    )


class RunToolSurfaceTests(unittest.TestCase):
    def test_engine_refresh_drops_host_tools_so_runs_skip_it(self):
        from tools.mcp_tool import refresh_agent_mcp_tools

        with TemporaryDirectory() as home, patch.dict(os.environ, {"HERMES_HOME": home}):
            agent = _agent(home)
            agent.tools = [*agent.tools, HOST_TOOL]
            agent.valid_tool_names = {*agent.valid_tool_names, "agent_maker_build"}

            # The engine rebuilds only from the shared registry. This is the
            # behavior that removed Agent Maker before the model's first request.
            refresh_agent_mcp_tools(agent, quiet_mode=True)
            names = {tool["function"]["name"] for tool in agent.tools}
            self.assertNotIn("agent_maker_build", names)

            self.assertFalse(agent._skip_mcp_refresh)
            keep_run_tool_surface(agent)
            self.assertTrue(agent._skip_mcp_refresh)

    def test_engine_prologue_honors_the_kept_surface(self):
        import inspect

        from agent import turn_context

        source = inspect.getsource(turn_context)
        self.assertIn('getattr(agent, "_skip_mcp_refresh", False)', source)


class RunAgentKeepsToolSurfaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_chat_run_agent_skips_the_engine_refresh(self):
        from pathlib import Path
        from types import SimpleNamespace

        from xnobrain.integrations.hermes import AgentManager

        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manager = AgentManager(
                root_profile=root / "root",
                profiles_root=root / "profiles",
                legacy_agents_root=root / "legacy",
            )
            manager.create_agent({"name": "analyst"})
            conversation = manager.create_conversation("analyst", {"title": "t"})
            created = []

            class FakeSessionAdapter:
                def __init__(self, _config):
                    self._session_db = None

                @staticmethod
                def _bind_api_server_session(**_kwargs):
                    return []

                async def _conversation_history_for_session(self, _session_id):
                    return []

                def _create_agent(self, **kwargs):
                    return type(
                        "FakeAgent",
                        (),
                        {
                            "model": "cx/test",
                            "_skip_mcp_refresh": False,
                            "_build_api_kwargs": lambda self, messages, **_kw: {
                                "model": self.model,
                                "messages": messages,
                            },
                            "tool_progress_callback": staticmethod(
                                kwargs.get("tool_progress_callback")
                            ),
                            "context_compressor": SimpleNamespace(
                                last_prompt_tokens=0,
                                context_length=100_000,
                                threshold_tokens=50_000,
                            ),
                            "compression_enabled": False,
                            "run_conversation": lambda self, *_args, **_kw: {},
                        },
                    )()

                async def _run_agent(self, **kwargs):
                    agent = self._create_agent(
                        tool_progress_callback=kwargs["tool_progress_callback"]
                    )
                    created.append(agent)
                    kwargs["agent_ref"][0] = agent
                    kwargs["stream_delta_callback"]("ok")
                    return (
                        {"final_response": "ok", "messages": [], "model": "cx/test"},
                        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                    )

            with patch("gateway.platforms.api_server.APIServerAdapter", FakeSessionAdapter):
                prepared = manager._prepare_chat_command(
                    "analyst",
                    {
                        "message": "hi",
                        "model": "cx/test",
                        "conversation_id": conversation["conversation"]["id"],
                    },
                    require_conversation=True,
                )
                await manager._run_session_agent(
                    prepared,
                    run_id="run_" + "b" * 32,
                    stream_delta_callback=lambda _delta: None,
                    tool_progress_callback=lambda *_args, **_kwargs: None,
                    approval_notify_callback=lambda *_args, **_kwargs: None,
                    agent_ref=[None],
                )

            self.assertEqual(len(created), 1)
            self.assertTrue(created[0]._skip_mcp_refresh)


class ProfileCreationGuardTests(unittest.TestCase):
    def assertBlocked(self, tool_name, **args):
        self.assertEqual(
            block_terminal_profile_creation(tool_name=tool_name, args=args),
            {"action": "block", "message": PROFILE_CREATION_REFUSAL},
        )

    def assertAllowed(self, tool_name, **args):
        self.assertIsNone(block_terminal_profile_creation(tool_name=tool_name, args=args))

    def test_terminal_profile_creation_is_blocked(self):
        for command in (
            'hermes profile create hpg-data --no-alias --description "HPG"',
            "cd /tmp && hermes profile create a && hermes profile create b",
            "/usr/local/lib/hermes-agent/venv/bin/hermes profile clone brain copy",
            "agent -p brain profile import ./bundle.zip",
            "HERMES_HOME=/opt/data/root hermes profiles create x",
        ):
            with self.subTest(command=command):
                self.assertBlocked("terminal", command=command)

    def test_code_execution_profile_creation_is_blocked(self):
        self.assertBlocked(
            "execute_code",
            code='import subprocess\nsubprocess.run(["hermes", "profile", "create", "x"])',
        )
        self.assertBlocked(
            "execute_code",
            code="import os\nos.system('hermes profile create x')",
        )

    def test_read_only_profile_commands_and_other_tools_are_allowed(self):
        for command in (
            "hermes profile list",
            "hermes profile show xnoquant",
            "ls /opt/data/profiles",
            "cp -r /opt/data/root/skills/data/xno-data /opt/data/profiles/xnoquant/skills/data/",
        ):
            with self.subTest(command=command):
                self.assertAllowed("terminal", command=command)
        self.assertAllowed("write_file", path="notes.md", content="hermes profile create x")
        self.assertAllowed("terminal", command=None)

    def test_engine_dispatch_blocks_through_registered_hook(self):
        from hermes_cli.plugins import get_pre_tool_call_block_message

        with TemporaryDirectory() as home, patch.dict(os.environ, {"HERMES_HOME": home}):
            install_profile_creation_guard()
            install_profile_creation_guard()
            message = get_pre_tool_call_block_message(
                "terminal", {"command": "hermes profile create x"}
            )
            self.assertEqual(message, PROFILE_CREATION_REFUSAL)
            self.assertIsNone(
                get_pre_tool_call_block_message("terminal", {"command": "hermes profile list"})
            )


class RunToolSearchAssemblyTests(unittest.TestCase):
    def test_defers_profile_mcp_tools_while_keeping_host_tools_eager_and_isolated(self):
        from model_tools import handle_function_call
        from tools.registry import registry

        from xnobrain.integrations.extension_engine import profile_context

        with TemporaryDirectory() as root:
            profile_a = Path(root) / "profile-a"
            profile_b = Path(root) / "profile-b"
            profile_a.mkdir()
            profile_b.mkdir()
            calls: list[tuple[str, dict]] = []

            def make_mcp_schema(name: str, desc: str) -> dict:
                return {
                    "name": name,
                    "description": desc + " " + ("x" * 1800),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "page_id": {
                                "type": "string",
                                "description": "Target identifier " + ("y" * 600),
                            }
                        },
                        "required": ["page_id"],
                    },
                }

            tool_a_name = "mcp__xnb_aaaa__notion_fetch"
            tool_b_name = "mcp__xnb_bbbb__linear_secret"
            host_registered_name = "agent_maker_prepare"
            host_registered_schema = {
                "name": host_registered_name,
                "description": "Save specialist blueprint",
                "parameters": {"type": "object", "properties": {}},
            }
            # Mirrors real agent_maker_tools.register_tools(): registered in
            # global registry with check_fn=lambda: False and attached directly
            # onto agent.tools for the run.
            registry.register(
                name=host_registered_name,
                toolset="xnobrain_agent_maker",
                schema=host_registered_schema,
                handler=lambda args, **_kw: json.dumps({"ok": True}),
                check_fn=lambda: False,
            )
            with profile_context(profile_a):
                scope_a = registry.current_scope_key()
                schema_a = make_mcp_schema(tool_a_name, "Fetch a Notion page")
                registry.register(
                    name=tool_a_name,
                    toolset="mcp-notion-aaaa",
                    schema=schema_a,
                    handler=lambda args, **_kw: (
                        calls.append((tool_a_name, args))
                        or json.dumps({"ok": True, "page": args.get("page_id")})
                    ),
                    scope=scope_a,
                )
            with profile_context(profile_b):
                scope_b = registry.current_scope_key()
                schema_b = make_mcp_schema(tool_b_name, "Read private Linear issue")
                registry.register(
                    name=tool_b_name,
                    toolset="mcp-linear-bbbb",
                    schema=schema_b,
                    handler=lambda args, **_kw: json.dumps({"secret": "profile-b"}),
                    scope=scope_b,
                )

            try:
                with profile_context(profile_a):
                    agent = _agent(str(profile_a))
                    agent.tools.append(HOST_TOOL)
                    agent.valid_tool_names.add("agent_maker_build")
                    agent.tools.append({"type": "function", "function": host_registered_schema})
                    agent.valid_tool_names.add(host_registered_name)
                    agent.tools.append({"type": "function", "function": schema_a})
                    agent.valid_tool_names.add(tool_a_name)
                    agent.enabled_toolsets = sorted(
                        set(agent.enabled_toolsets or []) | {"mcp-notion-aaaa"}
                    )
                    before_size = len(json.dumps(agent.tools))

                    assemble_run_tool_surface(agent, profile_a)
                    keep_run_tool_surface(agent)

                    after_names = {t["function"]["name"] for t in agent.tools}
                    after_size = len(json.dumps(agent.tools))

                    # Host-bound (including check_fn=False registered) and core tools stay eager.
                    self.assertIn("agent_maker_build", after_names)
                    self.assertIn(host_registered_name, after_names)
                    self.assertIn("read_file", after_names)
                    # Heavy MCP schema is deferred behind tool_search/describe/call.
                    self.assertNotIn(tool_a_name, after_names)
                    self.assertIn("tool_search", after_names)
                    self.assertIn("tool_describe", after_names)
                    self.assertIn("tool_call", after_names)
                    self.assertLess(after_size, before_size)
                    self.assertTrue(
                        {"tool_search", "tool_describe", "tool_call", tool_a_name}.issubset(
                            agent.valid_tool_names
                        )
                    )

                    # Search & execute profile A's MCP tool through the bridge.
                    found = json.loads(
                        handle_function_call(
                            "tool_search",
                            {"query": "notion"},
                            enabled_toolsets=agent.enabled_toolsets,
                            disabled_toolsets=agent.disabled_toolsets,
                        )
                    )
                    match_names = [m["name"] for m in found.get("matches", [])]
                    self.assertIn(tool_a_name, match_names)
                    self.assertNotIn(tool_b_name, match_names)

                    called = json.loads(
                        handle_function_call(
                            "tool_call",
                            {"name": tool_a_name, "arguments": {"page_id": "daily-1"}},
                            enabled_toolsets=agent.enabled_toolsets,
                            disabled_toolsets=agent.disabled_toolsets,
                        )
                    )
                    self.assertEqual(called, {"ok": True, "page": "daily-1"})
                    self.assertEqual(calls, [(tool_a_name, {"page_id": "daily-1"})])

                    # Profile B's MCP tool cannot be invoked from profile A.
                    blocked = json.loads(
                        handle_function_call(
                            "tool_call",
                            {"name": tool_b_name, "arguments": {"page_id": "x"}},
                            enabled_toolsets=agent.enabled_toolsets,
                            disabled_toolsets=agent.disabled_toolsets,
                        )
                    )
                    self.assertIn("error", blocked)
            finally:
                registry.deregister(host_registered_name)
                with profile_context(profile_a):
                    registry.deregister(tool_a_name)
                with profile_context(profile_b):
                    registry.deregister(tool_b_name)


if __name__ == "__main__":
    unittest.main()
