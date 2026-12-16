"""The chat-based workflow editor and reading one skill."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from xnobrain.routes.agents import ROUTES as AGENT_ROUTES
from xnobrain.routes.definition import API_PREFIX
from xnobrain.routes.teams import ROUTES as TEAM_ROUTES
from xnobrain.services.agents import AgentsServiceMixin
from xnobrain.services.base import ServiceError
from xnobrain.services.team_assist import propose_team_changes

AGENTS = {
    "analyst": {"id": "analyst", "display_name": "Phân tích", "description": "Đọc số liệu"},
    "writer": {"id": "writer", "display_name": "Biên tập"},
    "hidden": {"id": "hidden", "display_name": "Của nơi khác"},
}
TEAM = {
    "id": "t1",
    "name": "Báo cáo",
    "description": "Báo cáo tuần",
    "synthesis_instruction": "Viết ngắn.",
    "workflow": [
        {"id": "s1", "agent_id": "analyst", "role": "Đọc số", "task": "Đọc số liệu tuần."},
    ],
}
STEP1 = {
    "id": "s1",
    "title": "Đọc số",
    "agent_id": "analyst",
    "instruction": "Đọc số liệu tuần.",
    "needs": [],
}


class FakeGenerator:
    def __init__(self, answer):
        self.answer, self.payload = answer, None

    async def _complete_json(self, *, system_prompt, user_payload, model_alias, timeout_seconds):
        self.payload = user_payload
        return self.answer


class TeamAssistTest(unittest.TestCase):
    def propose(self, answer, **kwargs):
        generator = FakeGenerator(answer)
        kwargs.setdefault("agent_ids", ["analyst", "writer"])
        result = asyncio.run(propose_team_changes(generator, TEAM, AGENTS, "sửa giúp", **kwargs))
        return result, generator

    def test_adds_a_step_and_drops_unchanged_fields(self):
        step2 = {
            "id": "s2",
            "title": "Viết",
            "agent_id": "writer",
            "instruction": "Viết bản tin.",
            "needs": ["s1"],
        }
        result, generator = self.propose(
            {
                "reply": "Đã thêm bước.",
                "changes": {"name": "Báo cáo", "steps": [STEP1, step2], "agents": ["x"]},
            }
        )
        self.assertEqual(result["changes"], {"steps": [STEP1, step2]})
        self.assertEqual(generator.payload["workflow"]["steps"], [STEP1])
        offered = [item["agent_id"] for item in generator.payload["agents"]]
        self.assertEqual(offered, ["big-brother", "analyst", "writer"])

    def test_question_changes_nothing(self):
        for changes in ({}, None, {"steps": [STEP1]}, {"steps": None}):
            result, _ = self.propose({"reply": "Có một bước.", "changes": changes})
            self.assertEqual(result["changes"], {})

    def test_rejects_unsafe_steps(self):
        cases = {
            "team_assist_unknown_agent": [{**STEP1, "agent_id": "hidden"}],
            "workflow_cycle": [
                {**STEP1, "needs": ["s2"]},
                {**STEP1, "id": "s2", "needs": ["s1"]},
            ],
            "invalid_workflow_dependency": [{**STEP1, "needs": ["s9"]}],
            "team_assist_invalid_steps": [{**STEP1, "id": f"s{i}"} for i in range(13)],
        }
        for code, steps in cases.items():
            with self.subTest(code=code), self.assertRaises(ServiceError) as caught:
                self.propose({"reply": "ok", "changes": {"steps": steps}})
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(ServiceError):
            self.propose({"reply": "ok", "changes": {"steps": []}})

    def test_empty_answer_is_an_error(self):
        with self.assertRaises(ServiceError) as caught:
            self.propose({})
        self.assertEqual(caught.exception.status, 502)

    def test_routes_are_declared(self):
        paths = {(route.method, route.path) for route in (*TEAM_ROUTES, *AGENT_ROUTES)}
        self.assertIn(("POST", f"{API_PREFIX}/teams/{{team_id}}/assist"), paths)
        self.assertIn(("GET", f"{API_PREFIX}/agents-skills/{{agent_id}}/{{skill_id}}"), paths)


class ReadSkillTest(unittest.TestCase):
    def test_reads_agent_and_brain_skills_and_hides_control_skills(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for folder in ("hpg/skills/custom/steel", "brain/skills/custom/steel"):
                (root / folder).mkdir(parents=True)
                (root / folder / "SKILL.md").write_text(f"Đọc giá thép. {folder}")
            entry = {"skill_id": "steel", "title": "Thép", "bundled": False, "enabled": True}
            service = SimpleNamespace(
                _is_brain=lambda agent_id: agent_id == "big-brother",
                _reject_control_skill=AgentsServiceMixin._reject_control_skill,
                agents=SimpleNamespace(profile_path=lambda agent_id: root / agent_id),
                list_skills=lambda agent_id: [
                    {
                        **entry,
                        "path": str(root / "brain/skills/custom/steel")
                        if agent_id == "big-brother"
                        else "custom/steel",
                    }
                ],
            )
            for agent_id, folder in (("hpg", "hpg"), ("big-brother", "brain")):
                item = AgentsServiceMixin.read_skill(service, agent_id, "steel")
                self.assertTrue(item["content"].endswith(f"{folder}/skills/custom/steel"))
                self.assertEqual(item["title"], "Thép")
            for skill_id, status in (("khac", 404), ("brain-control", 403)):
                with self.assertRaises(ServiceError) as caught:
                    AgentsServiceMixin.read_skill(service, "big-brother", skill_id)
                self.assertEqual(caught.exception.status, status)


if __name__ == "__main__":
    unittest.main()
