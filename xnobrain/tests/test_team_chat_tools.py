"""Tests for direct Team chat tools, guidance, and cross-profile child ownership."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from xnobrain.integrations.team_chat_tools import TOOLSET, bind_run, install_tools
from xnobrain.tests import test_agent_blueprints as fixtures
from xnobrain.trusted_context import TrustedRequestContext


class TeamChatToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        fixtures.AgentBlueprintTests.setUp(self)

    tearDown = fixtures.AgentBlueprintTests.tearDown

    async def dispatch(self, tool: str, args: dict, profile_dir, session: str) -> dict:
        from hermes_constants import hermes_home_key
        from tools.registry import registry

        scope = hermes_home_key(profile_dir)
        entry = registry.get_entry(tool, scope=scope)
        self.assertIsNotNone(entry, f"tool {tool} not registered in profile scope")
        raw = await asyncio.to_thread(entry.handler, args, session_id=session)
        return json.loads(raw)

    def _create_team_and_session(self):
        fetcher = self.service.create_agent(
            {"display_name": "FPT Price Fetcher", "model": "cc/claude-haiku-5-5"}
        )
        analyst = self.service.create_agent(
            {"display_name": "FPT Stock Analyst", "model": "cc/claude-sonnet-5-5"}
        )
        folder = self.service.task_folders.create_folder(
            TrustedRequestContext("user:an"), {"name": "Stocks"}
        )["folder"]
        team = self.service.create_team(
            {
                "name": "Phân tích cổ phiếu FPT",
                "orchestrator_id": analyst["id"],
                "folder_id": folder["id"],
                "members": [
                    {"agent_id": fetcher["id"], "role": "fetcher", "allowed_tools": ["web"]},
                    {"agent_id": analyst["id"], "role": "analyst", "allowed_tools": []},
                ],
                "workflow": [
                    {
                        "id": "fetch-price",
                        "task": "Fetch live FPT market price",
                        "agent_id": fetcher["id"],
                    },
                    {
                        "id": "write-report",
                        "task": "Analyze and write report",
                        "agent_id": analyst["id"],
                        "needs": ["fetch-price"],
                    },
                ],
            }
        )
        trusted = TrustedRequestContext("user:an")
        session = self.service.create_conversation(analyst["id"], {"team_id": team["id"]}, trusted)[
            "id"
        ]
        run = {
            "id": "run_" + "c" * 32,
            "agent_id": analyst["id"],
            "conversation_id": session,
            "status": "running",
            "actor_user_id": trusted.subject,
            "actor_tenant_id": "",
            "ownership_context": self.service._personal_context(),
        }
        self.service.repository.put_conversation_run(run)
        profile_dir = self.service.repository.live_profile_path(analyst["id"])
        return fetcher, analyst, team, session, run, profile_dir

    async def test_team_run_workflow_and_call_member(self) -> None:
        fetcher, analyst, team, session, run, profile_dir = self._create_team_and_session()
        guidance = self.service.team_chat.build_guidance(team["id"], analyst["id"])
        self.assertIsNotNone(guidance)
        self.assertIn(team["name"], guidance or "")
        self.assertIn("FPT Price Fetcher", guidance or "")
        self.assertIn("team_run_workflow", guidance or "")
        self.assertIn("team_call_member", guidance or "")

        emitted: list[tuple[str, dict]] = []

        def on_progress(event_type, tool_name, preview, args, **kwargs):
            emitted.append((event_type, kwargs))

        async def fake_chat(agent_id, request):
            if agent_id == fetcher["id"]:
                return {
                    "response": "FPT 143.5k volume 3.2M",
                    "conversation_id": "ses-fetch-9",
                    "exit_code": 0,
                }
            return {
                "response": "FPT BUY rating based on 143.5k",
                "conversation_id": "ses-write-9",
                "exit_code": 0,
            }

        self.service.agents.chat = AsyncMock(side_effect=fake_chat)
        with bind_run(
            self.service.team_chat,
            analyst["id"],
            session,
            run["id"],
            team["id"],
            tool_progress_callback=on_progress,
        ):
            parent = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=[])
            child = SimpleNamespace(
                tools=[], valid_tool_names=set(), enabled_toolsets=[], _delegate_depth=1
            )
            install_tools(parent, session, profile_dir)
            install_tools(child, session, profile_dir)
            self.assertEqual(len(parent.tools), 2)
            self.assertIn(TOOLSET, parent.enabled_toolsets)
            self.assertEqual(child.tools, [])

            wf_res = await self.dispatch(
                "team_run_workflow",
                {"task": "Phân tích FPT hôm nay"},
                profile_dir,
                session,
            )
            self.assertTrue(wf_res["success"], wf_res)
            self.assertEqual(wf_res["data"]["status"], "completed")
            self.assertIn("143.5k", wf_res["data"]["final_output"])
            self.assertEqual(len(wf_res["data"]["workers"]), 2)
            self.assertEqual(wf_res["data"]["workers"][0]["agent_id"], fetcher["id"])
            self.assertEqual(wf_res["data"]["workers"][0]["subagent_id"], "FPT Price Fetcher")

            member_res = await self.dispatch(
                "team_call_member",
                {"agent_id": fetcher["id"], "task": "Re-check FPT foreign volume"},
                profile_dir,
                session,
            )
            self.assertTrue(member_res["success"], member_res)
            self.assertEqual(member_res["data"]["agent_id"], fetcher["id"])
            self.assertEqual(member_res["data"]["status"], "completed")

            brain_reject = await self.dispatch(
                "team_call_member",
                {"agent_id": "big-brother", "task": "Help"},
                profile_dir,
                session,
            )
            self.assertFalse(brain_reject["success"])
            self.assertEqual(brain_reject["error"]["code"], "brain_not_allowed_in_team")

            stranger_reject = await self.dispatch(
                "team_call_member",
                {"agent_id": "unknown-agent", "task": "Help"},
                profile_dir,
                session,
            )
            self.assertFalse(stranger_reject["success"])
            self.assertEqual(stranger_reject["error"]["code"], "invalid_team_member")

        starts = [kw for evt, kw in emitted if evt == "subagent.start"]
        completes = [kw for evt, kw in emitted if evt == "subagent.complete"]
        self.assertEqual(len(starts), 3)
        self.assertEqual(len(completes), 3)
        self.assertEqual(len({item["child_run_id"] for item in completes}), 3)

    async def test_cross_profile_child_ownership_stored_in_member_profile(self) -> None:
        fetcher, analyst, team, session, run, _ = self._create_team_and_session()
        child_session = self.service.agents._create_session(
            self.service.repository.live_profile_path(fetcher["id"]),
            "ses_cross_profile_1",
            model="cc/claude-haiku-5-5",
            title="Fetcher step",
        )
        del child_session

        self.service.conversation_runs._append(
            run,
            {
                "event": "message",
                "data": {
                    "event": "delegation.worker.started",
                    "child_run_id": f"{run['id']}:team:abc:fetch-price",
                    "agent_id": fetcher["id"],
                    "subagent_id": "FPT Price Fetcher",
                    "child_session_id": "ses_cross_profile_1",
                    "task_index": 0,
                    "goal": "Fetch FPT price",
                },
            },
        )
        member_ctx = self.service.repository.get_conversation_context(
            self.service.repository.live_profile_path(fetcher["id"]),
            "ses_cross_profile_1",
        )
        self.assertEqual(member_ctx["agent_id"], fetcher["id"])
        self.assertEqual(member_ctx["actor_user_id"], "user:an")
        self.assertEqual(member_ctx["parent_conversation_id"], session)

    def test_worker_cli_and_run_admission_import_without_circular_error(self) -> None:
        runtime_root = str(Path(__file__).resolve().parents[2])
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import xnobrain.integrations.worker_cli, xnobrain.integrations.run_admission",
            ],
            cwd=runtime_root,
            env={**os.environ, "PYTHONPATH": runtime_root},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"cold import failed: stderr={completed.stderr!r} stdout={completed.stdout!r}",
        )


if __name__ == "__main__":
    unittest.main()
