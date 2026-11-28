from __future__ import annotations

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from xnobrain.repositories import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.conversation_runs import ConversationRunService


def sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


class FakeAgents:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.received: dict = {}

    def describe_agent(self, agent_id):
        return {"config": {"model": "cx/test", "effort": "medium"}}

    def get_conversation(self, agent_id: str, conversation_id: str) -> dict:
        return {"conversation": {"id": conversation_id, "agent_id": agent_id}, "messages": []}

    async def stop_child_run(self, run_id: str, subagent_id: str) -> bool:
        self.stopped_child = (run_id, subagent_id)
        return True

    async def chat_stream(self, agent_id: str, body: dict):
        self.received = {"agent_id": agent_id, **dict(body)}
        run_id = body["run_id"]
        try:
            yield sse({"event": "run.started", "run_id": run_id, "timestamp": 100.0})
            yield sse(
                {"event": "tool.started", "run_id": run_id, "timestamp": 101.0, "tool": "terminal"}
            )
            await self.release.wait()
            yield sse(
                {
                    "event": "run.completed",
                    "run_id": run_id,
                    "timestamp": 102.0,
                    "output": "report ready",
                    "usage": {"total_tokens": 12},
                }
            )
            yield b"data: [DONE]\n\n"
            self.finished.set()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class FakeAnalytics:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def require_execution_budget(self, agent_id: str, **_: object) -> None:
        self.calls.append(agent_id)


class ConversationRunServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.timeout_env = patch.dict(
            os.environ,
            {"RUNTIME_SESSION_TIMEOUT_SECONDS": "60"},
        )
        self.timeout_env.start()
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        profiles = root / "profiles"
        (profiles / "agent-one").mkdir(parents=True)
        self.repository = FileRepository(root / "data", profiles)
        self.agents = FakeAgents()
        self.analytics = FakeAnalytics()
        self.service = ConversationRunService(self.repository, self.agents, self.analytics)

    async def asyncTearDown(self) -> None:
        await self.service.shutdown()
        self.temp.cleanup()
        self.timeout_env.stop()

    async def test_image_only_admission_snapshots_before_dispatch(self):
        from PIL import Image

        workspace = Path(self.temp.name) / "workspace"
        workspace.mkdir()
        Image.new("RGB", (20, 20), "white").save(workspace / "scan.png")
        self.agents._workspace_dir = lambda _agent: workspace
        body = {"image_paths": ["scan.png"], "idempotency_key": "image-only"}
        record = await self.service.start_run("agent-one", "session-one", body)
        self.assertTrue(record["image_paths"][0].startswith(".chat-images/"))
        (workspace / "scan.png").unlink()
        await self.wait_for_revision(record["id"], 2)
        self.assertEqual(self.agents.received["image_paths"], record["image_paths"])
        replay = await self.service.start_run("agent-one", "session-one", body)
        self.assertEqual(replay["id"], record["id"])
        with self.assertRaises(ServiceError):
            await self.service.start_run(
                "agent-one", "session-one", {**body, "image_paths": ["other.png"]}
            )

    async def test_reasoning_snapshot_survives_preference_change_and_replay(self):
        from xnobrain.services.conversation_reasoning import store

        preference = store(self.service, "agent-one", "session-one")
        preference.update("high", 0)
        self.agents.llm_router = AsyncMock()
        self.agents.llm_router.reasoning_for_model.return_value = {"reasoning": ["high", "none"]}
        body = {"input": "Synthetic task", "idempotency_key": "reasoning-replay"}
        first = await self.service.start_run("agent-one", "session-one", body)
        preference.update("none", 1)
        replay = await self.service.start_run("agent-one", "session-one", body)
        self.assertEqual(first["id"], replay["id"])
        self.assertEqual(replay["reasoning"]["effective_preference"], "high")
        await self.wait_for_revision(first["id"], 2)
        self.assertEqual(
            self.agents.received["_reasoning_snapshot"]["effective_preference"], "high"
        )

    async def test_auto_admission_preserves_saved_effort_and_snapshots_auto(self):
        from xnobrain.services.conversation_reasoning import store

        preference = store(self.service, "agent-one", "session-one")
        preference.update("high", 0)
        self.agents.llm_router = AsyncMock()
        self.agents.llm_router.reasoning_for_model.side_effect = RuntimeError("catalog unavailable")
        body = {"input": "Synthetic task", "model": "auto", "idempotency_key": "auto-reasoning"}
        first = await self.service.start_run("agent-one", "session-one", body)
        self.assertEqual(first["reasoning"]["effective_preference"], "auto")
        self.assertEqual(first["reasoning"]["reasoning_effort"], "high")
        self.assertEqual(preference.read(), {"reasoning_effort": "high", "reasoning_revision": 1})
        self.agents.llm_router.reasoning_for_model.assert_not_awaited()
        preference.update("none", 1)
        replay = await self.service.start_run("agent-one", "session-one", body)
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(replay["reasoning"], first["reasoning"])
        await self.wait_for_revision(first["id"], 2)
        self.assertEqual(
            self.agents.received["_reasoning_snapshot"]["effective_preference"], "auto"
        )

    async def test_combined_selection_persists_with_one_budget_check_and_parent(self):
        selected = ["goal", "todo", "delegate"]
        record = await self.service.start_run(
            "agent-one", "session-one", {"input": "Synthetic task", "capabilities": selected}
        )
        selected.clear()
        await self.wait_for_revision(record["id"], 2)
        expected = {
            "schema_version": 1,
            "feature": None,
            "capabilities": ["todo", "delegate", "goal"],
        }
        self.assertEqual(record["composer_selection"], expected)
        self.assertEqual(self.agents.received["capabilities"], expected["capabilities"])
        self.assertEqual(self.analytics.calls, ["agent-one"])
        reloaded = FileRepository(Path(self.temp.name) / "data", Path(self.temp.name) / "profiles")
        stored = reloaded.get_conversation_run("agent-one", "session-one", record["id"])
        self.assertEqual(stored["composer_selection"], expected)
        self.assertEqual(len(reloaded.list_conversation_runs("agent-one", "session-one")), 1)

    async def test_invalid_selection_cannot_dispatch_or_consume_budget(self):
        from xnobrain.services.base import ServiceError

        with self.assertRaises(ServiceError) as error:
            await self.service.start_run(
                "agent-one",
                "session-one",
                {"input": "Synthetic task", "feature": "todo", "capabilities": ["goal"]},
            )
        self.assertEqual(error.exception.code, "invalid_capabilities")
        self.assertEqual(self.analytics.calls, [])
        self.assertEqual(self.repository.list_conversation_runs("agent-one", "session-one"), [])

    async def test_concurrent_budget_checks_cannot_dispatch_two_parents(self):
        from xnobrain.services.base import ServiceError

        entered = 0
        both_entered = asyncio.Event()

        async def delayed_budget(_agent_id, **_kwargs):
            nonlocal entered
            entered += 1
            if entered == 2:
                both_entered.set()
            await both_entered.wait()

        self.analytics.require_execution_budget = delayed_budget
        results = await asyncio.wait_for(
            asyncio.gather(
                self.service.start_run("agent-one", "session-one", {"input": "Synthetic one"}),
                self.service.start_run("agent-one", "session-one", {"input": "Synthetic two"}),
                return_exceptions=True,
            ),
            timeout=2,
        )
        successes = [result for result in results if isinstance(result, dict)]
        failures = [result for result in results if isinstance(result, ServiceError)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].code, "conversation_running")
        self.assertEqual(len(self.repository.list_conversation_runs("agent-one", "session-one")), 1)

    async def wait_for_revision(self, run_id: str, revision: int) -> dict:
        for _ in range(100):
            record = self.repository.get_conversation_run("agent-one", "session-one", run_id)
            if int(record.get("revision") or 0) >= revision:
                return record
            await asyncio.sleep(0.01)
        self.fail(f"run did not reach revision {revision}")

    async def test_observer_disconnect_does_not_cancel_and_reconnect_replays(self) -> None:
        record = await self.service.start_run(
            "agent-one",
            "session-one",
            {"input": "Research papers and write a PDF report", "model": "test/model"},
            ownership_context={
                "id": "personal",
                "owner_kind": "personal",
                "payer_kind": "personal",
            },
        )
        self.assertEqual(record["mode"], "background")
        self.assertEqual(record["timeout_seconds"], 60)
        self.assertEqual(record["ownership_context"]["id"], "personal")
        await self.wait_for_revision(record["id"], 2)

        observer = self.service.events("agent-one", "session-one", record["id"])
        first = await anext(observer)
        self.assertEqual(first["sequence"], 1)
        self.assertEqual(first["data"]["ownership_context"]["id"], "personal")
        await observer.aclose()
        self.assertFalse(self.service.registry_entry(record["id"]).task.done())

        self.agents.release.set()
        await asyncio.wait_for(self.agents.finished.wait(), timeout=1)
        await self.wait_for_revision(record["id"], 3)
        replay = [
            event
            async for event in self.service.events(
                "agent-one",
                "session-one",
                record["id"],
                after=1,
            )
        ]
        self.assertEqual([event["sequence"] for event in replay], [2, 3])
        self.assertEqual(replay[-1]["data"]["output"], "report ready")
        completed = self.service.get_run("agent-one", "session-one", record["id"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["usage"], {"total_tokens": 12})
        self.assertEqual(self.agents.received["run_id"], record["id"])
        self.assertEqual(self.agents.received["conversation_id"], "session-one")
        self.assertEqual(self.agents.received["ownership_context"]["id"], "personal")

    async def test_conflicting_context_input_is_rejected_before_budget_or_dispatch(self) -> None:
        with self.assertRaisesRegex(Exception, "conflicts") as caught:
            await self.service.start_run(
                "agent-one",
                "session-one",
                {"input": "hello", "payer_kind": "organization_sponsor"},
                ownership_context={"id": "personal", "payer_kind": "personal"},
            )
        self.assertEqual(caught.exception.code, "conversation_context_conflict")
        self.assertEqual(self.analytics.calls, [])
        self.assertEqual(self.agents.received, {})

    async def test_inactive_context_denied_before_budget_or_dispatch(self) -> None:
        from xnobrain.services.base import ServiceError

        with self.assertRaises(ServiceError) as denied:
            await self.service.start_run(
                "agent-one",
                "session-one",
                {"input": "hello"},
                ownership_context={"id": "org-one", "state": "revoked_read_only"},
            )
        self.assertEqual(denied.exception.code, "conversation_context_inactive")
        self.assertEqual(self.analytics.calls, [])
        self.assertEqual(self.agents.received, {})

    async def test_budget_is_checked_once_when_the_run_is_accepted(self) -> None:
        record = await self.service.start_run(
            "agent-one",
            "session-one",
            {"input": "hello", "model": "test/model"},
        )
        self.assertEqual(self.analytics.calls, ["agent-one"])

        self.agents.release.set()
        await asyncio.wait_for(self.agents.finished.wait(), timeout=1)
        await self.wait_for_revision(record["id"], 3)
        self.assertEqual(self.analytics.calls, ["agent-one"])

    async def test_cancel_closes_the_running_agent_stream(self) -> None:
        record = await self.service.start_run(
            "agent-one",
            "session-one",
            {"input": "run a long command", "model": "test/model"},
        )
        await self.wait_for_revision(record["id"], 2)

        cancelled = await self.service.cancel_run(
            "agent-one",
            "session-one",
            record["id"],
        )

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(self.agents.cancelled.is_set())

    async def test_interactive_and_explicit_timeout_policy(self) -> None:
        first = await self.service.start_run(
            "agent-one",
            "session-one",
            {"input": "Say hello", "model": "test/model"},
        )
        self.assertEqual(first["mode"], "interactive")
        self.assertEqual(first["timeout_seconds"], 60)
        await self.service.cancel_run("agent-one", "session-one", first["id"])

        second = await self.service.start_run(
            "agent-one",
            "session-one",
            {
                "input": "Say hello",
                "model": "test/model",
                "run_mode": "background",
                "timeout_seconds": 172800,
            },
        )
        self.assertEqual(second["mode"], "background")
        self.assertEqual(second["timeout_seconds"], 86400)
        await self.service.cancel_run("agent-one", "session-one", second["id"])

    async def test_custom_page_scope_is_in_run_receipt_not_browser_payload(self):
        from xnobrain.services.base import ServiceError
        from xnobrain.trusted_context import TrustedRequestContext

        body = {"input": "Approved analysis", "idempotency_key": "page-action-01"}
        from xnobrain.services.conversations import ConversationsServiceMixin

        context = ConversationsServiceMixin._personal_context()
        self.repository.create_conversation_context(
            self.repository.live_profile_path("agent-one"),
            {
                **context,
                "agent_id": "agent-one",
                "conversation_id": "session-one",
                "actor_user_id": "owner",
                "actor_tenant_id": "tenant",
            },
        )
        scope = {
            "ownership_context": context,
            "trusted_context": TrustedRequestContext("owner", "tenant"),
            "custom_page_datasets": ["articles"],
            "custom_page_revision": 1,
        }
        first = await self.service.start_run("agent-one", "session-one", body, **scope)
        replay = await self.service.start_run("agent-one", "session-one", body, **scope)
        self.assertEqual(first["id"], replay["id"])
        self.assertEqual(self.analytics.calls, ["agent-one"])
        for change in ({"custom_page_datasets": ["private"]}, {"custom_page_revision": 2}):
            with self.assertRaises(ServiceError) as caught:
                await self.service.start_run("agent-one", "session-one", body, **(scope | change))
            self.assertEqual(caught.exception.code, "run_idempotency_conflict")
        stored = self.repository.get_conversation_run("agent-one", "session-one", first["id"])
        self.assertEqual(stored["custom_page_datasets"], ["articles"])
        self.assertEqual(stored["custom_page_revision"], 1)
        self.assertEqual(stored["ownership_context"]["payer_kind"], "personal")
        await self.wait_for_revision(first["id"], 2)
        self.assertNotIn("_agent_maker_principal", self.agents.received)

    async def stamped_run(self, number, *, context=None, signed=True, **extra):
        """Start a run with the learning flag on and return the stored record."""
        from types import SimpleNamespace

        from xnobrain.services.conversations import ConversationsServiceMixin
        from xnobrain.trusted_context import TrustedRequestContext

        context = {**ConversationsServiceMixin._personal_context(), **(context or {})}
        session = f"session-{number}"
        self.repository.create_conversation_context(
            self.repository.live_profile_path("agent-one"),
            {
                **context,
                "agent_id": "agent-one",
                "conversation_id": session,
                "actor_user_id": "owner",
                "actor_tenant_id": "tenant",
            },
        )
        self.service.learning = SimpleNamespace(
            knowledge_binding=lambda *args: None,
            scope_verified=lambda *args: True,
            reviews=SimpleNamespace(cancel_agent=lambda *args, **kwargs: None),
            review_after_run=lambda *args: None,
        )
        trusted = extra.pop("trusted_context", None) or (
            TrustedRequestContext("owner", "tenant") if signed else None
        )
        with patch.dict(
            os.environ,
            {
                "FT_ENABLE_AUTO_SELF_LEARNING": "true",
                "FT_ENABLE_UI_CUSTOMIZATION": "true",
                "FT_ENABLE_AGENT_CUSTOM_PAGE": "true",
            },
        ):
            run = await self.service.start_run(
                "agent-one",
                session,
                {"input": "Synthetic task"},
                ownership_context=context,
                trusted_context=trusted,
                **extra,
            )
        stored = self.repository.get_conversation_run("agent-one", session, run["id"])
        await self.service.cancel_run("agent-one", session, run["id"])
        return stored

    async def test_learning_source_is_stamped_only_for_ordinary_personal_runs(self):
        ordinary = await self.stamped_run(1)
        self.assertEqual(ordinary["learning_source"]["audience"], "internal")

    async def test_learning_source_is_never_stamped_for_other_origins(self):
        organization = {
            "owner_kind": "organization",
            "organization_id": "org-1",
            "payer_kind": "organization_sponsor",
        }
        cases = {
            "unsigned": {"signed": False},
            "organization_owned": {"context": organization},
            "organization_paid": {"context": {"payer_kind": "organization_sponsor"}},
            "sponsor_grant": {"context": {"sponsor_grant_id": "sgr-1"}},
            "ui_assistance": {"ui_assistance": {"surface": "page"}},
            "custom_page": {"custom_page_datasets": ["articles"], "custom_page_revision": 1},
            "external_api": {"learning_eligible": False},
        }
        for number, (name, kwargs) in enumerate(cases.items(), start=10):
            with self.subTest(origin=name):
                record = await self.stamped_run(number, **kwargs)
                self.assertNotIn("learning_source", record)

    async def test_learning_source_for_organization_runs(self):
        from xnobrain.trusted_context import TrustedRequestContext

        org_env = {
            "RUNTIME_WORKSPACE_ID": "ws-org-1",
            "RUNTIME_WORKSPACE_OWNER_KIND": "organization",
            "RUNTIME_WORKSPACE_ORGANIZATION_ID": "org-1",
        }
        org_context = {
            "id": "cctx-org-1",
            "owner_kind": "organization",
            "organization_id": "org-1",
            "payer_kind": "organization",
        }
        with patch.dict("os.environ", org_env):
            for idx, role in enumerate(("owner", "admin"), start=30):
                trusted = TrustedRequestContext("owner", "tenant", "org-1", organization_role=role)
                record = await self.stamped_run(idx, context=org_context, trusted_context=trusted)
                self.assertEqual(record["learning_source"]["audience"], "internal")
            # An owner or admin who confirmed personal funding still teaches the organization.
            trusted = TrustedRequestContext("owner", "tenant", "org-1", organization_role="admin")
            record = await self.stamped_run(
                32, context={**org_context, "payer_kind": "personal"}, trusted_context=trusted
            )
            self.assertEqual(record["learning_source"]["audience"], "internal")

            denied_cases = {
                "member_personal_payer": (
                    {**org_context, "payer_kind": "personal"},
                    TrustedRequestContext("owner", "tenant", "org-1", organization_role="member"),
                ),
                "member": (
                    org_context,
                    TrustedRequestContext("owner", "tenant", "org-1", organization_role="member"),
                ),
                "missing_role": (
                    org_context,
                    TrustedRequestContext("owner", "tenant", "org-1", organization_role=""),
                ),
                "sponsor_payer": (
                    {**org_context, "payer_kind": "organization_sponsor"},
                    TrustedRequestContext("owner", "tenant", "org-1", organization_role="owner"),
                ),
                "sponsor_grant": (
                    {**org_context, "sponsor_grant_id": "sgr-1"},
                    TrustedRequestContext("owner", "tenant", "org-1", organization_role="owner"),
                ),
                "foreign_org": (
                    {**org_context, "organization_id": "org-2"},
                    TrustedRequestContext("owner", "tenant", "org-2", organization_role="owner"),
                ),
            }
            for idx, (name, (ctx, tr)) in enumerate(denied_cases.items(), start=40):
                with self.subTest(case=name):
                    record = await self.stamped_run(idx, context=ctx, trusted_context=tr)
                    self.assertNotIn("learning_source", record)

    async def test_agent_maker_identity_comes_from_verified_request_only(self):
        from xnobrain.services.conversations import ConversationsServiceMixin
        from xnobrain.trusted_context import TrustedRequestContext

        context = ConversationsServiceMixin._personal_context()
        trusted = TrustedRequestContext("owner", "tenant")
        self.repository.create_conversation_context(
            self.repository.live_profile_path("agent-one"),
            {
                **context,
                "agent_id": "agent-one",
                "conversation_id": "session-one",
                "actor_user_id": trusted.subject,
                "actor_tenant_id": trusted.tenant_id,
            },
        )
        run = await self.service.start_run(
            "agent-one",
            "session-one",
            {"input": "Create a specialist", "_agent_maker_principal": "forged"},
            ownership_context=context,
            trusted_context=trusted,
        )
        await self.wait_for_revision(run["id"], 2)
        self.assertEqual(self.agents.received["_agent_maker_principal"], trusted)
        self.assertNotIn("_agent_maker_principal", run)
        await self.service.cancel_run("agent-one", "session-one", run["id"])
        unsigned = await self.service.start_run(
            "agent-one",
            "session-two",
            {"input": "Create a specialist", "_agent_maker_principal": trusted},
        )
        for _ in range(100):
            if self.agents.received.get("run_id") == unsigned["id"]:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.agents.received["run_id"], unsigned["id"])
        self.assertNotIn("_agent_maker_principal", self.agents.received)

    async def test_all_four_capabilities_share_one_verified_parent_and_budget(self):
        from xnobrain.services.conversations import ConversationsServiceMixin
        from xnobrain.trusted_context import TrustedRequestContext

        context = ConversationsServiceMixin._personal_context()
        self.repository.create_conversation_context(
            self.repository.live_profile_path("agent-one"),
            {
                **context,
                "agent_id": "agent-one",
                "conversation_id": "session-one",
                "actor_user_id": "owner",
                "actor_tenant_id": "tenant",
            },
        )
        first = await self.service.start_run(
            "agent-one",
            "session-one",
            {
                "input": "Create a news page",
                "capabilities": ["custom_page", "goal", "todo", "delegate"],
                "idempotency_key": "four-capabilities",
            },
            ownership_context=context,
            trusted_context=TrustedRequestContext("owner", "tenant"),
        )
        await self.wait_for_revision(first["id"], 2)
        self.assertEqual(
            first["composer_selection"]["capabilities"], ["todo", "delegate", "goal", "custom_page"]
        )
        self.assertEqual(self.analytics.calls, ["agent-one"])
        self.assertEqual(len(self.repository.list_conversation_runs("agent-one", "session-one")), 1)

    async def test_idempotent_start_replays_one_parent_and_conflicts_on_change(self):
        from xnobrain.services.base import ServiceError

        body = {
            "input": "Synthetic task",
            "capabilities": ["todo", "delegate", "goal"],
            "idempotency_key": "send-once",
        }
        first = await self.service.start_run("agent-one", "session-one", body)
        second = await self.service.start_run("agent-one", "session-one", body)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(self.analytics.calls, ["agent-one"])
        self.assertEqual(first["links"]["goal_id"], "goal:session-one")
        self.assertEqual(first["links"]["todo_revision"], 0)
        self.assertEqual(first["execution_budget"]["turn_limit"], 90)
        self.assertEqual(first["execution_budget"]["concurrency_limit"], 3)
        self.assertEqual(first["execution_budget"]["depth_limit"], 1)
        self.assertEqual(len(self.repository.list_conversation_runs("agent-one", "session-one")), 1)
        with self.assertRaises(ServiceError) as conflict:
            await self.service.start_run(
                "agent-one",
                "session-one",
                {**body, "input": "Different task"},
            )
        self.assertEqual(conflict.exception.code, "run_idempotency_conflict")

    async def test_linked_goal_todo_child_and_revision_conflict_survive_reload(self):
        record = await self.service.start_run(
            "agent-one",
            "session-one",
            {
                "input": "Synthetic task",
                "capabilities": ["todo", "delegate", "goal"],
            },
        )
        await self.wait_for_revision(record["id"], 2)
        current = self.repository.get_conversation_run("agent-one", "session-one", record["id"])
        current = self.service._append(
            current,
            {
                "event": "message",
                "data": {
                    "event": "todo.updated",
                    "todos": [{"id": "todo-1", "content": "Inspect", "status": "pending"}],
                },
            },
        )
        current = self.service._append(
            current,
            {
                "event": "message",
                "data": {
                    "event": "goal.updated",
                    "goal": {"objective": "Ship safely", "status": "active"},
                },
            },
        )
        current = self.service._append(
            current,
            {
                "event": "message",
                "data": {
                    "event": "delegation.worker.completed",
                    "child_run_id": f"{record['id']}:child:sa-one",
                    "subagent_id": "sa-one",
                    "task_index": 0,
                    "todo_id": "todo-1",
                    "expected_todo_revision": 1,
                    "status": "completed",
                    "summary": "Evidence collected",
                },
            },
        )
        updated = self.service.update_todo(
            "agent-one",
            "session-one",
            record["id"],
            "todo-1",
            {
                "expected_revision": 1,
                "idempotency_key": "todo-once",
                "status": "completed",
                "evidence": "Focused check passed",
            },
        )
        replay = self.service.update_todo(
            "agent-one",
            "session-one",
            record["id"],
            "todo-1",
            {
                "expected_revision": 1,
                "idempotency_key": "todo-once",
                "status": "completed",
                "evidence": "Focused check passed",
            },
        )
        self.assertEqual(replay["links"], updated["links"])
        from xnobrain.services.base import ServiceError

        with self.assertRaises(ServiceError) as conflict:
            self.service.update_todo(
                "agent-one",
                "session-one",
                record["id"],
                "todo-1",
                {
                    "expected_revision": 1,
                    "idempotency_key": "todo-stale",
                    "status": "failed",
                },
            )
        self.assertEqual(conflict.exception.code, "todo_revision_conflict")
        reopened = FileRepository(Path(self.temp.name) / "data", Path(self.temp.name) / "profiles")
        stored = reopened.get_conversation_run("agent-one", "session-one", record["id"])
        child = next(iter(stored["links"]["children"].values()))
        self.assertEqual(stored["links"]["goal"]["status"], "active")
        self.assertEqual(stored["links"]["todos"][0]["evidence"], "Focused check passed")
        self.assertEqual(child["todo_id"], "todo-1")
        self.assertEqual(child["summary"], "Evidence collected")

    async def test_child_cancel_is_revisioned_idempotent_and_keeps_parent_running(self):
        record = await self.service.start_run(
            "agent-one", "session-one", {"input": "Synthetic task", "capabilities": ["delegate"]}
        )
        await self.wait_for_revision(record["id"], 2)
        current = self.repository.get_conversation_run("agent-one", "session-one", record["id"])
        child_id = f"{record['id']}:child:sa-one"
        current = self.service._append(
            current,
            {
                "event": "message",
                "data": {
                    "event": "delegation.worker.started",
                    "child_run_id": child_id,
                    "subagent_id": "sa-one",
                    "task_index": 0,
                    "status": "running",
                },
            },
        )
        revision = current["links"]["children"][child_id]["revision"]
        body = {"expected_revision": revision, "idempotency_key": "stop-child-once"}
        first = await self.service.cancel_child_run(
            "agent-one", "session-one", record["id"], child_id, body
        )
        second = await self.service.cancel_child_run(
            "agent-one", "session-one", record["id"], child_id, body
        )
        self.assertEqual(first["links"], second["links"])
        self.assertEqual(self.agents.stopped_child, (record["id"], "sa-one"))
        self.assertFalse(self.service.registry_entry(record["id"]).task.done())
        self.assertEqual(
            first["links"]["children"][child_id]["status"],
            "cancellation_pending",
        )

    async def test_flowchart_attachment_is_rejected_before_the_run(self) -> None:
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<flowchart>\n"
            '  <node id="n1" x="0" y="0">Start</node>\n'
            "</flowchart>\n"
        )
        with self.assertRaises(ServiceError) as error:
            await self.service.start_run(
                "agent-one",
                "session-one",
                {
                    "input": "Describe this flow",
                    "attachment": {
                        "kind": "diagram",
                        "filename": "sketch.xml",
                        "mime_type": "application/xml",
                        "content": xml,
                    },
                },
            )
        self.assertEqual(error.exception.status, 422)
        self.assertEqual(error.exception.code, "attachment_malformed")
        self.assertNotIn("message", self.agents.received)

    async def test_mindmap_attachment_merges_with_tree_label(self) -> None:
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<mindmap>\n"
            '  <node id="n1">Root</node>\n'
            '  <node id="n2" parent="n1" order="0">Child</node>\n'
            "</mindmap>\n"
        )
        record = await self.service.start_run(
            "agent-one",
            "session-one",
            {
                "input": "Plan this",
                "attachment": {
                    "kind": "diagram",
                    "filename": "sketch.xml",
                    "mime_type": "application/xml",
                    "content": xml,
                },
            },
        )
        self.agents.release.set()
        await self.wait_for_revision(record["id"], 2)
        self.assertIn(
            "User mind map (hierarchy with optional directed references):",
            self.agents.received["message"],
        )
        self.assertIn("<mindmap>", self.agents.received["message"])
        self.assertIn("Plan this", self.agents.received["message"])
        self.assertNotIn("attachment", self.agents.received)

    async def test_text_only_run_ignores_missing_attachment(self) -> None:
        record = await self.service.start_run("agent-one", "session-one", {"input": "hello only"})
        self.agents.release.set()
        await self.wait_for_revision(record["id"], 2)
        self.assertEqual(self.agents.received["input"], "hello only")
        self.assertNotIn("attachment", self.agents.received)

    async def test_multiple_diagram_attachments_merge_in_order(self) -> None:
        first = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<mindmap>\n"
            '  <node id="n1">First</node>\n'
            "</mindmap>\n"
        )
        second = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<mindmap>\n"
            '  <node id="n1">Second</node>\n'
            "</mindmap>\n"
        )
        record = await self.service.start_run(
            "agent-one",
            "session-one",
            {
                "input": "Use both",
                "attachments": [
                    {
                        "kind": "diagram",
                        "filename": "mindmap.xml",
                        "mime_type": "application/xml",
                        "content": first,
                    },
                    {
                        "kind": "diagram",
                        "filename": "mindmap-2.xml",
                        "mime_type": "application/xml",
                        "content": second,
                    },
                ],
            },
        )
        self.agents.release.set()
        await self.wait_for_revision(record["id"], 2)
        message = self.agents.received["message"]
        self.assertLess(message.index("Use both"), message.index("First"))
        self.assertLess(message.index("First"), message.index("Second"))
        self.assertEqual(
            message.count("User mind map (hierarchy with optional directed references):"), 2
        )
        self.assertNotIn("attachment", self.agents.received)
        self.assertNotIn("attachments", self.agents.received)


if __name__ == "__main__":
    unittest.main()
