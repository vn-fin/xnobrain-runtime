"""Chat turns addressed to a personal agent, and the chat-based agent editor."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pydantic import ValidationError

from xnobrain.models.conversations import ChatRequest
from xnobrain.repositories.base import StoreError
from xnobrain.repositories.conversation_runs import ConversationRunRepositoryMixin
from xnobrain.services.agent_persona import agent_turn_prompt, propose_agent_changes
from xnobrain.services.base import ServiceError


class FakeGenerator:
    def __init__(self, answer):
        self.answer, self.payload = answer, None

    async def _complete_json(self, *, system_prompt, user_payload, model_alias, timeout_seconds):
        self.payload = user_payload
        return self.answer


class AgentPersonaTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        profile = self.root / "hpg"
        (profile / "workspace").mkdir(parents=True)
        (profile / "skills" / "steel").mkdir(parents=True)
        (profile / "agent.json").write_text(
            json.dumps({"display_name": "Agent thép", "description": "Theo dõi HPG", "revision": 3})
        )
        (profile / "workspace" / "AGENTS.md").write_text("Luôn ghi nguồn.")
        (profile / "skills" / "steel" / "SKILL.md").write_text("Đọc giá thép.")

        def live_profile_path(agent_id):
            if "/" in agent_id:
                raise StoreError("bad id")
            return self.root / agent_id

        self.repository = SimpleNamespace(live_profile_path=live_profile_path)

    def propose(self, answer):
        generator = FakeGenerator(answer)
        result = asyncio.run(propose_agent_changes(generator, self.repository, "hpg", "sửa giúp"))
        return result, generator

    def test_turn_prompt_carries_role_instructions_and_skills(self):
        prompt = agent_turn_prompt(self.repository, "hpg")
        for text in ("Agent thép", "Theo dõi HPG", "Luôn ghi nguồn.", "Đọc giá thép."):
            self.assertIn(text, prompt)
        self.assertEqual(agent_turn_prompt(self.repository, "big-brother"), "")

    def test_unknown_agent_is_not_found(self):
        for agent_id in ("khac", "../hpg"):
            with self.assertRaises(ServiceError) as caught:
                agent_turn_prompt(self.repository, agent_id)
            self.assertEqual(caught.exception.status, 404)

    def test_proposal_keeps_only_real_changes_to_editable_fields(self):
        result, generator = self.propose(
            {
                "reply": "Đã thêm.",
                "changes": {
                    "name": "Agent thép",
                    "instructions": "Luôn ghi nguồn.\nTrả lời ngắn.",
                    "config": {"model": "x"},
                },
            }
        )
        self.assertEqual(result["changes"], {"instructions": "Luôn ghi nguồn.\nTrả lời ngắn."})
        self.assertEqual(result["before"], {"instructions": "Luôn ghi nguồn."})
        self.assertEqual(result["revision"], 3)
        self.assertEqual(generator.payload["agent"]["skills"], ["steel"])

    def test_brain_cannot_be_edited(self):
        with self.assertRaises(ServiceError) as caught:
            asyncio.run(
                propose_agent_changes(FakeGenerator({}), self.repository, "big-brother", "x")
            )
        self.assertEqual(caught.exception.status, 403)

    def test_chat_request_accepts_a_safe_target_only(self):
        self.assertEqual(ChatRequest(input="a", target_agent_id="hpg").target_agent_id, "hpg")
        with self.assertRaises(ValidationError):
            ChatRequest(input="a", target_agent_id="../hpg")

    def test_target_changes_the_idempotency_fingerprint(self):
        fingerprint = ConversationRunRepositoryMixin.conversation_run_fingerprint
        self.assertNotEqual(
            fingerprint({"input": "a"}), fingerprint({"input": "a", "target_agent_id": "hpg"})
        )


if __name__ == "__main__":
    unittest.main()
