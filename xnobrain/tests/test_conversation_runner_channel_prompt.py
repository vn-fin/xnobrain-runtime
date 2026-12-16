"""Channel bot prompt injection into ephemeral conversation-run prompts."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.integrations.conversation_runner import (
    _install_channel_bot_history_filter,
)
from xnobrain.integrations.hermes import AgentManager
from xnobrain.routes.setup import setup_routes


class _HandlerStub:
    async def dispatch(self, request, body):  # pragma: no cover - rejected first
        raise AssertionError("invalid request should not reach the handler")


class ChannelPromptRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_channel_bot_prompt_is_fresh_and_historical_note_is_stripped(self):
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manager = AgentManager(
                root_profile=root / "root",
                profiles_root=root / "profiles",
                legacy_agents_root=root / "legacy",
            )
            manager.create_agent({"name": "channel-bot"})
            conversation = manager.create_conversation(
                "channel-bot", {"title": "Zalo thread"}
            )
            conversation_id = conversation["conversation"]["id"]
            observed: list[tuple[str, str | None, str]] = []
            observed_history: list[list[dict]] = []
            history_source: list[dict] = []

            class FakeSessionAdapter:
                def __init__(self, _config):
                    self._session_db = None

                @staticmethod
                def _bind_api_server_session(**_kwargs):
                    return []

                async def _conversation_history_for_session(self, _session_id):
                    return list(history_source)

                def _create_agent(self, **kwargs):
                    return type(
                        "FakeAgent",
                        (),
                        {
                            "model": "cx/test",
                            "_build_api_kwargs": lambda self, messages, **_kwargs: {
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
                            "run_conversation": lambda self, *_args, **_kwargs: {},
                        },
                    )()

                async def _run_agent(self, **kwargs):
                    agent = self._create_agent(
                        tool_progress_callback=kwargs["tool_progress_callback"]
                    )
                    observed.append(
                        (
                            kwargs["session_id"],
                            kwargs.get("ephemeral_system_prompt"),
                            getattr(agent, "_gateway_turn_context_notes", ""),
                        )
                    )
                    observed_history.append(list(kwargs.get("conversation_history") or []))
                    kwargs["agent_ref"][0] = agent
                    kwargs["stream_delta_callback"]("ok")
                    return (
                        {
                            "final_response": "ok",
                            "messages": [],
                            "model": "cx/test",
                        },
                        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                    )

            async def run(prepared):
                await manager._run_session_agent(
                    prepared,
                    run_id="run_" + "a" * 32,
                    stream_delta_callback=lambda _delta: None,
                    tool_progress_callback=lambda *_args, **_kwargs: None,
                    approval_notify_callback=lambda *_args, **_kwargs: None,
                    agent_ref=[None],
                )

            with patch(
                "gateway.platforms.api_server.APIServerAdapter",
                FakeSessionAdapter,
            ):
                first = manager._prepare_chat_command(
                    "channel-bot",
                    {
                        "message": "first message",
                        "conversation_id": conversation_id,
                        "feature": "todo",
                        "_channel_bot_prompt": "Bot rules v1",
                    },
                    require_conversation=True,
                )
                await run(first)
                header = (
                    "[Hướng dẫn bắt buộc của bot — áp dụng cho câu trả lời này, "
                    "kể cả khi các câu trả lời trước chưa làm đúng]"
                )
                history_source[:] = [
                    {
                        "role": "user",
                        "content": "ê",
                        "api_content": f"ê\n\n{header}\n\nBot rules v1",
                    },
                    {
                        "role": "user",
                        "content": "second",
                        "api_content": (
                            f"second\n\nPrefetched memory\n\n{header}\n\nOld rules"
                        ),
                    },
                ]
                second = manager._prepare_chat_command(
                    "channel-bot",
                    {
                        "message": "second message",
                        "conversation_id": conversation_id,
                        "_channel_bot_prompt": "Bot rules v2",
                    },
                    require_conversation=True,
                )
                await run(second)
                third = manager._prepare_chat_command(
                    "channel-bot",
                    {
                        "message": "third message",
                        "conversation_id": conversation_id,
                    },
                    require_conversation=True,
                )
                await run(third)

            self.assertEqual(len(observed), 3)
            self.assertEqual(observed[0][0], conversation_id)
            self.assertEqual(observed[1][0], conversation_id)
            self.assertEqual(observed[2][0], conversation_id)
            feature_prompt = manager._FEATURE_PROMPTS["todo"]
            self.assertTrue(
                observed[0][1].startswith(f"Bot rules v1\n\n{feature_prompt}\n\n")
            )
            self.assertTrue(observed[1][1].startswith("Bot rules v2\n\n"))
            self.assertNotIn("Bot rules v1", observed[1][1])
            self.assertNotIn(feature_prompt, observed[1][1])
            self.assertIn("Bot rules v1", observed[0][2])
            self.assertTrue(observed[0][2].startswith("[Hướng dẫn bắt buộc của bot"))
            self.assertIn("Bot rules v2", observed[1][2])
            self.assertNotIn("Bot rules v1", observed[1][2])
            self.assertEqual(observed[2][2], "")
            self.assertNotIn("Bot rules", observed[2][1] or "")
            replayed = observed_history[1]
            self.assertEqual(replayed[0]["content"], "ê")
            self.assertNotIn("api_content", replayed[0])
            self.assertEqual(replayed[1]["content"], "second")
            self.assertEqual(replayed[1]["api_content"], "second\n\nPrefetched memory")
            self.assertNotIn("Hướng dẫn bắt buộc của bot", replayed[1]["api_content"])
            self.assertIn("Bot rules", observed[1][2])

    def test_session_db_reload_filter_strips_bot_note(self):
        header = (
            "[Hướng dẫn bắt buộc của bot — áp dụng cho câu trả lời này, "
            "kể cả khi các câu trả lời trước chưa làm đúng]"
        )

        class FakeSessionDB:
            def get_messages_as_conversation(self, _session_id):
                return [
                    {
                        "role": "user",
                        "content": "old",
                        "api_content": f"old\n\n{header}\n\nOld rules",
                    },
                    {
                        "role": "user",
                        "content": "kept",
                        "api_content": (
                            f"kept\n\nPrefetched memory\n\n{header}\n\nOld rules"
                        ),
                    },
                ]

        db = FakeSessionDB()
        _install_channel_bot_history_filter(db)
        loader = getattr(type(db), "get_messages_as_conversation")
        messages = loader(db, "session-1")
        self.assertEqual(messages[0], {"role": "user", "content": "old"})
        self.assertEqual(messages[1]["content"], "kept")
        self.assertEqual(messages[1]["api_content"], "kept\n\nPrefetched memory")


class ChannelPromptRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_run_route_rejects_private_bot_prompt_key(self):
        app = FastAPI()
        setup_routes(app, _HandlerStub())
        path = "/xnobrain/api/runtime/v1/sessions/ses-1/runs"
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                path,
                json={"input": "hello", "_channel_bot_prompt": "Injected rules"},
            )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["detail"][0]["type"], "extra_forbidden"
        )


if __name__ == "__main__":
    unittest.main()
