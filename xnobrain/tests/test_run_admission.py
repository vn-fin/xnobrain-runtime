"""Capacity waits must survive restarts without holding execution fences."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from xnobrain.integrations.run_admission import AdmissionClient, immediate_submission
from xnobrain.integrations.team_room_isolation import SESSION_PREFIX
from xnobrain.repositories.custom_page_locks import execution_active, release
from xnobrain.repositories.runtime_update_gate import (
    WorkspaceActivity,
    require_admission,
)
from xnobrain.repositories.runtime_updates import RuntimeUpdateRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.conversation_runs import ConversationRunService
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.tests import test_conversation_runs as fixtures
from xnobrain.trusted_context import TrustedRequestContext


class CapacityQueueTests(unittest.IsolatedAsyncioTestCase):
    pressure_reason = "pool_memory_pressure"

    async def test_new_message_is_dispatched_without_waiting_for_the_next_poll(self):
        seen = asyncio.Event()

        async def tick(row):
            seen.set()

        with (
            patch.object(self.capacity, "_tick", side_effect=tick),
            patch("xnobrain.integrations.native_admission.reconcile_native"),
        ):
            await self.capacity.start()
            await asyncio.sleep(0.05)  # The first poll found an empty queue.
            self.assertFalse(seen.is_set())
            await self.service.start_run("agent-one", "session-one", {"input": "hello"})
            await asyncio.wait_for(seen.wait(), timeout=2)

    async def test_cancel_reconciles_registration_whose_response_was_lost(self):
        record = await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.client.register.side_effect = ServiceError("unavailable", status=503)
        await self.capacity._tick(self.capacity.store.pending()[0])
        await self.service.cancel_run("agent-one", "session-one", record["id"])
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.client.observe.assert_awaited_with(record["id"])
        self.client.receipt.assert_awaited_with(self.offer, "cancelled")
        self.assertFalse(self.capacity.store.pending())
        self.assertFalse(self.agents.received)

    async def test_other_coordinator_does_not_heal_live_team_as_interrupted(self):
        from xnobrain.services.team_runs import TeamRunService

        record = {"id": "team-run", "team_id": "team", "status": "running", "steps": []}
        repository = SimpleNamespace(
            data_dir=self.repository.data_dir,
            put_team_run=Mock(),
            get_team_run=Mock(side_effect=lambda *_ids: dict(record)),
        )
        teams = TeamRunService(repository, None, SimpleNamespace(run_admission=self.capacity))
        fence = self.capacity.store.team_fence(record["id"])
        try:
            self.assertEqual(teams._heal_if_stale(record)["status"], "running")
            repository.put_team_run.assert_not_called()
        finally:
            release(fence)
        self.assertEqual(teams._heal_if_stale(record)["status"], "failed")

    async def test_stale_read_does_not_overwrite_a_team_run_that_just_completed(self):
        from xnobrain.services.team_runs import TeamRunService

        finished = {
            "id": "team-run",
            "team_id": "team",
            "status": "completed",
            "steps": [],
            "orchestrator_summary": "final answer",
        }
        repository = SimpleNamespace(
            data_dir=self.repository.data_dir,
            put_team_run=Mock(),
            get_team_run=Mock(return_value=finished),
        )
        teams = TeamRunService(repository, None, SimpleNamespace(run_admission=self.capacity))
        # Read while running; the executor finished before the repair check.
        stale = {"id": "team-run", "team_id": "team", "status": "running", "steps": []}
        healed = teams._heal_if_stale(stale)
        self.assertEqual(healed["status"], "completed")
        self.assertEqual(healed["orchestrator_summary"], "final answer")
        repository.put_team_run.assert_not_called()

    async def test_local_disable_blocks_existing_offer_but_allows_receipts(self):
        client = AdmissionClient(AsyncMock())
        client.call = AsyncMock()
        with patch("xnobrain.integrations.run_admission.enabled", return_value=False):
            with self.assertRaises(ServiceError) as error:
                await client.claim({"id": "grant", "nonce": "n"})
            self.assertEqual(error.exception.code, "capacity_feature_disabled")
            client.call.assert_not_awaited()
            await client.receipt({"id": "grant"}, "finished")
            client.call.assert_awaited_once()

    async def asyncSetUp(self):
        await fixtures.ConversationRunServiceTests.asyncSetUp(self)
        self.client = AsyncMock()
        self.offer = {"id": "admission1", "state": "waiting", "reason_code": self.pressure_reason}
        self.client.register.return_value = self.offer
        self.client.observe.return_value = self.offer
        self.client.claim.return_value = {
            **self.offer,
            "state": "starting",
            "nonce": "nonce",
            "runtime_boot": "boot",
        }
        self.platform = SimpleNamespace(
            conversation_runs=self.service,
            repository=self.repository,
            agents=self.agents,
            runtime_updates=SimpleNamespace(require_dispatch=lambda: None),
        )
        self.capacity = RunAdmissionService(self.platform, self.client)
        self.service.capacity = self.capacity

    async def asyncTearDown(self):
        await fixtures.ConversationRunServiceTests.asyncTearDown(self)

    async def test_next_queued_root_cannot_inherit_finishing_task_lineage(self):
        record = await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.client.register.return_value = {**self.offer, "state": "offered"}
        self.platform.runtime_updates.require_dispatch = lambda: require_admission(
            self.repository.data_dir
        )
        updates = RuntimeUpdateRepository(self.repository)
        with WorkspaceActivity(self.repository.data_dir):
            updates.save_maintenance(
                {
                    "operation_id": "upd_wait",
                    "generation": 1,
                    "target": {},
                    "dispatch_paused": True,
                    "kind": "runtime_source",
                }
            )
            # Even if this callback was created by an admitted executor, its
            # next queue item is a new logical task and must remain waiting.
            await self.capacity._tick(self.capacity.store.pending()[0])
            self.client.claim.assert_not_awaited()
            self.assertFalse(self.agents.received)
            with WorkspaceActivity(self.repository.data_dir):
                pass
        self.assertEqual(self.capacity.store.pending()[0]["state"], "waiting")
        self.assertEqual(
            self.repository.get_conversation_run("agent-one", "session-one", record["id"])[
                "status"
            ],
            "queued",
        )
        updates.clear_maintenance()
        self.client.observe.return_value = {**self.offer, "state": "offered"}
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.client.claim.assert_awaited_once()

    async def test_mcp_grant_is_kept_in_memory_and_removed_from_queue_payload(self):
        persisted = {}
        self.capacity.store.enqueue = lambda _record, payload: persisted.update(payload)
        self.capacity.store.update = lambda *_args: None
        self.capacity.files = SimpleNamespace(put_conversation_run=lambda _record: None)
        self.capacity.runs = SimpleNamespace(_append=lambda record, _event: record)
        record = {
            "id": "mcp-grant-run",
            "agent_id": "agent-one",
            "conversation_id": "session-one",
            "capacity": {},
        }
        with patch("xnobrain.integrations.run_admission.requires_immediate", return_value=False):
            self.capacity.enqueue(
                record,
                {"_mcp_grant": "private-mcp-grant"},
                TrustedRequestContext(mcp_grant="private-mcp-grant"),
            )

        self.assertNotIn("_mcp_grant", persisted)
        self.assertNotIn("mcp_grant", persisted["principal"])
        self.assertNotIn("private-mcp-grant", repr(persisted))
        self.assertEqual(self.capacity.mcp_grants[record["id"]], "private-mcp-grant")

    async def _dispatch_signed_run(self, trusted, context, conversation_id):
        """Queue one signed run and dispatch it through the coordinator."""
        stored = {
            **{k: v for k, v in context.items() if k != "channel_platform"},
            "agent_id": "agent-one",
            "conversation_id": conversation_id,
            "actor_user_id": trusted.subject,
            "actor_tenant_id": trusted.tenant_id,
        }
        self.repository.create_conversation_context(
            self.repository.live_profile_path("agent-one"),
            stored,
        )
        record = await self.service.start_run(
            "agent-one",
            conversation_id,
            {"input": "Connect Notion"},
            ownership_context=stored,
            trusted_context=trusted,
        )
        self.client.register.return_value = {**self.offer, "state": "offered"}
        self.client.observe.return_value = {**self.offer, "state": "offered"}
        row = next(row for row in self.capacity.store.pending() if row["id"] == record["id"])
        await self.capacity._tick(row)
        for _ in range(200):
            if self.agents.received.get("run_id") == record["id"]:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.agents.received.get("run_id"), record["id"])
        return record

    async def test_organization_management_grant_restores_connect_principal(self):
        trusted = TrustedRequestContext(
            subject="owner",
            tenant_id="organization-org-1",
            organization_id="org-1",
            channel_manage_agent_id="agent-one",
        )
        await self._dispatch_signed_run(trusted, self._organization_context(), "session-one")
        self.assertEqual(self.agents.received["_channel_connect_principal"], trusted)
        self.assertNotIn("_agent_maker_principal", self.agents.received)
        self.assertNotIn("_custom_page_principal", self.agents.received)

    async def test_organization_run_without_grant_does_not_restore_maker_principal(self):
        trusted = TrustedRequestContext(
            subject="owner",
            tenant_id="organization-org-1",
            organization_id="org-1",
        )
        await self._dispatch_signed_run(trusted, self._organization_context(), "session-one")
        self.assertNotIn("_agent_maker_principal", self.agents.received)

    async def test_organization_run_with_other_agent_grant_is_not_restored(self):
        trusted = TrustedRequestContext(
            subject="owner",
            tenant_id="organization-org-1",
            organization_id="org-1",
            channel_manage_agent_id="other-agent",
        )
        await self._dispatch_signed_run(trusted, self._organization_context(), "session-one")
        self.assertNotIn("_agent_maker_principal", self.agents.received)

    async def test_personal_run_still_restores_maker_principal(self):
        from xnobrain.services.conversations import ConversationsServiceMixin

        trusted = TrustedRequestContext(subject="owner", tenant_id="tenant")
        await self._dispatch_signed_run(
            trusted, ConversationsServiceMixin._personal_context(), "session-one"
        )
        self.assertEqual(self.agents.received["_agent_maker_principal"], trusted)

    async def test_interrupted_room_admission_does_not_persist_or_replay_curated_input(self):
        conversation = f"{SESSION_PREFIX}queued"
        # Queue recovery is independent of the installed Hermes room capabilities.
        with patch("xnobrain.integrations.team_room_isolation.available", return_value=True):
            record = await self.service.start_run(
                "agent-one",
                conversation,
                {"input": "curated room history", "_room_isolated": True},
            )
        row = self.capacity.store.pending()[0]
        self.assertNotIn("curated room history", repr(row))
        self.assertNotIn("input", row["payload"])
        self.assertNotIn("message", row["payload"])
        self.assertEqual(self.capacity.room_inputs[record["id"]]["input"], "curated room history")

        restarted = RunAdmissionService(self.platform, self.client)
        await restarted._tick(row)
        failed = self.repository.get_conversation_run("agent-one", conversation, record["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "interrupted_by_restart")
        self.client.register.assert_not_awaited()
        self.assertFalse(self.agents.received)

    async def test_drain_during_capacity_claim_allows_admitted_task_handoff(self):
        await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.client.register.return_value = {**self.offer, "state": "offered"}
        self.platform.runtime_updates.require_dispatch = lambda: require_admission(
            self.repository.data_dir
        )
        updates = RuntimeUpdateRepository(self.repository)

        async def claim(_offer):
            self.assertTrue(execution_active(self.repository.data_dir, "agent-one"))
            updates.save_maintenance(
                {
                    "operation_id": "upd_wait",
                    "generation": 1,
                    "target": {},
                    "dispatch_paused": True,
                    "kind": "runtime_source",
                }
            )
            return {**self.offer, "state": "starting", "nonce": "nonce", "runtime_boot": "boot"}

        self.client.claim.side_effect = claim
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.assertEqual(self.capacity.store.pending()[0]["state"], "running")
        await asyncio.sleep(0.01)
        self.assertTrue(self.agents.received)
        updates.clear_maintenance()

    async def test_wait_is_durable_without_activity_and_dispatches_once(self):
        record = await self.service.start_run(
            "agent-one", "session-one", {"input": "hello", "idempotency_key": "once"}
        )
        self.assertEqual(record["capacity"]["state"], "waiting")
        self.assertIsNone(record["started_at"])
        self.assertFalse(execution_active(self.repository.data_dir, "agent-one"))
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.assertFalse(self.agents.received)
        self.assertEqual(
            self.service.get_run("agent-one", "session-one", record["id"])["capacity"][
                "reason_code"
            ],
            self.pressure_reason,
        )
        # A fresh service recovers the accepted identity and private payload.
        self.service = ConversationRunService(self.repository, self.agents, self.analytics)
        self.platform.conversation_runs = self.service
        self.capacity = RunAdmissionService(self.platform, self.client)
        self.service.capacity = self.capacity
        replay = await self.service.start_run(
            "agent-one", "session-one", {"input": "hello", "idempotency_key": "once"}
        )
        self.assertEqual(record["id"], replay["id"])
        self.client.observe.return_value = {**self.offer, "state": "offered", "nonce": "nonce"}
        await self.capacity._tick(self.capacity.store.pending()[0])
        await asyncio.sleep(0.01)
        self.assertEqual(self.agents.received["run_id"], record["id"])
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.client.claim.assert_awaited_once()
        self.agents.release.set()
        await self.agents.finished.wait()

    async def test_cancel_wait_never_dispatches(self):
        record = await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        await self.service.cancel_run("agent-one", "session-one", record["id"])
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.assertEqual(self.capacity.store.pending(), [])
        self.assertFalse(self.agents.received)
        self.client.claim.assert_not_awaited()

    async def test_ambiguous_start_is_not_replayed(self):
        record = await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.capacity.store.update(record["id"], "starting", self.client.claim.return_value)
        await self.capacity._tick(self.capacity.store.pending()[0])
        current = self.service.get_run("agent-one", "session-one", record["id"])
        self.assertEqual(current["status"], "failed")
        self.assertFalse(self.agents.received)

    async def test_immediate_rejection_leaves_no_executable_hidden_queue(self):
        with immediate_submission(), self.assertRaises(ServiceError) as caught:
            await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.assertEqual(caught.exception.status, 503)
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.assertEqual(self.capacity.store.pending(), [])
        self.client.claim.assert_not_awaited()

    async def test_immediate_rejection_logs_waiting_reason(self):
        with (
            self.assertLogs("xnobrain.services.run_admission", "WARNING") as logs,
            immediate_submission(),
            self.assertRaises(ServiceError) as caught,
        ):
            await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.assertEqual(caught.exception.code, "capacity_service_unavailable")
        entry = logs.records[-1]
        self.assertEqual(entry.event, "run_admission_immediate_rejected")
        self.assertEqual(entry.error, self.pressure_reason)
        self.assertEqual(entry.agent_id, "agent-one")

    async def test_immediate_rejection_logs_hidden_dispatch_error(self):
        def blocked():
            raise ServiceError("paused", status=409, code="runtime_update_active")

        self.platform.runtime_updates = SimpleNamespace(require_dispatch=blocked)
        self.client.register.return_value = {**self.offer, "state": "offered", "nonce": "n"}
        with (
            self.assertLogs("xnobrain.services.run_admission", "WARNING") as logs,
            immediate_submission(),
            self.assertRaises(ServiceError) as caught,
        ):
            await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.assertEqual(caught.exception.code, "capacity_service_unavailable")
        entry = logs.records[-1]
        self.assertEqual(entry.error, "runtime_update_active")
        self.assertEqual(entry.http_status_code, 409)
        self.assertEqual(entry.error_type, "ServiceError")
        self.assertNotIn("hello", entry.getMessage())

    async def test_lost_claim_response_recovers_without_execution(self):
        record = await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.capacity.store.update(record["id"], "claiming", self.client.claim.return_value)
        self.client.observe.return_value = self.client.claim.return_value
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.client.receipt.assert_awaited_with(self.client.claim.return_value, "aborted")
        self.assertEqual(self.capacity.store.pending()[0]["state"], "waiting")
        self.assertFalse(self.agents.received)

    async def test_browser_parent_id_does_not_skip_admission(self):
        record = await self.service.start_run(
            "agent-one", "session-one", {"input": "hello", "parent_run_id": "forged"}
        )
        self.assertEqual(record["capacity"]["state"], "waiting")
        self.assertFalse(self.agents.received)

    async def test_cancel_during_claim_prevents_executor_handoff(self):
        record = await self.service.start_run("agent-one", "session-one", {"input": "hello"})
        self.client.register.return_value = {**self.offer, "state": "offered", "nonce": "nonce"}

        async def claim(_offer):
            await self.capacity.cancel(record)
            return self.client.claim.return_value

        self.client.claim.side_effect = claim
        await self.capacity._tick(self.capacity.store.pending()[0])
        self.assertFalse(self.agents.received)
        self.client.receipt.assert_awaited_with(self.client.claim.return_value, "cancelled")

    @patch("xnobrain.services.run_admission.managed", new=lambda: True)
    async def test_admit_ephemeral_cancels_instead_of_requeuing_on_error(self):
        self.client.register.return_value = {**self.offer, "state": "offered", "nonce": "nonce"}
        with self.assertRaises(RuntimeError):
            async with self.capacity.admit_ephemeral("trun_fail", kind="team"):
                raise RuntimeError("boom")
        self.client.receipt.assert_awaited_with(self.client.claim.return_value, "cancelled")

    def _organization_context(self, conversation_id="session-one"):
        return {
            "schema_version": 1,
            "id": "org-1",
            "owner_kind": "organization",
            "organization_id": "org-1",
            "payer_kind": "organization",
            "sponsor_grant_id": None,
            "state": "active",
            "conversation_id": conversation_id,
            "agent_id": "agent-one",
            "actor_user_id": "organization:org-1",
            "actor_tenant_id": "organization-org-1",
            "executor_workspace_id": None,
            "created_at": "2026-01-01T00:00:00Z",
            "legacy_backfill": False,
            "channel_platform": "zalo",
        }

    async def _start_organization_run(self, *, channel_manage_agent_id, body=None):
        context = self._organization_context()
        self.repository.create_conversation_context(
            self.repository.live_profile_path("agent-one"),
            context,
        )
        trusted = TrustedRequestContext(
            subject="admin",
            tenant_id="organization-org-1",
            organization_id="org-1",
            channel_manage_agent_id=channel_manage_agent_id,
        )
        record = await self.service.start_run(
            "agent-one",
            "session-one",
            body or {"input": "connect zalo"},
            ownership_context=context,
            trusted_context=trusted,
        )
        self.client.register.return_value = {**self.offer, "state": "offered", "nonce": "nonce"}
        return record, trusted

    async def test_organization_channel_manager_reaches_the_dispatch_payload(self):
        record, trusted = await self._start_organization_run(
            channel_manage_agent_id="agent-one",
            body={"input": "connect zalo", "_channel_connect_principal": "forged"},
        )
        await self.capacity._tick(self.capacity.store.pending()[0])
        await asyncio.sleep(0.01)
        self.assertEqual(self.agents.received["_channel_connect_principal"], trusted)
        self.assertNotIn("_agent_maker_principal", self.agents.received)
        self.assertNotIn("_channel_connect_principal", record)
        persisted = self.repository.get_conversation_run("agent-one", "session-one", record["id"])
        self.assertNotIn("_channel_connect_principal", persisted)

    async def test_organization_run_without_or_mismatched_channel_grant_gets_no_principal(self):
        record = {"agent_id": "agent-one", "ownership_context": {"owner_kind": "organization"}}
        for trusted in (
            TrustedRequestContext(
                subject="admin",
                tenant_id="organization-org-1",
                organization_id="org-1",
            ),
            TrustedRequestContext(
                subject="admin",
                tenant_id="organization-org-1",
                organization_id="org-1",
                channel_manage_agent_id="other-agent",
            ),
        ):
            with self.subTest(trusted=trusted):
                self.assertEqual(self.capacity._dispatch_principals(record, trusted), {})

    async def test_personal_run_never_receives_the_channel_connect_principal(self):
        from xnobrain.services.conversations import ConversationsServiceMixin

        context = {
            **ConversationsServiceMixin._personal_context(),
            "conversation_id": "session-one",
            "agent_id": "agent-one",
            "actor_user_id": "owner",
            "actor_tenant_id": "tenant",
        }
        self.repository.create_conversation_context(
            self.repository.live_profile_path("agent-one"),
            context,
        )
        trusted = TrustedRequestContext(
            subject="owner",
            tenant_id="tenant",
            channel_manage_agent_id="agent-one",
        )
        await self.service.start_run(
            "agent-one",
            "session-one",
            {"input": "hello"},
            ownership_context=context,
            trusted_context=trusted,
        )
        self.client.register.return_value = {**self.offer, "state": "offered", "nonce": "nonce"}
        await self.capacity._tick(self.capacity.store.pending()[0])
        await asyncio.sleep(0.01)
        self.assertEqual(self.agents.received["_agent_maker_principal"], trusted)
        self.assertNotIn("_channel_connect_principal", self.agents.received)

    async def test_personal_run_principals_never_include_channel_connect(self):
        trusted = TrustedRequestContext(subject="owner", tenant_id="tenant")
        principals = self.capacity._dispatch_principals(
            {"agent_id": "agent-one", "ownership_context": {"owner_kind": "personal"}},
            trusted,
        )
        self.assertEqual(
            principals,
            {"_custom_page_principal": trusted, "_agent_maker_principal": trusted},
        )

    async def test_channel_connect_principal_is_not_persisted_to_the_queue_payload(self):
        persisted = {}
        self.capacity.store.enqueue = lambda _record, payload: persisted.update(payload)
        self.capacity.store.update = lambda *_args: None
        self.capacity.files = SimpleNamespace(put_conversation_run=lambda _record: None)
        self.capacity.runs = SimpleNamespace(_append=lambda record, _event: record)
        record = {
            "id": "channel-connect-run",
            "agent_id": "agent-one",
            "conversation_id": "session-one",
            "capacity": {},
        }
        with patch("xnobrain.integrations.run_admission.requires_immediate", return_value=False):
            self.capacity.enqueue(
                record,
                {"_channel_connect_principal": "forged"},
                TrustedRequestContext(
                    subject="admin",
                    tenant_id="organization-org-1",
                    organization_id="org-1",
                    channel_manage_agent_id="agent-one",
                ),
            )

        self.assertNotIn("_channel_connect_principal", persisted)
        self.assertNotIn("forged", repr(persisted))


class CPUCapacityQueueTests(CapacityQueueTests):
    pressure_reason = "pool_cpu_pressure"


class DelegatedTeamAdmissionTests(unittest.TestCase):
    def test_context_and_repository_reach_the_scoped_queue(self):
        from xnobrain.services.organization_team_executions import _ExecutionAdmission
        from xnobrain.services.personal_delegated_executions import _PersonalAdmission

        repository = object()
        for adapter, scope in [
            (_ExecutionAdmission, {"organization_id": "org-a"}),
            (_PersonalAdmission, {"personal_execution": True}),
        ]:
            with self.subTest(adapter=adapter.__name__):
                capacity = Mock()
                admission = adapter(
                    capacity, repository, *([] if adapter is _PersonalAdmission else ["org-a"])
                )
                context = {"workflow_id": "wf-1", "attempt": 2}
                admission.enqueue_team({}, {}, [], execution_context=context)
                capacity.enqueue_team.assert_called_once_with(
                    {}, {}, [], repository=repository, execution_context=context, **scope
                )


class TeamAdmissionTerminalizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.ConversationRunServiceTests.asyncSetUp(self)
        from xnobrain.services.team_runs import TeamRunService

        self.client = AsyncMock()
        self.offer = {"id": "adm_team_1", "state": "offered", "nonce": "n1"}
        self.client.register.return_value = self.offer
        self.client.observe.return_value = self.offer
        self.r3_adapter = Mock()
        self.r3_adapter.build_context = Mock(
            side_effect=lambda ctx, **kw: SimpleNamespace(
                binding_id=ctx.get("binding_id") or ctx.get("delegation_id") or "bind_1",
                project_id=ctx.get("project_id") or "prj_1",
                run_id=kw.get("run_id"),
            )
        )
        self.r3_adapter.terminalize_execution = AsyncMock()
        self.team = {
            "id": "team_wf_1",
            "name": "Briefing Team",
            "orchestrator_id": "agent-one",
            "enabled": True,
            "members": [{"agent_id": "agent-one", "role": "Lead", "enabled": True}],
            "workflow": [{"id": "step_1", "agent_id": "agent-one", "task": "Draft"}],
        }
        self.repository.put_team(self.team)
        self.platform = SimpleNamespace(
            conversation_runs=self.service,
            repository=self.repository,
            agents=self.agents,
            get_team=lambda tid: self.repository.get_team(tid),
            runtime_updates=SimpleNamespace(require_dispatch=lambda: None),
        )
        self.capacity = RunAdmissionService(self.platform, self.client)
        self.platform.run_admission = self.capacity
        self.teams = TeamRunService(
            self.repository,
            self.agents,
            self.platform,
            r3_adapter=self.r3_adapter,
        )
        self.teams._require_execution_budgets = AsyncMock()
        self.platform.team_runs = self.teams

    async def asyncTearDown(self):
        await fixtures.ConversationRunServiceTests.asyncTearDown(self)

    def _execution_context(self) -> dict[str, object]:
        return {
            "org_id": "org_acme",
            "organization_id": "org_acme",
            "team_id": "team_sales",
            "actor_id": "u_mai",
            "delegator_user_id": "u_mai",
            "workflow_id": "wf_daily",
            "workflow_version": 4,
            "workflow_name": "Daily digest",
            "project_id": "prj_alpha",
            "binding_id": "bind_alpha_1",
            "delegation_id": "bind_alpha_1",
            "document_access_context": {
                "organization_id": "org_acme",
                "project_id": "prj_alpha",
                "binding_id": "bind_alpha_1",
            },
            "result_review": "required",
            "org_result_review_required": True,
            "run_kind": "manual",
            "trigger": "manual",
            "attempt": 1,
        }

    def _enqueue_team_run(self, run_id: str, exec_ctx: dict[str, object]) -> dict[str, object]:
        record = {
            "id": run_id,
            "team_id": self.team["id"],
            "orchestrator_id": "agent-one",
            "status": "pending",
            "mode": "async",
            "revision": 0,
            "created_at": "2026-12-14T00:00:00Z",
            "steps": [{"id": "step_1", "agent_id": "agent-one", "status": "pending"}],
        }
        return self.capacity.enqueue_team(
            record, self.team, self.team["workflow"], execution_context=exec_ctx
        )

    async def test_interrupted_starting_team_run_emits_terminal_event_and_terminalizes_binding(
        self,
    ):
        exec_ctx = self._execution_context()
        self._enqueue_team_run("run_start_crash", exec_ctx)
        self.capacity.store.update("run_start_crash", "starting", self.offer)
        # Simulate process restart with empty in-memory run contexts.
        self.teams._run_contexts.clear()

        row = self.capacity.store.pending()[0]
        await self.capacity._tick_team(row, teams=self.teams)

        final = self.repository.get_team_run(self.team["id"], "run_start_crash")
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"], "interrupted_by_restart")

        feed = self.teams.execution_events.list_events(run_id="run_start_crash")
        failed = [ev for ev in feed["events"] if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["organization_id"], "org_acme")
        self.assertEqual(failed[0]["workflow_id"], "wf_daily")
        self.assertEqual(failed[0]["workflow_version"], 4)
        self.assertEqual(failed[0]["actor"]["delegator_user_id"], "u_mai")
        self.assertEqual(failed[0]["error"]["code"], "interrupted_by_restart")

        self.r3_adapter.terminalize_execution.assert_awaited_once()
        _, kwargs = self.r3_adapter.terminalize_execution.await_args
        self.assertEqual(kwargs["status"], "failed")

    async def test_invalid_queued_team_run_emits_terminal_event_and_terminalizes_binding(self):
        exec_ctx = self._execution_context()
        # Omit result_review / org_result_review_required to trigger 422 review_policy_missing.
        invalid_ctx = {
            k: v
            for k, v in exec_ctx.items()
            if k not in {"result_review", "org_result_review_required"}
        }
        self._enqueue_team_run("run_invalid_policy", invalid_ctx)
        self.teams._run_contexts.clear()

        row = self.capacity.store.pending()[0]
        await self.capacity._tick_team(row, teams=self.teams)

        final = self.repository.get_team_run(self.team["id"], "run_invalid_policy")
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"], "review_policy_missing")

        feed = self.teams.execution_events.list_events(run_id="run_invalid_policy")
        failed = [ev for ev in feed["events"] if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["organization_id"], "org_acme")
        self.assertEqual(failed[0]["workflow_id"], "wf_daily")
        self.assertEqual(failed[0]["actor"]["delegator_user_id"], "u_mai")
        self.assertEqual(failed[0]["error"]["code"], "review_policy_missing")

        self.r3_adapter.terminalize_execution.assert_awaited_once()
        _, kwargs = self.r3_adapter.terminalize_execution.await_args
        self.assertEqual(kwargs["status"], "failed")

    async def test_interrupted_running_stale_team_run_preserves_identity_and_terminalizes_binding(
        self,
    ):
        exec_ctx = self._execution_context()
        self._enqueue_team_run("run_stale_running", exec_ctx)
        self.capacity.store.update("run_stale_running", "running", self.offer)
        self.teams._run_contexts.clear()
        self.teams._active.clear()

        row = self.capacity.store.pending()[0]
        await self.capacity._tick_team(row, teams=self.teams)

        final = self.repository.get_team_run(self.team["id"], "run_stale_running")
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"], "interrupted_by_restart")

        feed = self.teams.execution_events.list_events(run_id="run_stale_running")
        failed = [ev for ev in feed["events"] if ev["event_type"] == "run.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["organization_id"], "org_acme")
        self.assertEqual(failed[0]["workflow_id"], "wf_daily")
        self.assertEqual(failed[0]["actor"]["delegator_user_id"], "u_mai")

        self.r3_adapter.terminalize_execution.assert_awaited_once()
        _, kwargs = self.r3_adapter.terminalize_execution.await_args
        self.assertEqual(kwargs["status"], "failed")

    async def test_enqueue_team_scrubs_credentials_nested_and_direct(self):
        import json
        import sqlite3

        from xnobrain.repositories.base import StoreError

        read_sentinel = "SENTINEL_READ_GRANT_TOKEN_9911"
        mcp_sentinel = "SENTINEL_STEP_MCP_GRANT_TOKEN_8822"
        nested_sentinel = "SENTINEL_NESTED_DOC_GRANT_7733"
        exec_ctx = {
            **self._execution_context(),
            "read_grant": read_sentinel,
            "step_mcp_grants": {
                "step_1": {
                    "grant": mcp_sentinel,
                    "catalog_id": "xno-financial-statements",
                    "allowed_tools": ["get_vnindex"],
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            },
            "document_access_context": {
                "organization_id": "org_acme",
                "project_id": "prj_alpha",
                "read_grant": nested_sentinel,
            },
        }
        self._enqueue_team_run("run_scrub_1", exec_ctx)

        with sqlite3.connect(self.capacity.store.path) as db:
            raw_payload = db.execute(
                "SELECT payload FROM pending_runs WHERE id=?", ("run_scrub_1",)
            ).fetchone()[0]
        self.assertNotIn(read_sentinel, raw_payload)
        self.assertNotIn(mcp_sentinel, raw_payload)
        self.assertNotIn(nested_sentinel, raw_payload)

        parsed = json.loads(raw_payload)
        persisted_ctx = parsed["execution_context"]
        self.assertEqual(persisted_ctx["required_mcp_step_ids"], ["step_1"])
        self.assertTrue(persisted_ctx["requires_fresh_mcp_grants"])
        self.assertTrue(persisted_ctx["requires_fresh_read_grant"])
        self.assertNotIn("read_grant", persisted_ctx)
        self.assertNotIn("step_mcp_grants", persisted_ctx)
        self.assertNotIn("read_grant", persisted_ctx["document_access_context"])

        # Execution events and run state snapshots must also contain zero credential sentinels.
        run_state_text = json.dumps(self.teams.execution_events.get_run_state("run_scrub_1"))
        events_text = json.dumps(self.teams.execution_events.list_events(run_id="run_scrub_1"))
        for blob in (run_state_text, events_text):
            self.assertNotIn(read_sentinel, blob)
            self.assertNotIn(mcp_sentinel, blob)
            self.assertNotIn(nested_sentinel, blob)

        # Direct repository enqueue must fail closed if raw credentials remain.
        with self.assertRaises(StoreError) as err:
            self.capacity.store.enqueue(
                {"id": "run_raw_reject", "agent_id": "a1", "conversation_id": "c1"},
                {
                    "_kind": "team",
                    "execution_context": {"step_mcp_grants": {"step_1": {"grant": "tok"}}},
                },
            )
        self.assertEqual(err.exception.code, "admission_credential_persistence_blocked")

    async def test_legacy_queue_credential_migration_is_atomic_idempotent_and_safe_on_error(self):
        import json
        import sqlite3

        from xnobrain.repositories.base import StoreError

        orch_id = self.team["orchestrator_id"]
        legacy_token = "LEGACY_RAW_MCP_TOKEN_5544"
        legacy_read = "LEGACY_RAW_READ_TOKEN_6655"
        legacy_payload = {
            "_kind": "team",
            "_record": {
                "id": "run_legacy_1",
                "team_id": self.team["id"],
                "orchestrator_id": orch_id,
            },
            "team": self.team,
            "workflow": self.team["workflow"],
            "execution_context": {
                **self._execution_context(),
                "read_grant": legacy_read,
                "step_mcp_grants": {
                    "step_1": {"grant": legacy_token, "allowed_tools": ["get_vnindex"]}
                },
            },
        }
        with sqlite3.connect(self.capacity.store.path) as db:
            db.execute(
                "INSERT INTO pending_runs VALUES (?,?,?,?,?,?,?)",
                (
                    "run_legacy_1",
                    orch_id,
                    self.team["id"],
                    "waiting",
                    json.dumps(legacy_payload),
                    "{}",
                    100.0,
                ),
            )
            db.commit()

        # First migration scrubs credentials and preserves required_mcp_step_ids.
        changed_1 = self.capacity.store.migrate_scrub_team_credentials()
        self.assertEqual(changed_1, 1)
        rows_after_1 = self.capacity.store.pending()
        self.assertEqual(len(rows_after_1), 1)
        self.assertEqual(rows_after_1[0]["id"], "run_legacy_1")
        self.assertEqual(rows_after_1[0]["state"], "waiting")
        ctx_after_1 = rows_after_1[0]["payload"]["execution_context"]
        self.assertEqual(ctx_after_1["required_mcp_step_ids"], ["step_1"])
        self.assertNotIn("step_mcp_grants", ctx_after_1)
        self.assertNotIn("read_grant", ctx_after_1)

        # Second migration is a no-op and preserves required_mcp_step_ids.
        changed_2 = self.capacity.store.migrate_scrub_team_credentials()
        self.assertEqual(changed_2, 0)
        rows_after_2 = self.capacity.store.pending()
        self.assertEqual(
            rows_after_2[0]["payload"]["execution_context"]["required_mcp_step_ids"], ["step_1"]
        )

        # Corrupt JSON row rolls back entire migration transaction without modifying valid rows.
        with sqlite3.connect(self.capacity.store.path) as db:
            db.execute(
                "INSERT INTO pending_runs VALUES (?,?,?,?,?,?,?)",
                ("run_legacy_2", orch_id, self.team["id"], "waiting", "{corrupt", "{}", 101.0),
            )
            db.commit()
        with self.assertRaises(StoreError) as err:
            self.capacity.store.migrate_scrub_team_credentials()
        self.assertEqual(err.exception.code, "admission_migration_failed")

    async def test_manual_run_missing_grants_after_restart_fails_closed_without_tool_execution(
        self,
    ):
        exec_ctx = {
            **self._execution_context(),
            "run_kind": "manual",
            "trigger": "manual",
            "step_mcp_grants": {
                "step_1": {
                    "grant": "manual-token-lost-on-restart",
                    "catalog_id": "xno-financial-statements",
                    "allowed_tools": ["get_vnindex"],
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            },
        }
        self._enqueue_team_run("run_manual_restart_1", exec_ctx)
        # Simulate restart: in-memory contexts cleared while SQLite has scrubbed payload.
        self.teams._run_contexts.clear()
        self.teams._drive = AsyncMock()
        self.client.register.return_value = {**self.offer, "state": "offered", "nonce": "n1"}

        row = self.capacity.store.pending()[0]
        await self.capacity._tick_team(row, teams=self.teams)

        self.teams._drive.assert_not_awaited()
        self.client.claim.assert_not_awaited()
        final = self.repository.get_team_run(self.team["id"], "run_manual_restart_1")
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["error"], "reauthorization_required")
