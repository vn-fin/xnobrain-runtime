"""Tests for default Brain workspace tools: active agent editing and task/folder management."""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from xnobrain.integrations.brain_workspace_tools import TOOLSET, bind_run, install_tools
from xnobrain.tests import test_agent_blueprints as fixtures
from xnobrain.trusted_context import TrustedRequestContext


class BrainWorkspaceToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        fixtures.AgentBlueprintTests.setUp(self)
        self.service.router.list_models = AsyncMock(
            return_value={
                "default_model": "cc/claude-sonnet-5-5",
                "data": [
                    {"id": "cc/claude-sonnet-5-5", "provider": "claude"},
                    {"id": "cx/gpt-5.4", "provider": "codex"},
                ],
            }
        )

    tearDown = fixtures.AgentBlueprintTests.tearDown

    def scope(self):
        trusted = TrustedRequestContext("user:kim")
        session = self.service.create_conversation("big-brother", {}, trusted)["id"]
        run = {
            "id": "run_" + "b" * 32,
            "agent_id": "big-brother",
            "conversation_id": session,
            "status": "running",
            "actor_user_id": trusted.subject,
            "actor_tenant_id": "",
            "ownership_context": self.service._personal_context(),
        }
        self.service.repository.put_conversation_run(run)
        return trusted, session, run

    async def dispatch(self, tool: str, args: dict, session: str) -> dict:
        from hermes_constants import hermes_home_key
        from tools.registry import registry

        scope = hermes_home_key(self.service.config.root_profile)
        entry = registry.get_entry(tool, scope=scope)
        self.assertIsNotNone(entry, f"tool {tool} not registered in profile scope")
        raw = await asyncio.to_thread(entry.handler, args, session_id=session)
        return json.loads(raw)

    async def test_inspect_and_edit_active_agent_directly(self) -> None:
        created = self.service.create_agent(
            {
                "display_name": "Analyst One",
                "description": "Initial summary",
                "model": "cc/claude-sonnet-5-5",
            }
        )
        agent_id = created["id"]
        trusted, session, run = self.scope()
        with bind_run(self.service.brain_workspace, "big-brother", session, run["id"], trusted):
            parent = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=[])
            child = SimpleNamespace(
                tools=[], valid_tool_names=set(), enabled_toolsets=[], _delegate_depth=1
            )
            install_tools(parent, session, self.service.config.root_profile)
            install_tools(child, session, self.service.config.root_profile)
            self.assertEqual(len(parent.tools), 8)
            self.assertIn(TOOLSET, parent.enabled_toolsets)
            self.assertEqual(child.tools, [])

            listed = await self.dispatch("brain_agent_inspect", {}, session)
            self.assertTrue(listed["success"], listed)
            self.assertIn(agent_id, [item["id"] for item in listed["data"]["agents"]])

            updated = await self.dispatch(
                "brain_agent_update",
                {
                    "agent_id": agent_id,
                    "display_name": "Analyst Prime",
                    "description": "Updated deep research analyst",
                    "model": "cx/gpt-5.4",
                    "reasoning_effort": "high",
                    "soul": "# Analyst Prime\nBe precise and concise.",
                    "agents_instructions": "# Instructions\nAlways cite data.",
                },
                session,
            )
            self.assertTrue(updated["success"], updated)
            agent = updated["data"]["agent"]
            self.assertEqual(agent["display_name"], "Analyst Prime")
            self.assertEqual(agent["description"], "Updated deep research analyst")
            self.assertEqual(agent["config"]["model"], "cx/gpt-5.4")
            self.assertIn("Be precise and concise.", agent["soul"])
            self.assertIn("Always cite data.", agent["agents_instructions"])

            inspected = await self.dispatch("brain_agent_inspect", {"agent_id": agent_id}, session)
            self.assertTrue(inspected["success"], inspected)
            self.assertEqual(inspected["data"]["agent"]["display_name"], "Analyst Prime")
            self.assertIn("Always cite data.", inspected["data"]["agent"]["agents_instructions"])

            bad_model = await self.dispatch(
                "brain_agent_update",
                {"agent_id": agent_id, "model": "unknown/not-real"},
                session,
            )
            self.assertFalse(bad_model["success"])
            self.assertEqual(bad_model["error"]["code"], "brain_workspace_model_unavailable")

    async def test_manage_task_folders_and_tasks_end_to_end(self) -> None:
        worker = self.service.create_agent(
            {"display_name": "Research Worker", "model": "cc/claude-sonnet-5-5"}
        )
        trusted, session, run = self.scope()
        with bind_run(self.service.brain_workspace, "big-brother", session, run["id"], trusted):
            parent = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=[])
            install_tools(parent, session, self.service.config.root_profile)

            missing_folder = await self.dispatch(
                "brain_task_save",
                {
                    "name": "Ungrouped Task Attempt",
                    "members": [{"agent_id": worker["id"], "role": "researcher"}],
                },
                session,
            )
            self.assertFalse(missing_folder["success"])
            self.assertEqual(missing_folder["error"]["code"], "invalid_brain_workspace_request")

            unknown_folder = await self.dispatch(
                "brain_task_save",
                {
                    "name": "Bad Folder Task Attempt",
                    "folder_id": "folder_does_not_exist",
                    "members": [{"agent_id": worker["id"], "role": "researcher"}],
                },
                session,
            )
            self.assertFalse(unknown_folder["success"])
            self.assertEqual(unknown_folder["error"]["code"], "task_folder_not_found")

            folder_res = await self.dispatch(
                "brain_task_folder_save", {"name": "Market Ops"}, session
            )
            self.assertTrue(folder_res["success"], folder_res)
            folder_id = folder_res["data"]["folder"]["id"]

            folder_two_res = await self.dispatch(
                "brain_task_folder_save", {"name": "Research Ops"}, session
            )
            self.assertTrue(folder_two_res["success"], folder_two_res)
            folder_two_id = folder_two_res["data"]["folder"]["id"]

            brain_in_members = await self.dispatch(
                "brain_task_save",
                {
                    "name": "Invalid Brain Member Task",
                    "folder_id": folder_id,
                    "members": [{"agent_id": "big-brother", "role": "lead"}],
                },
                session,
            )
            self.assertFalse(brain_in_members["success"])
            self.assertEqual(brain_in_members["error"]["code"], "brain_not_allowed_in_team")

            brain_orchestrator = await self.dispatch(
                "brain_task_save",
                {
                    "name": "Invalid Brain Lead Task",
                    "folder_id": folder_id,
                    "orchestrator_id": "big-brother",
                    "members": [{"agent_id": worker["id"], "role": "researcher"}],
                },
                session,
            )
            self.assertFalse(brain_orchestrator["success"])
            self.assertEqual(brain_orchestrator["error"]["code"], "brain_not_allowed_in_team")

            no_specialists = await self.dispatch(
                "brain_task_save",
                {
                    "name": "Empty Specialist Team",
                    "folder_id": folder_id,
                    "members": [],
                },
                session,
            )
            self.assertFalse(no_specialists["success"])
            self.assertEqual(no_specialists["error"]["code"], "team_requires_specialist_member")

            created = await self.dispatch(
                "brain_task_save",
                {
                    "name": "Daily Market Brief",
                    "description": "Collect and synthesize daily market news",
                    "folder_id": folder_id,
                    "members": [{"agent_id": worker["id"], "role": "researcher"}],
                    "workflow": [
                        {
                            "id": "gather",
                            "task": "Gather top market headlines",
                            "agent_id": worker["id"],
                        }
                    ],
                },
                session,
            )
            self.assertTrue(created["success"], created)
            self.assertTrue(created["data"]["created"])
            task = created["data"]["task"]
            self.assertEqual(task["name"], "Daily Market Brief")
            self.assertEqual(task["folder_id"], folder_id)
            self.assertEqual(task["orchestrator_id"], worker["id"])
            self.assertEqual([b["id"] for b in task["bundled_agents"]], [worker["id"]])

            clear_folder = await self.dispatch(
                "brain_task_save",
                {"task_id": task["id"], "name": "Daily Market Brief v2", "folder_id": ""},
                session,
            )
            self.assertFalse(clear_folder["success"])
            self.assertEqual(clear_folder["error"]["code"], "invalid_brain_workspace_request")

            updated = await self.dispatch(
                "brain_task_save",
                {
                    "task_id": task["id"],
                    "name": "Daily Market Brief v2",
                    "folder_id": folder_two_id,
                },
                session,
            )
            self.assertTrue(updated["success"], updated)
            self.assertFalse(updated["data"]["created"])
            self.assertEqual(updated["data"]["task"]["name"], "Daily Market Brief v2")
            self.assertEqual(updated["data"]["task"].get("folder_id"), folder_two_id)
            self.assertEqual(len(updated["data"]["task"]["members"]), 1)

            listed = await self.dispatch("brain_task_list", {}, session)
            self.assertTrue(listed["success"], listed)
            self.assertEqual(len(listed["data"]["tasks"]), 1)
            self.assertEqual(len(listed["data"]["folders"]), 2)

            deleted_task = await self.dispatch(
                "brain_task_delete", {"task_id": task["id"]}, session
            )
            self.assertTrue(deleted_task["success"], deleted_task)
            self.assertTrue(deleted_task["data"]["deleted"])

            deleted_folder = await self.dispatch(
                "brain_task_folder_delete", {"folder_id": folder_id}, session
            )
            self.assertTrue(deleted_folder["success"], deleted_folder)
            self.assertTrue(deleted_folder["data"]["deleted"])

            deleted_folder_two = await self.dispatch(
                "brain_task_folder_delete", {"folder_id": folder_two_id}, session
            )
            self.assertTrue(deleted_folder_two["success"], deleted_folder_two)
            self.assertTrue(deleted_folder_two["data"]["deleted"])

    async def test_brain_task_run_executes_team_and_emits_worker_events(self) -> None:
        fetcher = self.service.create_agent(
            {"display_name": "Data Fetcher", "model": "cc/claude-sonnet-5-5"}
        )
        writer = self.service.create_agent({"display_name": "Report Writer", "model": "cx/gpt-5.4"})
        trusted, session, run = self.scope()
        emitted: list[tuple[str, dict]] = []

        def on_progress(event_type, tool_name, preview, args, **kwargs):
            emitted.append((event_type, kwargs))

        calls: list[str] = []

        async def fake_chat(agent_id, request):
            calls.append(agent_id)
            if agent_id == fetcher["id"]:
                return {
                    "response": "FPT closed at 142.0k.",
                    "conversation_id": "conv-fetcher-1",
                    "exit_code": 0,
                }
            return {
                "response": "Report: FPT shows strong momentum at 142.0k.",
                "conversation_id": "conv-writer-1",
                "exit_code": 0,
            }

        self.service.agents.chat = AsyncMock(side_effect=fake_chat)
        with bind_run(
            self.service.brain_workspace,
            "big-brother",
            session,
            run["id"],
            trusted,
            tool_progress_callback=on_progress,
        ):
            install_tools(
                SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=[]),
                session,
                self.service.config.root_profile,
            )
            folder = await self.dispatch("brain_task_folder_save", {"name": "Equities"}, session)
            folder_id = folder["data"]["folder"]["id"]
            saved = await self.dispatch(
                "brain_task_save",
                {
                    "name": "FPT Analysis",
                    "folder_id": folder_id,
                    "members": [
                        {"agent_id": fetcher["id"], "role": "fetcher"},
                        {"agent_id": writer["id"], "role": "writer"},
                    ],
                    "workflow": [
                        {"id": "fetch", "task": "Fetch FPT", "agent_id": fetcher["id"]},
                        {
                            "id": "write",
                            "task": "Write FPT report",
                            "agent_id": writer["id"],
                            "needs": ["fetch"],
                        },
                    ],
                },
                session,
            )
            team = saved["data"]["task"]
            self.assertEqual(team["orchestrator_id"], writer["id"])

            run_res = await self.dispatch(
                "brain_task_run",
                {"task_id": team["id"], "prompt": "Analyze FPT today"},
                session,
            )
            self.assertTrue(run_res["success"], run_res)
            data = run_res["data"]
            self.assertEqual(data["status"], "completed")
            self.assertIn("142.0k", data["final_output"])
            self.assertEqual(calls, [fetcher["id"], writer["id"]])
            self.assertEqual(len(data["steps"]), 2)
            self.assertEqual(len(data["workers"]), 2)

            completed_events = [kw for evt, kw in emitted if evt == "subagent.complete"]
            self.assertEqual(len(completed_events), 2)
            self.assertEqual(completed_events[0]["agent_id"], fetcher["id"])
            self.assertEqual(completed_events[0]["subagent_id"], "Data Fetcher")
            self.assertEqual(completed_events[0]["child_session_id"], "conv-fetcher-1")
            self.assertEqual(completed_events[1]["agent_id"], writer["id"])
            self.assertEqual(completed_events[1]["subagent_id"], "Report Writer")
            self.assertEqual(completed_events[1]["child_session_id"], "conv-writer-1")

    async def test_rejects_non_brain_or_unbound_sessions(self) -> None:
        trusted, session, run = self.scope()
        with self.assertRaises(Exception) as exc_info:
            with bind_run(self.service.brain_workspace, "other-agent", session, run["id"], trusted):
                pass
        self.assertEqual(
            getattr(exc_info.exception, "code", None), "brain_workspace_authority_required"
        )


if __name__ == "__main__":
    unittest.main()
