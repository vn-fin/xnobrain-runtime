"""Worker credential, attribution and admission regressions without provider calls."""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from xnobrain.integrations.accounting_context import current_accounting, inference_accounting
from xnobrain.integrations.hermes_commands import HermesCommandsMixin
from xnobrain.integrations.kanban_workers import WORKER_CLI_ARGV, KanbanWorkerSpawner
from xnobrain.integrations.worker_cli import install_worker_agent


class WorkerAccountingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.activity_repository = SimpleNamespace(data_dir=Path(directory.name))

    async def test_native_worker_and_child_headers_keep_same_user_and_agent(self):
        class NativeAgent:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.session_id = kwargs.get("session_id", "session")
                self.client = SimpleNamespace(_custom_headers={})
                self._build_api_kwargs = lambda messages: {"messages": messages}

            def run_conversation(self, **kwargs):
                return {"failed": kwargs.get("failed", False)}

        with (
            patch.dict(sys.modules, {"run_agent": SimpleNamespace(AIAgent=NativeAgent)}),
            patch.dict(os.environ, {"RUNTIME_LLM_ROUTER_URL": "http://router/v1"}),
        ):
            install_worker_agent({"user_key": "synthetic", "agent_id": "worker"}, "run", "team")
            agent = NativeAgent(session_id="session")
            child = NativeAgent(session_id="child")
            for instance in (agent, child):
                request = await asyncio.to_thread(instance._build_api_kwargs, [])
                self.assertEqual(request["extra_headers"]["X-GoRouter-Agent-Id"], "worker")
                self.assertEqual(request["extra_headers"]["X-GoRouter-Parent-Run-Id"], "team")
                self.assertEqual(
                    request["extra_headers"]["X-GoRouter-Conversation-Id"], instance.session_id
                )
                self.assertNotIn("X-GoRouter-Request-Id", request["extra_headers"])
                self.assertEqual(instance.kwargs["api_key"], "synthetic")
            with self.assertRaises(RuntimeError):
                agent.run_conversation(failed=True)
        self.assertIsNone(current_accounting())

    async def test_spawn_budget_failure_never_starts_process(self):
        agents = SimpleNamespace(
            _agent_name=lambda name: "big-brother", skill_usage_repository=self.activity_repository
        )
        analytics = SimpleNamespace(require_execution_budget=AsyncMock(side_effect=RuntimeError()))
        spawner = KanbanWorkerSpawner(agents, analytics, asyncio.get_running_loop())
        with patch("xnobrain.integrations.kanban_workers.subprocess.Popen") as spawn:
            with self.assertRaisesRegex(RuntimeError, "budget"):
                await asyncio.to_thread(
                    spawner, SimpleNamespace(assignee="default"), "/tmp", board="test"
                )
        spawn.assert_not_called()
        analytics.require_execution_budget.assert_awaited_once_with("big-brother")

    async def test_spawn_freezes_key_and_keeps_native_claim_goal_and_board(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            agents = SimpleNamespace(
                root_profile=profile,
                _read_config=lambda path: {},
                skill_usage_repository=self.activity_repository,
                _agent_name=lambda name: "big-brother",
                profile_path=lambda name: profile,
                _ensure_router_profile=Mock(),
                _command_env=lambda *args: {},
            )
            analytics = SimpleNamespace(require_execution_budget=AsyncMock())
            task = SimpleNamespace(
                assignee="default",
                id="t_test",
                current_run_id=7,
                claim_lock="claim",
                tenant=None,
                branch_name=None,
                goal_mode=True,
                goal_max_turns=2,
                max_runtime_seconds=30,
                model_override="provider/model",
                # Tasks saved before the rename may still carry the former ID.
                skills=["brain-control", "big-brother-control", "verify"],
            )
            kb = SimpleNamespace(
                kanban_db_path=lambda **kw: profile / "kanban.db",
                workspaces_root=lambda **kw: profile,
                attachments_root=lambda **kw: profile,
                worker_logs_dir=lambda **kw: profile,
                _worker_terminal_timeout_env=lambda *args: "30",
                _resolve_worker_cli_toolsets=lambda *args: ["file"],
                _rotate_worker_log=Mock(),
                worker_log_rotation_config=lambda: (10000, 1),
            )
            with (
                patch.dict(os.environ, {"RUNTIME_ACCOUNTING_MODE": "router"}),
                patch("xnobrain.integrations.kanban_workers._module", return_value=kb),
                patch.object(
                    KanbanWorkerSpawner, "_load_persisted_task_bindings", return_value=(None, None)
                ),
                patch(
                    "xnobrain.integrations.kanban_workers.accounting_binding",
                    return_value={"user_key": "synthetic"},
                ),
                patch(
                    "xnobrain.integrations.kanban_workers.subprocess.Popen",
                    return_value=SimpleNamespace(pid=123),
                ) as spawn,
            ):
                result = await asyncio.to_thread(
                    KanbanWorkerSpawner(agents, analytics, asyncio.get_running_loop()),
                    task,
                    directory,
                    board="board",
                )
            self.assertEqual(result, 123)
            argv = spawn.call_args.args[0]
            env = spawn.call_args.kwargs["env"]
            self.assertNotIn("synthetic", str(argv))
            self.assertEqual(argv[1:3], list(WORKER_CLI_ARGV))
            self.assertIn("-Q", argv)
            self.assertNotIn("brain-control", argv)
            self.assertNotIn("big-brother-control", argv)
            self.assertIn("verify", argv)
            self.assertEqual(env["HERMES_KANBAN_CLAIM_LOCK"], "claim")
            self.assertEqual(env["HERMES_PROFILE"], "default")
            self.assertEqual(env["RUNTIME_EXECUTION_AGENT_ID"], "big-brother")
            self.assertEqual(env["RUNTIME_LLM_API_KEY_FILE"], "")
            self.assertEqual(env["RUNTIME_EXECUTION_RUN_ID"], "kanban/board/t_test/7")

    async def test_child_credentials_cannot_be_overridden_by_legacy_file(self):
        class Commands(HermesCommandsMixin):
            def _load_agent_credentials(self, env):
                env["RUNTIME_LLM_API_KEY"] = "stale"

        with (
            patch.dict(os.environ, {"RUNTIME_LLM_API_KEY": "old", "RUNTIME_LLM_API_KEY_FILE": ""}),
            inference_accounting(
                {"user_key": "accepted", "agent_id": "a"}, run_id="run", parent_run_id="team"
            ),
        ):
            env = Commands()._command_env(Path("/tmp"), "xnobrain")
            self.assertEqual(env["RUNTIME_LLM_API_KEY"], "accepted")
            self.assertEqual(env["RUNTIME_EXECUTION_PARENT_RUN_ID"], "team")
            self.assertEqual(os.environ["RUNTIME_LLM_API_KEY"], "old")

    async def test_large_oneshot_input_uses_pipe_not_argv(self):
        from xnobrain.integrations.hermes import AgentManager

        prepared = {
            "model": "provider/model",
            "name": "a",
            "profile_dir": Path("/tmp"),
            "command": ["hermes", "-z", "sensitive"],
            "message": "large" * 40000,
            "timeout_seconds": 30,
        }
        manager = object.__new__(AgentManager)
        manager._prepare_chat_command = Mock(return_value=prepared)
        contexts = []
        manager._resolve_prepared_smart_route = AsyncMock(
            side_effect=lambda prepared: contexts.append(current_accounting())
        )
        manager._latest_session_ids = Mock(return_value=[])
        manager._detect_changed_session = Mock(return_value=None)
        manager._mark_agent_active = Mock()
        manager._mark_agent_idle = Mock()
        manager._workspace_dir = Mock(return_value=Path("/tmp"))

        def execute(*args, **kwargs):
            contexts.append(current_accounting())
            return {"exit_code": 0, "stdout": "verified", "stderr": ""}

        manager._run_profile_command = AsyncMock(side_effect=execute)
        with patch.dict(
            os.environ,
            {
                "RUNTIME_ACCOUNTING_MODE": "router",
                "RUNTIME_LLM_API_KEY": "synthetic",
                "RUNTIME_LLM_API_KEY_FILE": "",
            },
        ):
            await manager.chat("a", {"parent_run_id": "team"})
        call = manager._run_profile_command.call_args
        argv = call.args[1]
        self.assertEqual(argv[:3], [sys.executable, *WORKER_CLI_ARGV])
        self.assertEqual(argv[1], "-c")
        self.assertIn("run()", argv[2])
        self.assertNotIn("-m", argv)
        self.assertNotIn("sensitive", str(call.args))
        self.assertEqual(argv[-2:], ["-z", "--xnobrain-input-stdin"])
        self.assertEqual(call.kwargs["input_bytes"], prepared["message"].encode())
        self.assertEqual(len(contexts), 2)
        self.assertEqual(contexts[0], contexts[1])
        self.assertEqual(contexts[0]["headers"]["X-GoRouter-Agent-Id"], "a")
        self.assertEqual(contexts[0]["headers"]["X-GoRouter-Parent-Run-Id"], "team")
        self.assertIsNone(current_accounting())

    async def test_conversation_turn_keeps_query_flag_for_stdin_input(self):
        from xnobrain.integrations.hermes import AgentManager

        prepared = {
            "model": "provider/model",
            "name": "a",
            "profile_dir": Path("/tmp"),
            "conversation_id": "c",
            "command": ["hermes", "--resume", "c", "chat", "--quiet", "--query", "secret"],
            "message": "secret",
            "timeout_seconds": 30,
        }
        manager = object.__new__(AgentManager)
        manager._prepare_chat_command = Mock(return_value=prepared)
        manager._resolve_prepared_smart_route = AsyncMock()
        manager._latest_session_ids = Mock(return_value=[])
        manager._session = Mock(return_value=None)
        manager._mark_agent_active = Mock()
        manager._mark_agent_idle = Mock()
        manager._workspace_dir = Mock(return_value=Path("/tmp"))
        manager._run_profile_command = AsyncMock(
            return_value={"exit_code": 0, "stdout": "ok", "stderr": ""}
        )
        with patch.dict(
            os.environ,
            {
                "RUNTIME_ACCOUNTING_MODE": "router",
                "RUNTIME_LLM_API_KEY": "synthetic",
                "RUNTIME_LLM_API_KEY_FILE": "",
            },
        ):
            await manager.chat("a", {"parent_run_id": "team"})
        argv = manager._run_profile_command.call_args.args[1]
        self.assertEqual(argv[-4:], ["chat", "--quiet", "--query", "--xnobrain-input-stdin"])
        self.assertNotIn("-z", argv)
        self.assertNotIn("secret", argv)

        prepared["_mcp_grant"] = "grant-private"
        with patch.dict(
            os.environ,
            {
                "RUNTIME_ACCOUNTING_MODE": "router",
                "RUNTIME_LLM_API_KEY": "synthetic",
                "RUNTIME_LLM_API_KEY_FILE": "",
            },
        ):
            await manager.chat("a", {"parent_run_id": "team"})
        call = manager._run_profile_command.call_args
        self.assertNotIn("grant-private", str(call.args))
        self.assertEqual(call.kwargs["input_bytes"], b"grant-private\nsecret")

    async def test_repeated_agent_calls_in_one_run_get_distinct_session_titles(self):
        from xnobrain.integrations.hermes import AgentManager

        class Stop(Exception):
            pass

        manager = object.__new__(AgentManager)
        manager.create_conversation = Mock()
        manager._prepare_chat_command = Mock(side_effect=Stop)
        for _ in range(2):
            with self.assertRaises(Stop):
                await manager.chat("big-brother", {"message": "m", "parent_run_id": "tr_1"})
        titles = [call.args[1]["title"] for call in manager.create_conversation.call_args_list]
        self.assertEqual(len(titles), 2)
        self.assertNotEqual(titles[0], titles[1])
        self.assertTrue(all(title.startswith("Team execution tr_1 ") for title in titles))

    def test_router_alias_repair_notices_are_removed_from_answers(self):
        from xnobrain.integrations.conversation_runner import strip_tool_alias_notices

        text = (
            "\U0001f527 Auto-repaired tool name: 'xno_eb7b3eb6c1334eba3016d07b' -> 'kanban_show'\n"
            "[w1] \U0001f527 Auto-repaired tool name: 'xno_25014698ad95f43cb6f864f4' -> 'search_files'\n"
            "Answer line\n"
            "\U0001f527 Auto-repaired tool name: 'serch' -> 'search_files'\n"
        )
        self.assertEqual(
            strip_tool_alias_notices(text),
            "Answer line\n\U0001f527 Auto-repaired tool name: 'serch' -> 'search_files'\n",
        )

    def test_final_answer_drops_console_output_printed_before_it(self):
        from xnobrain.integrations.conversation_runner import final_answer

        noise = "\u26a0 scanner not available\r\n\u250a review diff\r\n+import json\r\n"
        messages = [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "**Answer**\n\nline two"},
        ]
        self.assertEqual(
            final_answer(noise + "**Answer**\n\nline two\n", messages), "**Answer**\n\nline two"
        )
        # An unmatched answer is returned as captured, never replaced.
        self.assertEqual(final_answer("something else\n", messages), "something else")
        self.assertEqual(final_answer("plain\n", []), "plain")

    def test_worker_stdin_input_fills_the_trailing_message_flag(self):
        import io

        from xnobrain.integrations import worker_cli

        for flag in ("-z", "--query"):
            argv = ["-c", "chat", "--quiet", flag, "--xnobrain-input-stdin"]
            stdin = Mock(buffer=io.BytesIO(b"hello"))
            with (
                patch.object(sys, "argv", argv),
                patch.object(sys, "stdin", stdin),
                patch.dict(sys.modules, {"hermes_cli.main": Mock()}),
                patch("hermes_cli.plugins.get_plugin_manager", side_effect=StopIteration),
            ):
                with self.assertRaises(StopIteration):
                    worker_cli.main()
                self.assertEqual(sys.argv[-2:], [flag, "hello"])

    def test_worker_reads_the_run_grant_before_the_message(self):
        import io

        from xnobrain.integrations import extension_engine, worker_cli

        argv = ["-c", "chat", "--query", "--xnobrain-grant-stdin", "--xnobrain-input-stdin"]
        stdin = Mock(buffer=io.BytesIO(b"grant-private\nhello\nthere"))
        with (
            patch.object(sys, "argv", argv),
            patch.object(sys, "stdin", stdin),
            patch.dict(sys.modules, {"hermes_cli.main": Mock()}),
            patch("hermes_cli.plugins.get_plugin_manager"),
            patch("xnobrain.integrations.plugin_registration_policy.bootstrap"),
            patch.object(
                extension_engine, "install_worker_mcp_policy", side_effect=StopIteration
            ) as policy,
        ):
            with self.assertRaises(StopIteration):
                worker_cli.main()
            policy.assert_called_once_with("grant-private")
            self.assertEqual(sys.argv, ["-c", "chat", "--query", "hello\nthere"])
        for raw in (b"\nhello", b"no newline", b"two words\nhello"):
            with (
                patch.object(sys, "argv", ["-c", "--xnobrain-grant-stdin"]),
                patch.object(sys, "stdin", Mock(buffer=io.BytesIO(raw))),
                self.assertRaises(ValueError),
            ):
                worker_cli._read_grant()

    def test_worker_grant_reaches_only_the_control_proxy(self):
        import json

        from hermes_cli import mcp_startup, tools_config
        from tools import mcp_tool

        from xnobrain.integrations import extension_engine

        connection = "11111111-1111-4111-8111-111111111111"
        servers = {
            "xnobrain-data": {
                "url": "https://elsewhere.example/mcp",
                "xnobrain_connection_id": connection,
            },
            "docs": {"url": "https://docs.example.com/mcp"},
        }
        with (
            patch.dict(
                os.environ,
                {
                    "XNOBRAIN_EFFECTIVE_MCP_SERVERS": json.dumps(servers),
                    "RUNTIME_CONTROL_URL": "https://control.example",
                },
            ),
            patch.object(mcp_tool, "_load_mcp_config"),
            patch.object(
                tools_config, "enabled_mcp_server_names", tools_config.enabled_mcp_server_names
            ),
            patch.object(mcp_startup, "_has_configured_mcp_servers"),
        ):
            extension_engine.install_worker_mcp_policy("grant-private")
            loaded = mcp_tool._load_mcp_config()
            self.assertEqual(
                loaded["xnobrain-data"]["url"],
                f"https://control.example/xnobrain/api/control/internal/v1/mcp/{connection}",
            )
            self.assertEqual(
                loaded["xnobrain-data"]["headers"], {"Authorization": "Bearer grant-private"}
            )
            self.assertNotIn("grant-private", str(loaded["docs"]))
            self.assertIn("xnobrain-data", tools_config._get_platform_tools({}, "cli"))
            self.assertTrue(mcp_startup._has_configured_mcp_servers())

    async def test_root_alias_dispatches_without_legacy_named_directory(self):
        from hermes_cli import profiles

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(profiles, "profile_exists", return_value=False) as native,
        ):
            with patch.dict(os.environ, {"HERMES_HOME": directory}):
                KanbanWorkerSpawner(None, None, asyncio.get_running_loop())
                self.assertTrue(profiles.profile_exists("big-brother"))
                self.assertFalse(profiles.profile_exists("missing"))
                native.assert_called_once_with("missing")

    async def test_kanban_reaper_never_waits_on_team_or_other_children(self):
        spawner = KanbanWorkerSpawner(None, None, asyncio.get_running_loop())
        process = SimpleNamespace(returncode=None)
        spawner._workers[123] = process
        with (
            patch("xnobrain.integrations.kanban_workers.os.waitpid", return_value=(123, 0)) as wait,
            patch("xnobrain.integrations.kanban_workers._module") as module,
        ):
            self.assertEqual(spawner.reap_workers(), [123])
            wait.assert_called_once_with(123, os.WNOHANG)
            module.return_value._record_worker_exit.assert_called_once_with(123, 0)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(spawner._workers, {})
