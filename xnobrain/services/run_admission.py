"""One durable workspace queue coordinator; accepted runs outlive UI connections."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from datetime import UTC, datetime

from opentelemetry import trace

from ..integrations.run_admission import BOOT_ID, AdmissionClient, admitted_root, managed
from ..repositories.base import StoreError
from ..repositories.custom_page_locks import (
    ConversationLease,
    ExecutionLease,
    acquire,
    release,
)
from ..repositories.run_admission import AdmissionRepository, scrub_team_payload
from ..repositories.runtime_update_gate import independent_dispatch
from ..trusted_context import TrustedRequestContext
from .base import ServiceError


class RunAdmissionService:
    def __init__(self, platform, client=None):
        self.platform = platform
        self.runs = platform.conversation_runs
        self.files = platform.repository
        self.store = AdmissionRepository(self.files.data_dir)
        self.client = client or AdmissionClient()
        self.task = None
        self.guards = {}
        self.xno_data_grants = {}
        self.mcp_grants = {}
        self.room_inputs = {}
        self._wake = asyncio.Event()
        self._event_loop = None
        self._credentials_migrated = False

    def _ensure_credentials_migrated(self):
        if not self._credentials_migrated:
            self.store.migrate_scrub_team_credentials()
            self._credentials_migrated = True

    async def start(self):
        self._ensure_credentials_migrated()
        if self.task is None:
            self._event_loop = asyncio.get_running_loop()
            self.task = asyncio.create_task(self._loop(), name="agent-capacity-queue")

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        await self.client.close()

    def enqueue(self, record, payload, trusted, guard=None):
        from ..integrations.run_admission import requires_immediate

        private = dict(payload)
        for name in (
            "_agent_maker_principal",
            "_brain_workspace_principal",
            "_channel_connect_principal",
            "_custom_page_principal",
        ):
            private.pop(name, None)
        host_authority = private.pop("_channel_host_authority", None)
        if host_authority is not None:
            private["_channel_host_authority_data"] = asdict(host_authority)
        private["principal"] = (
            asdict(trusted) if isinstance(trusted, TrustedRequestContext) else None
        )
        grant = private.pop("_xno_data_grant", None)
        mcp_grant = private.pop("_mcp_grant", None)
        if private["principal"]:
            private["principal"].pop("xno_data_grant", None)
            private["principal"].pop("mcp_grant", None)
        private["_record"] = record
        room_input = None
        if private.get("_room_isolated"):
            room_input = {
                name: private.pop(name)
                for name in (
                    "input",
                    "message",
                    "_room_file_root",
                    "_room_file_workspace",
                    "_room_workspace_guard",
                    "_room_workspace_operation",
                )
                if name in private
            }
        if requires_immediate():
            private["_immediate_boot"] = BOOT_ID
        self.store.enqueue(record, private)
        if room_input is not None:
            self.room_inputs[record["id"]] = room_input
        if grant:
            self.xno_data_grants[record["id"]] = grant
        if mcp_grant:
            self.mcp_grants[record["id"]] = mcp_grant
        self.files.put_conversation_run(record)
        self.store.update(record["id"], "waiting", {})
        if guard is not None:
            self.guards[record["id"]] = guard
        record = self.waiting(record, "capacity_recovering")
        if self._event_loop is not None and not self._event_loop.is_closed():
            # Start a new message now instead of at the next poll.
            self._event_loop.call_soon_threadsafe(self._wake.set)
        return record

    def waiting(self, record, reason):
        old = record.get("capacity") or {}
        capacity = {
            "state": "waiting",
            "reason_code": reason or "capacity_recovering",
            "queued_at": old.get("queued_at") or datetime.now(UTC).isoformat(),
            "retry_after_ms": 5000,
        }
        if old != capacity:
            record = self.runs._append(
                record,
                {
                    "event": "message",
                    "data": {
                        "event": "run.capacity_waiting",
                        "run_id": record["id"],
                        "capacity": capacity,
                    },
                },
            )
        return record

    async def cancel(self, record):
        # Persist cancellation before attempting the remote acknowledgement.
        record = self.runs._mark_terminal(record, "cancelled", "Queued task cancelled")
        self.guards.pop(record["id"], None)
        self.room_inputs.pop(record["id"], None)
        from ..integrations.xno_data_tools import release_grant

        await release_grant(
            record["conversation_id"], record["id"], self.xno_data_grants.pop(record["id"], None)
        )
        self.mcp_grants.pop(record["id"], None)
        return record

    async def _cancel_receipt(self, row):
        admission = row["admission"]
        if not admission:
            try:
                admission = await self.client.observe(row["id"])
            except ServiceError as error:
                if error.status in {400, 404}:
                    return  # Registration never committed.
                raise
        await self.client.receipt(admission, "cancelled")

    async def admit_immediate(self, record):
        cause = {"error": "dispatch_not_started", "error_type": "", "http_status_code": None}
        try:
            admission = await self.client.register(record["id"], immediate=True)
            self.store.update(record["id"], "waiting", admission)
            if admission["state"] == "offered":
                row = next(row for row in self.store.pending() if row["id"] == record["id"])
                await self._dispatch(row, record, admission)
                if record["id"] in self.runs._active:
                    return self.files.get_conversation_run(
                        record["agent_id"], record["conversation_id"], record["id"]
                    )
            else:
                cause["error"] = admission.get("reason_code") or "capacity_" + str(
                    admission.get("state") or "unknown"
                )
        except (ServiceError, StoreError) as error:
            cause = {
                "error": error.code,
                "error_type": type(error).__name__,
                "http_status_code": error.status,
            }
        # The public response stays generic; the log keeps the real cause.
        logging.getLogger(__name__).warning(
            "Immediate run admission rejected",
            extra={
                "event": "run_admission_immediate_rejected",
                "agent_id": record["agent_id"],
                "run_id": record["id"],
                **cause,
            },
        )
        # This API has no durable wait contract. Persist cancellation before the
        # HTTP rejection; the coordinator only has a cleanup obligation left.
        await self.cancel(record)
        raise ServiceError(
            "New tasks are temporarily unavailable; retry shortly",
            status=503,
            code="capacity_service_unavailable",
        )

    @asynccontextmanager
    async def admit_ephemeral(self, run_id, kind="team"):
        """Admit a short, non-durable run (a workflow test) for its lifetime only."""
        if not managed():
            yield None
            return
        try:
            admission = await self.client.register(run_id, kind, immediate=True)
            if admission["state"] == "offered":
                admission = await self.client.claim(admission)
        except (ServiceError, StoreError) as error:
            logging.getLogger(__name__).warning(
                "Ephemeral run admission rejected",
                extra={
                    "event": "run_admission_ephemeral_rejected",
                    "run_id": run_id,
                    "error": error.code,
                    "http_status_code": error.status,
                },
            )
            raise ServiceError(
                "New tasks are temporarily unavailable; retry shortly",
                status=503,
                code="capacity_service_unavailable",
            ) from None
        if admission["state"] != "starting":
            logging.getLogger(__name__).warning(
                "Ephemeral run admission rejected",
                extra={
                    "event": "run_admission_ephemeral_rejected",
                    "run_id": run_id,
                    "error": admission.get("reason_code") or "capacity_" + str(admission["state"]),
                },
            )
            if admission["state"] in {"offered", "waiting"}:
                with suppress(ServiceError):
                    await self.client.receipt(admission, "cancelled")
            raise ServiceError(
                "New tasks are temporarily unavailable; retry shortly",
                status=503,
                code="capacity_service_unavailable",
            )
        admission = {**admission, "runtime_boot": admission.get("runtime_boot") or BOOT_ID}
        final_state = "finished"
        try:
            with admitted_root(admission):
                with suppress(ServiceError):
                    await self.client.receipt(admission, "running")
                yield admission
        except BaseException:
            final_state = "cancelled"
            raise
        finally:
            with suppress(ServiceError):
                await self.client.receipt(admission, final_state)

    async def _loop(self):
        while True:
            self._wake.clear()
            descriptor = None
            try:
                descriptor = acquire(
                    self.files.data_dir, ".agent-capacity-coordinator.lock", shared=False
                )
                self._ensure_credentials_migrated()
                for row in self.store.pending():
                    # One unavailable/deleted task must not starve other roots.
                    with trace.get_tracer(__name__).start_as_current_span(
                        "run_admission.reconcile",
                        record_exception=False,
                        set_status_on_exception=False,
                    ):
                        try:
                            await self._tick(row)
                        except (StoreError, ServiceError, OSError, sqlite3.Error) as error:
                            logging.getLogger(__name__).warning(
                                "Run admission reconciliation failed",
                                extra={
                                    "event": "run_admission_reconcile_failed",
                                    "run_id": row["id"],
                                    "error": "reconciliation_failed",
                                    "error_type": type(error).__name__,
                                },
                            )
                from ..integrations.native_admission import reconcile_native

                await asyncio.to_thread(
                    reconcile_native, self.files.data_dir, self._native_source_exists
                )
            except (StoreError, ServiceError, OSError, sqlite3.Error) as error:
                logging.getLogger(__name__).warning(
                    "Run admission queue unavailable",
                    extra={
                        "event": "run_admission_queue_failed",
                        "error": "queue_unavailable",
                        "error_type": type(error).__name__,
                    },
                )
            finally:
                if descriptor is not None:
                    release(descriptor)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=5)

    def _native_source_exists(self, kind, key):
        """Release deleted/replaced native intents without changing recurrence rules."""
        if kind == "cron":
            _, profile, job_id, occurrence = key.split(":", 3)
            if profile not in self.platform.cron._profiles():
                return False
            jobs = self.platform.cron._native(profile, "list_jobs", True)
            return any(
                str(job["id"]) == job_id and str(job.get("next_run_at", "")) == occurrence
                for job in jobs
            )
        if kind == "kanban":
            from ..integrations import kanban as kb_adapter
            from ..integrations.kanban_admission import admission_key

            _, board, task_id, _, _ = key.split(":", 4)
            kb = self.platform.kanban._ready()
            if not kb.board_exists(board):
                return False
            with kb_adapter.connection(board) as connection:
                task = kb.get_task(connection, task_id)
                return task is not None and admission_key(connection, board, task_id, task) == key
        return True

    @independent_dispatch
    async def _tick(self, row):
        if row["payload"].get("_kind") == "team":
            if row["payload"].get("personal_execution"):
                await self.platform.personal_delegated_executions.reconcile_admission(row)
            elif row["payload"].get("organization_id"):
                await self.platform.organization_team_executions.reconcile_admission(row)
            else:
                await self._tick_team(row)
            return
        admission = row["admission"]
        try:
            record = self.files.get_conversation_run(row["agent"], row["conversation"], row["id"])
        except StoreError:
            if row["state"] == "prepared":
                # Recover the intent committed immediately before the public record.
                record = row["payload"]["_record"]
                self.files.put_conversation_run(record)
                self.store.update(row["id"], "waiting", admission)
                return
            # Deleted workspace content cannot authorize delayed execution.
            await self._cancel_receipt(row)
            self.store.remove(row["id"])
            self.room_inputs.pop(row["id"], None)
            return
        terminal = record["status"] in {"completed", "failed", "cancelled", "timed_out"}
        if (
            row["payload"].get("_immediate_boot")
            and row["state"] in {"prepared", "waiting"}
            and not terminal
        ):
            if row["payload"]["_immediate_boot"] != BOOT_ID:
                await self.cancel(record)
            return
        try:
            if terminal:
                if admission:
                    state = "finished" if row["state"] == "running" else "cancelled"
                    await self.client.receipt(admission, state)
                else:
                    await self._cancel_receipt(row)
                self.store.remove(row["id"])
                self.guards.pop(row["id"], None)
                self.room_inputs.pop(row["id"], None)
                self.runs.room_authorizations.pop(row["id"], None)
                return
            if row["state"] == "running":
                await self.client.receipt(admission, "running")
                if row["id"] not in self.runs._active:
                    self.runs._heal_if_stale(record)
                return
            if row["state"] == "starting":
                # A pre-executor crash cannot prove an external side effect did not occur.
                # Conservatively terminate locally and acknowledge, never rerun the root.
                self.runs._mark_terminal(
                    record, "failed", "Task start was interrupted; review before retrying"
                )
                return
            if row["payload"].get("_room_isolated") and row["id"] not in self.room_inputs:
                self.runs._mark_terminal(record, "failed", "interrupted_by_restart")
                return
            if not admission:
                admission = await self.client.register(row["id"])
                self.store.update(row["id"], "waiting", admission)
            else:
                admission = await self.client.observe(admission["id"])
            if row["state"] == "claiming" and admission["state"] == "starting":
                # The claim may have committed while its response was lost. No executor
                # is started until the separate 'starting' journal write, so abort safely.
                await self.client.receipt(admission, "aborted")
                self.store.update(row["id"], "waiting", {})
                return
            if admission["state"] == "offered":
                await self._dispatch(row, record, admission)
            elif admission["state"] in {"cancelled", "rejected", "finished"}:
                self.runs._mark_terminal(record, "cancelled", "Queued task is no longer eligible")
            else:
                self.waiting(record, admission.get("reason_code"))
        except (ServiceError, StoreError) as error:
            if not terminal:
                if (
                    error.status in {400, 401, 403, 404, 409, 422, 429}
                    and error.code != "capacity_conflict"
                ):
                    self.runs._mark_terminal(
                        record,
                        "failed",
                        error.code if row["payload"].get("_room_isolated") else str(error),
                    )
                else:
                    self.waiting(record, error.code)

    def _validate(self, record, payload, trusted):
        from .conversation_authority import require_binding

        self.platform.runtime_updates.require_dispatch()
        self.platform.agents.get_conversation(record["agent_id"], record["conversation_id"])
        if trusted is not None:
            require_binding(
                self.files,
                record["agent_id"],
                record["conversation_id"],
                trusted,
                active=True,
                expected=record.get("ownership_context") or {},
            )
        guard = self.guards.get(record["id"])
        if guard is not None:
            guard()
        if payload.get("_room_team_id"):
            self.platform.team_rooms._guard(
                payload["_room_team_id"], payload["_room_turn_id"], record["agent_id"]
            )
        if record.get("custom_page_datasets") is not None:
            pages = self.platform.custom_page
            pages.require_mutation()
            if record.get("custom_page_action"):
                action = record["custom_page_action"]
                pages.action_scope(record["agent_id"], action["id"], action["body"], trusted)
            owner = pages.authority(record["agent_id"], trusted)
            page = pages.repository.read(record["agent_id"], owner)
            if page["status"] != "active" or page["active"] != record["custom_page_revision"]:
                raise ServiceError(
                    "Queued action changed", status=409, code="custom_page_revision_conflict"
                )
            if record.get("custom_page_schedule"):
                schedule = pages.schedules.repository.get(
                    record["agent_id"], owner, record["custom_page_schedule"]
                )
                if schedule["state"] != "running" or schedule.get("run_id") != record["id"]:
                    raise ServiceError(
                        "Schedule is no longer active",
                        status=403,
                        code="custom_page_schedule_inactive",
                    )
        if record.get("ui_assistance"):
            scope = record["ui_assistance"]
            row = self.platform.ui_composition.repository.get(scope["owner"], scope["id"])
            self.platform.ui_composition.context(row["request"], trusted)
            if row["cancelled"]:
                raise ServiceError(
                    "Layout task cancelled", status=403, code="ui_assistance_cancelled"
                )

    @staticmethod
    def _dispatch_principals(record, trusted):
        """Return host-owned principals that accompany one admitted run.

        Control-verified identity never comes from the client payload. Personal
        runs keep the agent maker and custom page scopes; an organization run
        only receives the channel connect principal when Control signed this
        exact agent as its channel manager.
        """
        principals = {}
        if trusted is None:
            return principals
        ownership_kind = (record.get("ownership_context") or {}).get("owner_kind")
        if ownership_kind == "personal":
            principals["_custom_page_principal"] = trusted
            if not record.get("ui_assistance") and record.get("custom_page_datasets") is None:
                principals["_agent_maker_principal"] = trusted
        elif (
            ownership_kind == "organization"
            and trusted.organization_id
            and trusted.channel_manage_agent_id == record["agent_id"]
        ):
            principals["_channel_connect_principal"] = trusted
        return principals

    async def _dispatch(self, row, record, offer):
        from .conversation_runs import _ActiveConversationRun

        payload = dict(row["payload"])
        host_data = payload.pop("_channel_host_authority_data", None)
        if host_data is not None:
            from .conversation_authority import host_authority_from_data

            host_authority = host_authority_from_data(host_data)
            if host_authority is not None:
                payload["_channel_host_authority"] = host_authority
        if payload.get("_room_isolated"):
            scoped_input = self.room_inputs.get(record["id"])
            if scoped_input is None:
                raise ServiceError(
                    "Room input cannot be resumed", status=409, code="interrupted_by_restart"
                )
            payload.update(scoped_input)
        payload["_xno_data_grant"] = self.xno_data_grants.get(record["id"])
        payload["_mcp_grant"] = self.mcp_grants.get(record["id"])
        payload.pop("_record", None)
        payload.pop("_immediate_boot", None)
        principal = payload.pop("principal", None)
        trusted = TrustedRequestContext(**principal) if principal else None
        self._validate(record, payload, trusted)
        if self.runs.analytics is not None and not (
            payload.get("_room_isolated")
            and (record.get("ownership_context") or {}).get("owner_kind") == "organization"
        ):
            from ..integrations.accounting_context import accounting_enabled

            context = record.get("ownership_context") or {}
            kwargs = (
                {
                    "context_id": str(
                        context.get("organization_id")
                        or context.get("payer_organization_id")
                        or "personal"
                    ),
                    "conversation_id": str(record.get("conversation_id") or ""),
                }
                if accounting_enabled()
                else {}
            )
            await self.runs.analytics.require_execution_budget(record["agent_id"], **kwargs)
        conversation = ConversationLease(
            self.files.data_dir, record["agent_id"], record["conversation_id"]
        )
        lease = None
        registered = False
        try:
            record = self.files.get_conversation_run(row["agent"], row["conversation"], row["id"])
            if record["status"] != "queued":
                return
            self._validate(record, payload, trusted)
            lease = ExecutionLease(self.files.data_dir, record["agent_id"])
            # The lease admitted this logical task before a drain can close
            # admission. Its claim response and executor handoff must retain it.
            with lease.activity.lineage():
                # Persist the offer before the network mutation so a lost response is recoverable.
                self.store.update(row["id"], "claiming", {**offer, "runtime_boot": BOOT_ID})
                admission = await self.client.claim(offer)
                if admission["state"] != "starting":
                    self.store.update(row["id"], "waiting", admission)
                    self.waiting(record, admission.get("reason_code"))
                    return
                self.store.update(row["id"], "starting", admission)
                latest = self.files.get_conversation_run(
                    row["agent"], row["conversation"], row["id"]
                )
                if latest["status"] != "queued":
                    await self.client.receipt(admission, "cancelled")
                    return
                self._validate(record, payload, trusted)
                if (
                    trusted is not None
                    and not record.get("ui_assistance")
                    and record.get("custom_page_datasets") is None
                    and not record.get("custom_page_schedule")
                    and not payload.get("_room_isolated")
                ):
                    payload["_brain_workspace_principal"] = trusted
                payload.update(self._dispatch_principals(record, trusted))
                capacity = {
                    **(record.get("capacity") or {}),
                    "state": "admitted",
                    "reason_code": "",
                }
                record = self.runs._append(
                    record,
                    {
                        "event": "message",
                        "data": {
                            "event": "run.capacity_admitted",
                            "run_id": row["id"],
                            "capacity": capacity,
                        },
                    },
                )
                entry = _ActiveConversationRun(
                    row["id"],
                    row["agent"],
                    row["conversation"],
                    lifecycle_lease=lease,
                    conversation_lease=conversation,
                )
                self.runs._active[row["id"]] = entry
                self.runs._by_conversation[(row["agent"], row["conversation"])] = row["id"]
                self.store.update(row["id"], "running", admission)
                self.xno_data_grants.pop(record["id"], None)
                self.mcp_grants.pop(record["id"], None)
                self.room_inputs.pop(record["id"], None)

                async def execute():
                    with admitted_root(admission):
                        # Keep an acknowledgement obligation in the journal if Control is down.
                        try:
                            await self.client.receipt(admission, "running")
                        except ServiceError:
                            pass
                        await lease.activity.run(self.runs._drive, record, payload)

                entry.task = asyncio.create_task(execute(), name="conversation-run-" + row["id"])
                entry.task.add_done_callback(lambda _task: self.runs._deregister(row["id"]))
                registered = True
        finally:
            if not registered:
                if lease is not None:
                    lease.close()
                conversation.close()

    def enqueue_team(
        self,
        record,
        team,
        workflow,
        *,
        repository=None,
        organization_id=None,
        personal_execution=False,
        execution_context=None,
    ):
        capacity = {
            "state": "waiting",
            "reason_code": "capacity_recovering",
            "queued_at": datetime.now(UTC).isoformat(),
            "retry_after_ms": 5000,
        }
        record = {**record, "capacity": capacity}
        payload = {"_kind": "team", "_record": record, "team": team, "workflow": workflow}
        if organization_id is not None:
            payload["organization_id"] = organization_id
        if personal_execution:
            payload["personal_execution"] = True
        if isinstance(execution_context, dict):
            payload["execution_context"] = dict(execution_context)
        payload = scrub_team_payload(payload)
        self.store.enqueue(
            {
                "id": record["id"],
                "agent_id": record["orchestrator_id"],
                "conversation_id": record["team_id"],
            },
            payload,
        )
        (repository or self.files).put_team_run(record)
        self.store.update(record["id"], "waiting", {})
        return record

    @staticmethod
    def _resolved_team_context(teams, row, record):
        run_id = str(record.get("id") or row["id"])
        resolved = {}
        exec_events = getattr(teams, "execution_events", None)
        if exec_events is not None and callable(getattr(exec_events, "get_run_state", None)):
            state = exec_events.get_run_state(run_id)
            if isinstance(state, dict):
                resolved.update(state)
        persisted = row["payload"].get("execution_context")
        if isinstance(persisted, dict):
            for key, value in persisted.items():
                if value is not None or key not in resolved:
                    resolved[key] = value
        run_contexts = getattr(teams, "_run_contexts", None)
        if isinstance(run_contexts, dict):
            existing = run_contexts.get(run_id)
            if isinstance(existing, dict):
                for key, value in existing.items():
                    if value is not None or key not in resolved:
                        resolved[key] = value
        return resolved

    @staticmethod
    def _is_scheduled_workflow_context(ctx):
        if not isinstance(ctx, dict) or not ctx:
            return False
        run_kind = str(ctx.get("run_kind") or "").strip().lower()
        trigger = str(ctx.get("trigger") or "").strip().lower()
        execution_kind = str(ctx.get("execution_kind") or "").strip().lower()
        if (
            run_kind in {"schedule", "scheduled", "workflow_run_schedule"}
            or trigger in {"schedule", "scheduled", "workflow_run_schedule"}
            or execution_kind == "workflow_run_schedule"
        ):
            return True
        return bool(str(ctx.get("schedule_task_id") or ctx.get("schedule_id") or "").strip())

    async def _reauthorize_scheduled_team_run(self, record, ctx):
        from .scheduled_workflow_execution import (
            ControlWorkflowScheduleVerifier,
            ScheduleFireDecision,
            schedule_binding_from_context,
        )

        run_id = str(record.get("id") or "").strip()
        schedule_task_id, binding = schedule_binding_from_context(
            ctx,
            fallback_runtime_team_id=str(record.get("team_id") or ""),
            fallback_run_id=run_id,
        )
        scheduled_for = str(binding.get("scheduled_for") or "").strip()
        if not schedule_task_id or not run_id or not scheduled_for:
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_binding_invalid",
                transient=False,
            )
        scheduled_workflows = getattr(self.platform, "scheduled_workflows", None)
        if scheduled_workflows is not None:
            authorize_fn = getattr(scheduled_workflows, "authorize_queued_run", None)
            if callable(authorize_fn):
                return await authorize_fn(
                    schedule_task_id=schedule_task_id,
                    binding=binding,
                    scheduled_for=scheduled_for,
                    run_id=run_id,
                )
            fallback_fn = getattr(scheduled_workflows, "_authorize_schedule_fire", None)
            if callable(fallback_fn):
                return await fallback_fn(
                    schedule_task_id=schedule_task_id,
                    validated_binding=binding,
                    scheduled_for=scheduled_for,
                    run_id=run_id,
                )
        verifier = ControlWorkflowScheduleVerifier()
        if verifier.is_managed_env():
            return await verifier.authorize_fire(
                schedule_task_id=schedule_task_id,
                binding=binding,
                scheduled_for=scheduled_for,
                run_id=run_id,
            )
        return ScheduleFireDecision(allowed=True)

    @staticmethod
    def _clear_in_memory_grants(teams, run_id: str) -> None:
        run_contexts = getattr(teams, "_run_contexts", None)
        if isinstance(run_contexts, dict):
            live_ctx = run_contexts.get(run_id)
            if isinstance(live_ctx, dict):
                live_ctx.pop("step_mcp_grants", None)
                live_ctx.pop("read_grant", None)

    @staticmethod
    async def _terminalize_team_binding(teams, record, ctx, *, status):
        if record.get("mode") == "test" or not isinstance(ctx, dict) or not ctx:
            return
        r3_adapter = getattr(teams, "r3_adapter", None)
        if r3_adapter is None:
            return
        from ..integrations.workflow_r3_adapter import has_project_document_scope
        from .team_runs import should_terminalize_team_binding

        if not has_project_document_scope(ctx):
            return
        if not should_terminalize_team_binding(record, ctx):
            return
        resolved_ctx = dict(ctx)
        acknowledged_binding = str(record.get("binding_id") or "").strip()
        if acknowledged_binding:
            resolved_ctx["binding_id"] = acknowledged_binding
            resolved_ctx["delegation_id"] = acknowledged_binding
            nested = resolved_ctx.get("document_access_context")
            if isinstance(nested, dict):
                updated_nested = dict(nested)
                updated_nested["binding_id"] = acknowledged_binding
                updated_nested["delegation_id"] = acknowledged_binding
                resolved_ctx["document_access_context"] = updated_nested
        try:
            steps = record.get("steps") or []
            agent_id = str(
                (steps[0].get("agent_id") if steps and isinstance(steps[0], dict) else None)
                or record.get("orchestrator_id")
                or "brain"
            )
            term_ctx = r3_adapter.build_context(
                resolved_ctx,
                run_id=str(record["id"]),
                step_id="finalize",
                agent_id=agent_id,
                attempt=int(resolved_ctx.get("attempt") or 1),
            )
            if term_ctx is not None:
                await r3_adapter.terminalize_execution(term_ctx, status=status)
        except Exception:
            pass

    @staticmethod
    def _terminal_event_revision(teams, record, state=None):
        current_rev = int(state.get("revision") or 0) if isinstance(state, dict) else 0
        if state is None:
            exec_events = getattr(teams, "execution_events", None)
            get_state = getattr(exec_events, "get_run_state", None)
            if callable(get_state):
                loaded = get_state(str(record["id"]))
                if isinstance(loaded, dict):
                    current_rev = int(loaded.get("revision") or 0)
        return max(int(record.get("revision") or 0), current_rev)

    @classmethod
    def _emit_team_terminal_event(
        cls, teams, record, ctx, *, status, error_code=None, revision=None
    ):
        exec_events = getattr(teams, "execution_events", None)
        if exec_events is None or not callable(getattr(exec_events, "emit_event", None)):
            return
        run_id = str(record["id"])
        norm_status = str(status or "failed").strip().lower()
        is_canceled = norm_status in {"cancelled", "canceled"}
        is_completed = norm_status == "completed"
        if is_completed:
            event_type = "run.completed"
            canon_status = "completed"
        elif is_canceled:
            event_type = "run.canceled"
            canon_status = "canceled"
        else:
            event_type = "run.failed"
            canon_status = "failed"
        timestamps = {
            "created_at": record.get("created_at"),
            "started_at": record.get("started_at"),
            "completed_at": record.get("completed_at"),
        }
        if is_canceled:
            timestamps["canceled_at"] = record.get("ended_at")
        elif not is_completed:
            timestamps["failed_at"] = record.get("ended_at")
        resolved_revision = (
            int(revision) if revision is not None else cls._terminal_event_revision(teams, record)
        )
        kwargs = {
            "run_id": run_id,
            "source": "team_run",
            "event_type": event_type,
            "status": canon_status,
            "error_code": None if is_completed else error_code,
            "timestamps": timestamps,
            "context": ctx or None,
            "revision": resolved_revision,
        }
        exec_events.emit_event(**kwargs)

    @classmethod
    def _repair_team_terminal_execution_state(cls, teams, row, record, ctx):
        """Idempotently repair stale non-terminal R2 execution state on restart recovery.

        If Runtime crashed after persisting terminal team-run record state but
        before emitting the matching terminal execution event, durable run state
        and lineage remain stuck in an unfinished execution state and block
        subsequent retries.
        """
        exec_events = getattr(teams, "execution_events", None)
        if exec_events is None or not callable(getattr(exec_events, "emit_event", None)):
            return
        run_id = str(record["id"])
        get_state = getattr(exec_events, "get_run_state", None)
        state = get_state(run_id) if callable(get_state) else None
        unfinished_statuses = {"pending", "queued", "scheduled", "running", "retrying"}
        if isinstance(state, dict):
            state_status = str(state.get("status") or "").strip().lower()
            # Both events set awaiting_review. Only resume the interrupted pair.
            if (
                state_status == "awaiting_review"
                and state.get("last_event_type") == "delivery.blocked"
                and state.get("delivery_status") == "blocked"
                and record.get("status") == "completed"
            ):
                teams._emit_run_event(
                    record,
                    event_type="run.awaiting_review",
                    status="awaiting_review",
                    delivery_status="blocked",
                    content_digest=state.get("content_digest"),
                )
            if state_status not in unfinished_statuses:
                return
        elif not ctx:
            return
        record_status = str(record.get("status") or "failed").strip().lower()
        target_rev = cls._terminal_event_revision(teams, record, state)
        if record_status == "completed":
            finalize_r2 = getattr(teams, "_finalize_r2_outcome", None)
            if callable(finalize_r2):
                run_contexts = getattr(teams, "_run_contexts", None)
                existing_ctx = run_contexts.get(run_id) if isinstance(run_contexts, dict) else None
                has_live_policy = isinstance(existing_ctx, dict) and (
                    "_require_result_review" in existing_ctx
                )
                restore_policy = getattr(teams, "restore_queued_execution_policy", None)
                payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                if not has_live_policy:
                    if (
                        callable(restore_policy)
                        and payload.get("team") is not None
                        and payload.get("workflow") is not None
                    ):
                        try:
                            existing_ctx = restore_policy(
                                record,
                                payload["team"],
                                payload["workflow"],
                                ctx or payload.get("execution_context"),
                            )
                            has_live_policy = True
                        except Exception as error:
                            error_code = (
                                str(getattr(error, "code", None) or "").strip()
                                or "review_policy_missing"
                            )
                            cls._emit_team_terminal_event(
                                teams,
                                record,
                                ctx,
                                status="failed",
                                error_code=error_code,
                                revision=target_rev,
                            )
                            return
                    elif isinstance(run_contexts, dict) and ctx:
                        existing_ctx = dict(ctx)
                        run_contexts[run_id] = existing_ctx

                intent = (
                    state.get("completion_review_intent")
                    if isinstance(state, dict)
                    and isinstance(state.get("completion_review_intent"), dict)
                    else None
                )
                persisted_pending = (
                    list(state.get("pending_actions") or [])
                    if isinstance(state, dict) and isinstance(state.get("pending_actions"), list)
                    else []
                )
                is_test_run = record.get("mode") == "test"
                require_review = bool(
                    (isinstance(existing_ctx, dict) and existing_ctx.get("_require_result_review"))
                    or (isinstance(intent, dict) and intent.get("require_result_review"))
                    or (
                        isinstance(state, dict)
                        and (
                            str(state.get("result_review") or "").strip().lower() == "required"
                            or bool(state.get("org_result_review_required", False))
                        )
                    )
                )
                if not is_test_run:
                    if not has_live_policy and not (
                        isinstance(intent, dict) and intent.get("prepared") is True
                    ):
                        cls._emit_team_terminal_event(
                            teams,
                            record,
                            ctx,
                            status="failed",
                            error_code="review_policy_missing",
                            revision=target_rev,
                        )
                        return
                    if isinstance(intent, dict) and intent.get("prepared") is True:
                        if (
                            require_review
                            and intent.get("has_blocked_actions")
                            and not persisted_pending
                        ):
                            cls._emit_team_terminal_event(
                                teams,
                                record,
                                ctx,
                                status="failed",
                                error_code="review_intent_missing",
                                revision=target_rev,
                            )
                            return
                    elif require_review and not persisted_pending:
                        cls._emit_team_terminal_event(
                            teams,
                            record,
                            ctx,
                            status="failed",
                            error_code="review_intent_missing",
                            revision=target_rev,
                        )
                        return
                finalize_r2(
                    record,
                    output_text=str(record.get("orchestrator_summary") or ""),
                    is_test_run=is_test_run,
                )
                return
            cls._emit_team_terminal_event(
                teams, record, ctx, status="completed", revision=target_rev
            )
            return
        if record_status in {"cancelled", "canceled"}:
            error_code = str(record.get("error") or "cancelled").strip() or "cancelled"
            cls._emit_team_terminal_event(
                teams,
                record,
                ctx,
                status="cancelled",
                error_code=error_code,
                revision=target_rev,
            )
            return
        error_code = (
            str(record.get("error") or "interrupted_by_restart").strip() or "interrupted_by_restart"
        )
        cls._emit_team_terminal_event(
            teams,
            record,
            ctx,
            status="failed",
            error_code=error_code,
            revision=target_rev,
        )

    async def _finalize_team_run(self, teams, row, record, status, *, error_code):
        ctx = self._resolved_team_context(teams, row, record)
        run_contexts = getattr(teams, "_run_contexts", None)
        if ctx and isinstance(run_contexts, dict):
            run_contexts[str(record["id"])] = ctx
        await teams._finalize(record, status, error=error_code)
        target_rev = self._terminal_event_revision(teams, record)
        self._emit_team_terminal_event(
            teams, record, ctx, status=status, error_code=error_code, revision=target_rev
        )

    @independent_dispatch
    async def _tick_team(self, row, *, teams=None):
        teams = teams or self.platform.team_runs
        files = teams.repository
        admission = row["admission"]
        try:
            record = files.get_team_run(row["conversation"], row["id"])
        except StoreError:
            if row["state"] == "prepared":
                files.put_team_run(row["payload"]["_record"])
                return
            fallback_record = row["payload"].get("_record") or {
                "id": row["id"],
                "team_id": row["conversation"],
                "orchestrator_id": row["agent"],
            }
            ctx = self._resolved_team_context(teams, row, fallback_record)
            await self._terminalize_team_binding(teams, fallback_record, ctx, status="cancelled")
            await self._cancel_receipt(row)
            self.store.remove(row["id"])
            return
        if record["status"] not in {"pending", "running"}:
            ctx = self._resolved_team_context(teams, row, record)
            self._repair_team_terminal_execution_state(teams, row, record, ctx)
            await self._terminalize_team_binding(
                teams, record, ctx, status=str(record.get("status") or "failed")
            )
            if admission:
                await self.client.receipt(
                    admission, "finished" if row["state"] == "running" else "cancelled"
                )
            else:
                await self._cancel_receipt(row)
            self.store.remove(row["id"])
            return
        if row["state"] == "running":
            await self.client.receipt(admission, "running")
            ctx = self._resolved_team_context(teams, row, record)
            run_contexts = getattr(teams, "_run_contexts", None)
            if ctx and isinstance(run_contexts, dict):
                run_contexts.setdefault(str(record["id"]), ctx)
            exec_events = getattr(teams, "execution_events", None)
            if (
                ctx
                and exec_events is not None
                and callable(getattr(exec_events, "get_run_state", None))
                and callable(getattr(exec_events, "register_run", None))
                and exec_events.get_run_state(str(record["id"])) is None
            ):
                exec_events.register_run(
                    run_id=str(record["id"]),
                    team_id=str(record.get("team_id") or row["conversation"]),
                    context=ctx,
                    workflow_steps=list(row["payload"].get("workflow") or []),
                    status=str(record.get("status") or "running"),
                    created_at=record.get("created_at"),
                )
            before_status = record.get("status")
            healed = teams._heal_if_stale(record)
            if before_status in {"pending", "running"} and healed.get("status") not in {
                "pending",
                "running",
            }:
                await self._terminalize_team_binding(
                    teams, healed, ctx, status=str(healed.get("status") or "failed")
                )
            return
        if row["state"] == "starting":
            if self.store.team_active(row["id"]):
                return
            await self._finalize_team_run(
                teams, row, record, "failed", error_code="interrupted_by_restart"
            )
            return
        executor_fence = None
        try:
            admission = (
                await self.client.observe(admission["id"])
                if admission
                else await self.client.register(row["id"], "team")
            )
            if row["state"] == "claiming" and admission["state"] == "starting":
                await self.client.receipt(admission, "aborted")
                self.store.update(row["id"], "waiting", {})
                return
            self.store.update(row["id"], "waiting", admission)
            if admission["state"] in {"cancelled", "finished", "rejected"}:
                await self._finalize_team_run(
                    teams, row, record, "cancelled", error_code="capacity_no_longer_eligible"
                )
                return
            if admission["state"] != "offered":
                reason = admission.get("reason_code") or "capacity_recovering"
                if record["capacity"]["reason_code"] != reason:
                    record["capacity"]["reason_code"] = reason
                    await teams._persist(record)
                return
            self.platform.runtime_updates.require_dispatch()
            team = teams.platform.get_team(record["team_id"])
            if not team.get("enabled", True) or team != row["payload"]["team"]:
                await self._finalize_team_run(
                    teams, row, record, "cancelled", error_code="team_changed_while_waiting"
                )
                return
            workflow = row["payload"]["workflow"]
            from .scheduled_workflow_execution import validate_fresh_step_mcp_grants

            run_id_str = str(record["id"])
            workflow_step_ids = {
                str(step.get("id") or "").strip()
                for step in workflow
                if isinstance(step, dict) and str(step.get("id") or "").strip()
            }
            persisted_exec_ctx = row["payload"].get("execution_context")
            persisted_required_steps = {
                str(sid).strip()
                for sid in (
                    (persisted_exec_ctx or {}).get("required_mcp_step_ids") or ()
                    if isinstance(persisted_exec_ctx, dict)
                    else ()
                )
                if str(sid).strip()
            }
            restored_ctx = None
            restore_policy = getattr(teams, "restore_queued_execution_policy", None)
            if callable(restore_policy):
                restored_ctx = restore_policy(
                    record,
                    team,
                    workflow,
                    persisted_exec_ctx,
                )
            resolved_ctx = (
                restored_ctx
                if isinstance(restored_ctx, dict)
                else self._resolved_team_context(teams, row, record)
            )
            required_step_ids = set(persisted_required_steps)
            for sid in resolved_ctx.get("required_mcp_step_ids") or ():
                cleaned_sid = str(sid or "").strip()
                if cleaned_sid:
                    required_step_ids.add(cleaned_sid)

            installed_fresh_grants = False
            if self._is_scheduled_workflow_context(resolved_ctx):
                # Always discard any stale grants before live Control reauthorization.
                self._clear_in_memory_grants(teams, run_id_str)
                decision = await self._reauthorize_scheduled_team_run(record, resolved_ctx)
                if not decision.allowed:
                    self._clear_in_memory_grants(teams, run_id_str)
                    error_code = decision.deny_code or "workflow_schedule_denied"
                    if decision.transient:
                        if record["capacity"]["reason_code"] != error_code:
                            record["capacity"]["reason_code"] = error_code
                            await teams._persist(record)
                        return
                    await self._finalize_team_run(
                        teams, row, record, "failed", error_code=error_code
                    )
                    return
                fresh_grants, grant_err = validate_fresh_step_mcp_grants(
                    decision.step_mcp_grants,
                    required_step_ids=required_step_ids,
                    workflow_step_ids=workflow_step_ids,
                )
                if grant_err is not None:
                    self._clear_in_memory_grants(teams, run_id_str)
                    await self._finalize_team_run(
                        teams, row, record, "failed", error_code=grant_err
                    )
                    return
                if (
                    resolved_ctx.get("market_briefing_required")
                    and not decision.target_session_date
                ):
                    self._clear_in_memory_grants(teams, run_id_str)
                    await self._finalize_team_run(
                        teams,
                        row,
                        record,
                        "failed",
                        error_code="workflow_schedule_session_date_missing",
                    )
                    return
                updated_ctx = dict(resolved_ctx)
                updated_ctx.pop("step_mcp_grants", None)
                updated_ctx.pop("read_grant", None)
                if required_step_ids:
                    updated_ctx["required_mcp_step_ids"] = sorted(required_step_ids)
                if fresh_grants:
                    updated_ctx["step_mcp_grants"] = fresh_grants
                    installed_fresh_grants = True
                if decision.target_session_date:
                    updated_ctx["target_session_date"] = decision.target_session_date
                if decision.org_result_review_required is True:
                    updated_ctx["org_result_review_required"] = True
                if callable(restore_policy):
                    resolved_ctx = restore_policy(
                        record,
                        team,
                        workflow,
                        updated_ctx,
                        force_refresh=True,
                    )
                else:
                    run_contexts = getattr(teams, "_run_contexts", None)
                    if isinstance(run_contexts, dict):
                        run_contexts[run_id_str] = updated_ctx
                    resolved_ctx = updated_ctx
            else:
                requires_mcp = bool(
                    required_step_ids
                    or resolved_ctx.get("requires_fresh_mcp_grants")
                    or (
                        isinstance(persisted_exec_ctx, dict)
                        and persisted_exec_ctx.get("requires_fresh_mcp_grants")
                    )
                )
                if requires_mcp:
                    live_grants = resolved_ctx.get("step_mcp_grants")
                    validated_live, live_err = validate_fresh_step_mcp_grants(
                        live_grants if isinstance(live_grants, dict) else None,
                        required_step_ids=required_step_ids,
                        workflow_step_ids=workflow_step_ids,
                    )
                    if live_err is not None or not validated_live:
                        self._clear_in_memory_grants(teams, run_id_str)
                        await self._finalize_team_run(
                            teams,
                            row,
                            record,
                            "failed",
                            error_code="reauthorization_required",
                        )
                        return
            await teams._require_execution_budgets(team, workflow)
            from ..repositories.runtime_update_gate import WorkspaceActivity

            with WorkspaceActivity(self.files.data_dir):
                executor_fence = self.store.team_fence(row["id"])
                self.store.update(row["id"], "claiming", {**admission, "runtime_boot": BOOT_ID})
                admission = await self.client.claim(admission)
                if admission["state"] != "starting":
                    if installed_fresh_grants:
                        self._clear_in_memory_grants(teams, run_id_str)
                    self.store.update(row["id"], "waiting", admission)
                    return
                self.store.update(row["id"], "starting", admission)
                record = files.get_team_run(row["conversation"], row["id"])
                if record["status"] != "pending":
                    if installed_fresh_grants:
                        self._clear_in_memory_grants(teams, run_id_str)
                    await self.client.receipt(admission, "cancelled")
                    return
                record["capacity"]["state"] = "admitted"
                entry = teams._register(record, task=None)
                entry.executor_fence = executor_fence
                executor_fence = None
                self.store.update(row["id"], "running", admission)

                async def execute():
                    with admitted_root(admission):
                        with suppress(ServiceError):
                            await self.client.receipt(admission, "running")
                        await entry.activity.run(teams._drive, record, team, workflow)

                entry.task = asyncio.create_task(execute(), name="team-run-" + row["id"])
                entry.task.add_done_callback(lambda _task: teams._deregister(row["id"]))
        except (ServiceError, StoreError) as error:
            self._clear_in_memory_grants(teams, str(record["id"]))
            if error.status in {401, 403, 404, 422, 429}:
                await self._finalize_team_run(teams, row, record, "failed", error_code=error.code)
            else:
                record["capacity"]["reason_code"] = error.code
                await teams._persist(record)
        finally:
            if executor_fence is not None:
                release(executor_fence)
