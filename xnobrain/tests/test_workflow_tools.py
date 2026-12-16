"""Tests for native Big Brother personal workflow tools."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from xnobrain.defaults import BRAIN_AGENT_ID
from xnobrain.integrations import workflow_tools
from xnobrain.repositories.base import StoreError


class _FakeWorkflowPlatform:
    def __init__(self) -> None:
        self.teams: dict[str, dict[str, Any]] = {}
        self.seq = 0
        self.agents = [
            {"id": BRAIN_AGENT_ID, "display_name": "Brain"},
            {"id": "analyst-1", "display_name": "Chuyên viên phân tích"},
            {"id": "writer-1", "display_name": "Biên tập viên"},
            {"id": "clone-9a8b7c6d", "display_name": "Chuyên viên phân tích"},
            {"id": "hidden-agent", "display_name": "Hidden", "kind": "workflow_clone"},
        ]

    def list_agents(self) -> list[dict[str, Any]]:
        return list(self.agents)

    def list_teams(self) -> list[dict[str, Any]]:
        return list(self.teams.values())

    def get_team(self, team_id: str) -> dict[str, Any]:
        team = self.teams.get(team_id)
        if team is None:
            raise StoreError("team not found", status=404, code="not_found")
        return dict(team)

    def create_team(self, body: dict[str, Any]) -> dict[str, Any]:
        self.seq += 1
        team_id = f"team_{self.seq}"
        saved = {"id": team_id, **body}
        self.teams[team_id] = saved
        return dict(saved)

    def update_team(self, team_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if team_id not in self.teams:
            raise StoreError("team not found", status=404, code="not_found")
        saved = {"id": team_id, **body}
        self.teams[team_id] = saved
        return dict(saved)


class TestWorkflowTools(unittest.TestCase):
    def setUp(self) -> None:
        self.platform = _FakeWorkflowPlatform()
        self.platform.teams["frozen_1"] = {
            "id": "frozen_1",
            "name": "Bản tin sáng · v1",
            "description": "[xnobrain:v2-frozen:wf_1:v1]\nFrozen department copy",
            "orchestrator_id": BRAIN_AGENT_ID,
            "members": [{"agent_id": "analyst-1", "role": "analyst-1", "enabled": True}],
            "workflow": [{"id": "step_1", "task": "Tổng hợp", "agent_id": "analyst-1"}],
            "enabled": True,
        }

    def test_create_list_and_update_personal_workflow(self) -> None:
        session_id = "sess-wf-1"
        with workflow_tools.bind_run(self.platform, BRAIN_AGENT_ID, session_id) as bound:
            self.assertTrue(bound)

            # 1. List hides frozen Control copies and returns local agents.
            listed = json.loads(
                workflow_tools.call("xnobrain_workflow_list", {}, session_id=session_id)
            )
            self.assertTrue(listed["success"])
            self.assertEqual(listed["data"]["workflows"], [])
            agent_ids = {item["id"] for item in listed["data"]["available_agents"]}
            self.assertEqual(agent_ids, {BRAIN_AGENT_ID, "analyst-1", "writer-1"})

            # 2. Unknown agent ID is rejected cleanly.
            bad = json.loads(
                workflow_tools.call(
                    "xnobrain_workflow_create",
                    {
                        "name": "Sai agent",
                        "agents": ["missing-agent"],
                        "steps": [{"task": "Bước 1", "agent_id": "missing-agent"}],
                    },
                    session_id=session_id,
                )
            )
            self.assertFalse(bad["success"])
            self.assertEqual(bad["error"]["code"], "unknown_agent")

            # 3. Create valid personal workflow with auto-generated step IDs.
            created = json.loads(
                workflow_tools.call(
                    "xnobrain_workflow_create",
                    {
                        "name": "Lọc giao dịch khối ngoại",
                        "description": "Kéo khối ngoại 5 phiên và xuất tóm tắt",
                        "agents": ["analyst-1", "writer-1"],
                        "steps": [
                            {"task": "Kéo dữ liệu mua bán ròng 5 phiên", "agent_id": "analyst-1"},
                            {
                                "task": "Tóm tắt top 10 mã và xuất báo cáo",
                                "agent_id": "writer-1",
                                "needs": ["step_1"],
                            },
                        ],
                        "synthesis_instruction": "Trình bày ngắn gọn theo ngành",
                    },
                    session_id=session_id,
                )
            )
            self.assertTrue(created["success"], created)
            wf = created["data"]["workflow"]
            self.assertEqual(wf["id"], "team_1")
            self.assertEqual(wf["agents"], ["analyst-1", "writer-1"])
            self.assertEqual([s["id"] for s in wf["steps"]], ["step_1", "step_2"])
            self.assertEqual(wf["steps"][1]["needs"], ["step_1"])
            self.assertIn("Giao việc -> Quy trình", created["data"]["next_step"])

            # 4. List now shows the created personal workflow while still hiding frozen_1.
            listed_after = json.loads(
                workflow_tools.call("xnobrain_workflow_list", {}, session_id=session_id)
            )
            self.assertEqual([w["id"] for w in listed_after["data"]["workflows"]], ["team_1"])

            # 5. Partial update preserves steps and updates name/description.
            updated = json.loads(
                workflow_tools.call(
                    "xnobrain_workflow_update",
                    {
                        "workflow_id": "team_1",
                        "name": "Lọc giao dịch khối ngoại theo ngành",
                    },
                    session_id=session_id,
                )
            )
            self.assertTrue(updated["success"], updated)
            self.assertEqual(
                updated["data"]["workflow"]["name"],
                "Lọc giao dịch khối ngoại theo ngành",
            )
            self.assertEqual(len(updated["data"]["workflow"]["steps"]), 2)

            # 6. Frozen department copy cannot be modified.
            frozen_err = json.loads(
                workflow_tools.call(
                    "xnobrain_workflow_update",
                    {"workflow_id": "frozen_1", "name": "Hacked"},
                    session_id=session_id,
                )
            )
            self.assertFalse(frozen_err["success"])
            self.assertEqual(frozen_err["error"]["code"], "frozen_workflow_read_only")

    def test_authority_and_subagent_isolation(self) -> None:
        # Unbound session is rejected.
        unbound = json.loads(
            workflow_tools.call("xnobrain_workflow_list", {}, session_id="unknown-sess")
        )
        self.assertFalse(unbound["success"])
        self.assertEqual(unbound["error"]["code"], "workflow_authority_required")

        # Specialist profile does not bind workflow tools.
        with workflow_tools.bind_run(self.platform, "analyst-1", "sess-spec") as bound:
            self.assertFalse(bound)

        # Top-level Big Brother gets tools; delegated subagent does not.
        with workflow_tools.bind_run(self.platform, BRAIN_AGENT_ID, "sess-bb") as bound:
            self.assertTrue(bound)
            root_agent = SimpleNamespace(tools=[], valid_tool_names=set(), _delegate_depth=0)
            sub_agent = SimpleNamespace(tools=[], valid_tool_names=set(), _delegate_depth=1)
            workflow_tools.install_tools(root_agent, "sess-bb")
            workflow_tools.install_tools(sub_agent, "sess-bb")
            self.assertEqual(
                root_agent.valid_tool_names,
                {
                    "xnobrain_workflow_list",
                    "xnobrain_workflow_create",
                    "xnobrain_workflow_update",
                },
            )
            self.assertEqual(sub_agent.valid_tool_names, set())

    def test_brain_skill_documents_workflow_and_kanban_targets(self) -> None:
        skill_path = (
            Path(__file__).resolve().parents[1] / "assets" / "skills" / "brain-control" / "SKILL.md"
        )
        content = skill_path.read_text(encoding="utf-8")
        for token in (
            "xnobrain_workflow_list",
            "xnobrain_workflow_create",
            "xnobrain_workflow_update",
            "xnobrain-brain-tasks",
        ):
            self.assertIn(token, content)


class TestWorkflowCatalog(unittest.TestCase):
    def test_signed_scope_only_for_personal_chat(self):
        from unittest.mock import patch

        from xnobrain import trusted_context as tc

        headers = {
            tc.TRUSTED_SUBJECT_HEADER: "me",
            tc.TRUSTED_TENANT_HEADER: "tenant",
            "x-xnobrain-workflow-org": "org1",
        }
        req = SimpleNamespace(
            headers=headers, url=SimpleNamespace(path="/sessions/c/runs", query=""), method="POST"
        )
        with patch.dict("os.environ", RUNTIME_INTERNAL_SERVICE_TOKEN="test"):
            self.assertFalse(tc.from_request(req).workflow_catalog_org)
            headers[tc.TRUSTED_SIGNATURE_HEADER] = tc.principal_signature(
                "test", "me", "tenant", ""
            )
            self.assertEqual(tc.from_request(req).workflow_catalog_org, "org1")
            req.method = "GET"
            self.assertFalse(tc.from_request(req).workflow_catalog_org)

    def test_discovery_fetches_without_hermes_tool_search(self):
        from unittest.mock import patch

        prompt = workflow_tools.discovery_prompt
        with patch.object(workflow_tools, "_organization_page") as page:
            page.return_value = {
                "organization_status": "ok",
                "organization_workflows": [{"name": "Báo cáo sáng", "status": "returned"}],
                "next_cursor": "",
            }
            prompt("missing", "Quy trình")
            with workflow_tools.bind_run(
                _FakeWorkflowPlatform(), BRAIN_AGENT_ID, "chat", organization="org1"
            ):
                prompt("chat", "Xin chào")
                page.assert_not_called()
                result = prompt("chat", "Lấy được những quy trình trong giao việc không?")
                self.assertIn("Báo cáo sáng", result)
                self.assertIn("returned", result)
                self.assertEqual(page.call_args.args[0], "org1")
                page.return_value = {"organization_status": "unavailable"}
                self.assertIn("lookup failed", prompt("chat", "liệt kê workflow"))
                self.assertNotIn("Báo cáo sáng", prompt("chat", "quy trinh"))

    def test_session_search_and_unavailable(self):
        from unittest.mock import patch

        import httpx

        platform = _FakeWorkflowPlatform()
        platform.create_team({"name": "Bản tin cá nhân"})
        platform.create_team({"name": "Bản tin ẩn", "description": "[xnobrain:v2-frozen:hidden]"})

        def call(**args):
            return json.loads(
                workflow_tools.call("xnobrain_workflow_list", args, session_id="scope")
            )

        with (
            patch.dict(
                "os.environ",
                RUNTIME_INTERNAL_SERVICE_TOKEN="secret",
                RUNTIME_CONTROL_URL="http://control",
                RUNTIME_WORKSPACE_ID="ws",
            ),
            patch.object(httpx, "get") as get,
        ):
            with workflow_tools.bind_run(platform, BRAIN_AGENT_ID, "scope", organization="org1"):
                get.return_value.json.return_value = {
                    "success": True,
                    "data": {
                        "items": [
                            {
                                "id": "wf1",
                                "name": "Bản tin sáng",
                                "status": "active",
                                "draft": "private",
                            }
                        ],
                        "next_cursor": "page2",
                    },
                }
                page = call(query="bản tin")["data"]
                self.assertEqual(len(page["workflows"]), 1)
                self.assertEqual(page["organization_status"], "ok")
                self.assertEqual(page["organization_workflows"][0]["name"], "Bản tin sáng")
                self.assertNotIn("private", str(page))
                self.assertEqual(page["next_cursor"], "page2")
                self.assertTrue(
                    get.call_args.args[0].endswith("/organizations/org1/brain/workflows")
                )
                self.assertEqual(get.call_args.kwargs["headers"]["X-XNOBrain-Workspace-ID"], "ws")
                self.assertFalse(call(organization_id="org2")["success"])
                get.side_effect = httpx.ReadTimeout("secret")
                partial = call(cursor="page2")["data"]
                self.assertEqual(get.call_args.kwargs["params"]["cursor"], "page2")
                self.assertEqual(partial["organization_status"], "unavailable")
                self.assertNotIn("secret", str(partial))
                self.assertEqual(len(partial["workflows"]), 1)
            with workflow_tools.bind_run(platform, BRAIN_AGENT_ID, "scope"):
                self.assertEqual(call()["data"]["organization_status"], "not_scoped")
            self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
