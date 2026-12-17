"""Persistent, observable, cancellable team runs over the existing DAG engine.

The DAG execution engine itself is unchanged XNOBrain logic moved verbatim out
of ``PlatformService.run_team``; this service wraps it in a run lifecycle:
an on-disk run record per transition, background execution, live progress via a
"changed" pulse, cancellation that reaches the child ``hermes`` subprocesses, and
a lazy staleness rule for runs interrupted by a process restart.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..integrations.conversation_runner import sanitize_cli_output
from ..integrations.project_document_tools import (
    TOOLSET_NAME as PROJECT_DOC_TOOLSET,
)
from ..integrations.project_document_tools import (
    accessed_references as project_doc_accessed_references,
)
from ..integrations.project_document_tools import (
    authorization_failure as project_doc_authorization_failure,
)
from ..integrations.workflow_delivery_guard import bind_invocation_gate
from ..integrations.workflow_mcp_tools import (
    WORKFLOW_MCP_TOOLSET,
    WorkflowStepMCPScope,
)
from ..integrations.workflow_mcp_tools import bind_run as bind_workflow_mcp_run
from ..integrations.workflow_r3_adapter import (
    WorkflowR3DocumentAdapter,
    extract_document_references,
    has_project_document_scope,
    resolve_execution_trigger,
)
from ..models.project_documents import ExecutionTrigger
from ..models.workflow_execution import (
    RUN_EVENT_SCHEMA_VERSION,
    RUNTIME_DELIVERY_GATE_CAPABILITY,
)
from ..repositories.base import StoreError
from ..repositories.custom_page_locks import release
from ..repositories.runtime_update_gate import WorkspaceActivity, workspace_activity
from ..repositories.team_test_runs import TeamTestRunsRepository
from ..repositories.workflow_execution import WorkflowExecutionRepository
from .base import ServiceError, iso
from .citations import (
    compute_task_bundle_digest,
    extract_citations_from_messages,
    resolve_proof_secret,
    sign_test_proof,
    team_bundled_agent_ids,
)
from .constants import DEFAULT_TEAM_COORDINATOR_PROMPT
from .errors import EXPECTED_ERRORS
from .market_briefing_evidence import VietnamTradingCalendar
from .market_briefing_validator import is_market_briefing, validate_briefing_output
from .team_room_context import ROOM_RUN_PREFIX
from .workflow_delivery_gate import (
    WorkflowDeliveryGateService,
    WorkflowInvocationGate,
    build_blocked_action_record,
    build_invocation_gate,
    compute_content_digest,
    extract_tools_used,
    is_external_send_tool,
    validate_workflow_gating_support,
    workflow_has_external_actions,
)
from .workflow_execution_events import (
    WorkflowExecutionEventService,
    canonical_run_kind,
    normalize_execution_context,
)

MAX_ACTIVE_TEAM_RUNS = 4
MAX_ACTIVE_TEST_RUNS = 4
MAX_RETAINED_TEST_RUNS = 32
MAX_PERSISTED_TEST_RUNS = 100
TEST_RUN_TIMEOUT_SECONDS: float | None = None
SUMMARY_CAP = 100_000
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})

logger = logging.getLogger(__name__)


def _is_scheduled_retry_with_fresh_binding(
    record: Mapping[str, Any],
    ctx: Mapping[str, Any],
) -> bool:
    """Return True for a scheduled retry carrying its own Control-activated binding.

    Control prepares and activates a fresh per-attempt binding upon retry
    dispatch (WorkflowsRetry.go) rather than sharing the parent schedule
    template binding. Distinguishing retries from first-attempt schedule
    occurrences lets queued cancellation terminalize the exact retry binding
    without ever revoking the parent schedule template.
    """
    raw_attempt = ctx.get("attempt_no") or ctx.get("attempt") or record.get("attempt") or 1
    try:
        attempt_no = int(raw_attempt)
    except (TypeError, ValueError):
        attempt_no = 1
    is_retry = (
        attempt_no > 1
        or bool(str(ctx.get("parent_run_id") or record.get("parent_run_id") or "").strip())
        or str(ctx.get("trigger") or "").strip().casefold() == "retry"
        or str(ctx.get("run_kind") or "").strip().casefold() == "retry"
    )
    if not is_retry:
        return False
    nested = ctx.get("document_access_context")
    ctx_binding_id = str(
        ctx.get("binding_id")
        or ctx.get("delegation_id")
        or (
            (nested.get("binding_id") or nested.get("delegation_id"))
            if isinstance(nested, Mapping)
            else ""
        )
        or ""
    ).strip()
    return bool(ctx_binding_id)


def should_terminalize_team_binding(
    record: Mapping[str, Any],
    ctx: Mapping[str, Any] | None,
) -> bool:
    """Return True only when this run owns an execution binding safe to terminalize.

    First-attempt scheduled workflow runs carry the shared parent schedule
    template binding until Control acknowledges a child execution binding during
    activation. Never terminalize the parent template binding on pre-activation
    cancellation or failure. Scheduled retries carry a fresh per-attempt binding
    activated by Control upon dispatch, so they must be terminalized on cancel.
    """
    if record.get("mode") == "test" or not isinstance(ctx, Mapping) or not ctx:
        return False
    if not has_project_document_scope(ctx):
        return False
    trigger = resolve_execution_trigger(ctx)
    if trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
        if (
            record.get("binding_activated")
            or ctx.get("binding_activated")
            or str(record.get("binding_id") or "").strip()
        ):
            return True
        return _is_scheduled_retry_with_fresh_binding(record, ctx)
    return True


@dataclass
class _ActiveRun:
    run_id: str
    team_id: str
    task: asyncio.Task | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    activity: WorkspaceActivity | None = None
    executor_fence: int | None = None


@dataclass
class _TestRunEntry:
    run_id: str
    team_id: str
    record: dict[str, Any]
    snapshot: dict[str, Any]
    agents_by_id: dict[str, Mapping[str, Any]]
    task: asyncio.Task | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    activity: WorkspaceActivity | None = None
    created_monotonic: float = field(default_factory=time.monotonic)


_RAW_TOOL_CALL = re.compile(r"<\s*/?\s*(?:invoke|tool_call|function_calls)\b", re.IGNORECASE)


class TeamRunService:
    """Run registry + background engine around ``PlatformService``'s DAG workflow."""

    def __init__(self, repository, agents, platform, analytics=None, r3_adapter=None):
        self.repository = repository
        self.agents = agents
        self.platform = platform
        self.analytics = analytics
        self._active: dict[str, _ActiveRun] = {}
        self._by_team: dict[str, str] = {}
        self._test_runs: dict[str, _TestRunEntry] = {}
        self._test_run_store = (
            TeamTestRunsRepository(repository) if hasattr(repository, "data_dir") else None
        )
        self._test_run_timeout_seconds = TEST_RUN_TIMEOUT_SECONDS
        # Memory only: a bearer must never reach a run record, queue, or log.
        self._mcp_grants: dict[str, str] = {}
        self.execution_repository = WorkflowExecutionRepository(self.repository.data_dir)
        self.execution_events = WorkflowExecutionEventService(self.execution_repository)
        self.delivery_gate = WorkflowDeliveryGateService(
            self.execution_repository, event_sink=self.execution_events
        )
        self._run_contexts: dict[str, dict[str, Any]] = {}
        self._retry_lock = threading.Lock()
        self._retry_in_flight: set[tuple[str, str]] = set()
        platform_docs = getattr(platform, "project_documents", None)
        self.r3_adapter: WorkflowR3DocumentAdapter | None = (
            r3_adapter
            if r3_adapter is not None
            else WorkflowR3DocumentAdapter(service=platform_docs)
        )
        self.document_access_verifier: Any = None
        self.delivery_permission_verifier: Any = None
        self.delivery_executor: Any = None
        self._invocation_delivery_gate_verified: bool = False

    def _delivery_gate_ready(self) -> bool:
        """Return True only when end-to-end invocation gating and delivery wiring are demonstrably verified."""
        service_token = os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "").strip()
        return bool(
            self._invocation_delivery_gate_verified
            and self.delivery_gate is not None
            and callable(self.delivery_permission_verifier)
            and callable(self.delivery_executor)
            and service_token
            and not any(ch.isspace() for ch in service_token)
        )

    def _project_document_read_policy_ready(self) -> bool:
        """Return True only when an integrated, verified R3 read-policy path is configured."""
        adapter = self.r3_adapter
        checker = getattr(adapter, "is_read_policy_ready", None)
        return bool(adapter is not None and callable(checker) and checker())

    def capabilities(self) -> dict[str, Any]:
        """Advertise supported R2/R3 capabilities for Control activation gates."""
        return {
            RUNTIME_DELIVERY_GATE_CAPABILITY: self._delivery_gate_ready(),
            "run_event_schema_version": RUN_EVENT_SCHEMA_VERSION,
            "project_document_read_policy_v1": self._project_document_read_policy_ready(),
        }

    @staticmethod
    def _trusted_control_org(trusted_context: Any) -> str:
        """Return the Control-signed execution organization scope, or ``""``.

        Browser wildcard proxy requests carry ``subject`` (and optionally
        ``organization_id``) but never carry ``control_execution_org``, so
        they are always rejected by Control-only R2 endpoints and
        ``execution_context`` overrides.
        """
        if trusted_context is None:
            return ""
        subject = str(getattr(trusted_context, "subject", "") or "").strip()
        scoped_org = str(getattr(trusted_context, "control_execution_org", "") or "").strip()
        if not subject or not scoped_org:
            return ""
        return scoped_org

    @classmethod
    def _is_trusted_control(cls, trusted_context: Any) -> bool:
        return bool(cls._trusted_control_org(trusted_context))

    @classmethod
    def _require_trusted_control(cls, trusted_context: Any) -> Any:
        if not cls._is_trusted_control(trusted_context):
            raise ServiceError(
                "Trusted Control identity is required for this operation",
                status=403,
                code="trusted_control_required",
            )
        return trusted_context

    # ---- public API -----------------------------------------------------

    @workspace_activity(lambda self: self.repository.data_dir)
    async def start_run(
        self,
        team_id: str,
        body: Mapping[str, Any],
        *,
        run_id: str | None = None,
        mcp_grant: str = "",
        trusted_context: Any = None,
        _trusted_internal: bool = False,
    ) -> dict[str, Any]:
        self.platform.runtime_updates.require_dispatch()
        team = self.platform.get_team(team_id)
        if not team.get("enabled", True):
            raise ServiceError("team is disabled", status=409, code="team_disabled")
        workflow = self._build_workflow(team, body)
        exec_ctx = self._prepare_execution_context(
            team,
            body,
            workflow,
            is_test_run=False,
            trusted_context=trusted_context,
            trusted_internal=_trusted_internal,
        )
        self._guard_capacity(str(team["id"]))
        await self._require_execution_budgets(team, workflow)
        record = self._new_record(team, body, workflow, mode="async")
        if run_id is not None:
            record["id"] = run_id
            if run_id.startswith(ROOM_RUN_PREFIX):
                record["active_agent_ids"] = []
                record["synthesis_agent_id"] = (
                    team.get("synthesis_agent_id") or team["orchestrator_id"]
                )
        # Keep the child ID for execution, but let history group retries by root.
        if _trusted_internal and exec_ctx.get("parent_run_id"):
            record["parent_run_id"] = exec_ctx["parent_run_id"]
            record["attempt"] = int(exec_ctx["attempt"])
        self._init_run_tracking(record, team, workflow, exec_ctx)
        capacity = getattr(self.platform, "run_admission", None)
        if capacity is not None:
            self._keep_mcp_grant(record["id"], mcp_grant)
            try:
                return capacity.enqueue_team(record, team, workflow, execution_context=exec_ctx)
            except BaseException:
                self._mcp_grants.pop(record["id"], None)
                raise
        self.repository.put_team_run(record)
        self._keep_mcp_grant(record["id"], mcp_grant)
        entry = self._register(record, task=None)
        task = asyncio.ensure_future(entry.activity.run(self._drive, record, team, workflow))
        entry.task = task
        task.add_done_callback(lambda _t, run_id=record["id"]: self._deregister(run_id))
        return record

    async def run_sync(
        self,
        team_id: str,
        body: Mapping[str, Any],
        *,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        if getattr(self.platform, "run_admission", None) is not None:
            record = await self.start_run(team_id, body, trusted_context=trusted_context)
            while record["status"] not in TERMINAL_STATUSES:
                await asyncio.sleep(1)
                record = self.get_run(team_id, record["id"])
            return record
        return await self._run_sync(team_id, body, trusted_context=trusted_context)

    @workspace_activity(lambda self: self.repository.data_dir)
    async def start_test_run(
        self,
        team_id: str,
        body: Mapping[str, Any],
        *,
        trusted_context: Any = None,
        mcp_grant: str = "",
    ) -> dict[str, Any]:
        """Start an observable ephemeral workflow test run and return its initial snapshot."""
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()
        try:
            team = self.platform.get_team(team_id)
        except StoreError as error:
            if getattr(error, "status", 0) == 404:
                raise ServiceError("team not found", status=404, code="team_not_found") from error
            raise
        if not team.get("enabled", True):
            raise ServiceError("team is disabled", status=409, code="team_disabled")
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise ServiceError("prompt is required", status=422, code="empty_prompt")
        resolve_proof_secret()
        active_test_runs = sum(
            1
            for existing in self._test_runs.values()
            if existing.task is not None and not existing.task.done()
        )
        if active_test_runs >= MAX_ACTIVE_TEST_RUNS:
            raise ServiceError("too many active test runs", status=409, code="too_many_test_runs")
        workflow = self._build_workflow(team, {"task": prompt})
        exec_ctx = self._prepare_execution_context(
            team, body, workflow, is_test_run=True, trusted_context=trusted_context
        )
        await self._require_execution_budgets(team, workflow)

        record = self._new_record(team, {"task": prompt}, workflow, mode="test")
        record["id"] = "trun_" + uuid.uuid4().hex
        record["phase"] = "queued"
        record["error_code"] = None
        record["failed_step_id"] = None
        record["_test_collector"] = []
        record["_test_result"] = None
        record["_test_http_status"] = None
        record["_test_started_monotonic"] = time.monotonic()
        self._init_run_tracking(record, team, workflow, exec_ctx)

        index_fn = getattr(self.platform, "_team_agents_index", None)
        agents_by_id = index_fn() if callable(index_fn) else {}
        snapshot = self._build_test_run_snapshot(record, agents_by_id)
        entry = _TestRunEntry(
            run_id=record["id"],
            team_id=str(team["id"]),
            record=record,
            snapshot=snapshot,
            agents_by_id=agents_by_id,
            activity=WorkspaceActivity(self.repository.data_dir),
        )
        self._test_runs[entry.run_id] = entry
        self._keep_mcp_grant(entry.run_id, mcp_grant)
        self._persist_test_run_snapshot(entry.snapshot)
        self._prune_test_runs()
        task = asyncio.ensure_future(
            entry.activity.run(self._drive_test_run, entry, team, workflow)
        )
        entry.task = task
        task.add_done_callback(lambda _t, run_id=entry.run_id: self._finish_test_run_entry(run_id))
        return dict(entry.snapshot)

    def get_test_run(self, team_id: str, test_run_id: str) -> dict[str, Any]:
        entry = self._test_runs.get(test_run_id)
        if entry is not None and entry.team_id == team_id:
            return dict(entry.snapshot)
        if self._test_run_store is not None:
            persisted = self._test_run_store.get_snapshot(team_id, test_run_id)
            if persisted is not None:
                return self._heal_persisted_test_run(persisted)
        fallback = self._fallback_test_run_from_execution_state(team_id, test_run_id)
        if fallback is not None:
            return fallback
        raise ServiceError("test run not found", status=404, code="test_run_not_found")

    def test_run_entry(self, team_id: str, test_run_id: str) -> _TestRunEntry | None:
        entry = self._test_runs.get(test_run_id)
        if entry is None or entry.team_id != team_id:
            return None
        return entry

    async def cancel_test_run(self, team_id: str, test_run_id: str) -> dict[str, Any]:
        entry = self._test_runs.get(test_run_id)
        if entry is None or entry.team_id != team_id:
            return self.get_test_run(team_id, test_run_id)
        if entry.task is not None and not entry.task.done():
            entry.task.cancel()
            with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(entry.task), timeout=30)
        return self.get_test_run(team_id, test_run_id)

    @workspace_activity(lambda self: self.repository.data_dir)
    async def test_run(
        self,
        team_id: str,
        body: Mapping[str, Any],
        *,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Execute an isolated ephemeral workflow test run and return signed citations."""
        initial = await self.start_test_run(team_id, body, trusted_context=trusted_context)
        entry = self.test_run_entry(team_id, initial["test_run_id"])
        if entry is None:
            raise ServiceError("test run failed", status=422, code="test_run_failed")
        if entry.task is not None:
            with suppress(asyncio.CancelledError):
                await entry.task
        snapshot = self.get_test_run(team_id, initial["test_run_id"])
        result = snapshot.get("result")
        if snapshot.get("status") == "completed" and isinstance(result, Mapping):
            return dict(result)
        status = int(entry.record.get("_test_http_status") or 422)
        error_code = str(snapshot.get("error_code") or "test_run_failed")
        if status == 422 and error_code not in {"empty_prompt", "test_run_failed"}:
            error_code = "test_run_failed"
        raise ServiceError(
            str(snapshot.get("error") or "test run failed"),
            status=status,
            code=error_code,
        )

    async def _drive_test_run(
        self,
        entry: _TestRunEntry,
        team: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
    ) -> None:
        record = entry.record
        collector: list[tuple[str, Mapping[str, Any]]] = record["_test_collector"]
        started = float(record.get("_test_started_monotonic") or time.monotonic())
        capacity = getattr(self.platform, "run_admission", None)
        coordinator_prompt = (
            str(team.get("coordinator_prompt") or "").strip() or DEFAULT_TEAM_COORDINATOR_PROMPT
        )
        record["status"] = "running"
        record["phase"] = "coordinating" if coordinator_prompt else "running_steps"
        record["started_at"] = iso()
        await self._persist(record)
        self._emit_run_event(record, event_type="run.started", status="running")

        summary: str | None = None
        failure_code: str | None = None
        failure_message: str | None = None
        failure_status = 422
        collected_messages: list[dict[str, Any]] = []
        temp_sessions: list[tuple[str, str]] = []
        try:
            timeout = self._test_run_timeout_seconds
            if capacity is not None and hasattr(capacity, "admit_ephemeral"):
                async with capacity.admit_ephemeral(record["id"], kind="team"):
                    coro = self._execute_workflow(record, team, workflow)
                    summary = (
                        await asyncio.wait_for(coro, timeout=timeout)
                        if timeout is not None and timeout > 0
                        else await coro
                    )
            else:
                coro = self._execute_workflow(record, team, workflow)
                summary = (
                    await asyncio.wait_for(coro, timeout=timeout)
                    if timeout is not None and timeout > 0
                    else await coro
                )
        except asyncio.CancelledError:
            record["_test_result"] = None
            record["phase"] = "cancelled"
            record["error_code"] = "cancelled"
            record["failed_step_id"] = self._failed_step_id(record)
            record["_test_http_status"] = 499
            await self._finalize(record, "cancelled", error="cancelled")
            self._emit_run_event(
                record, event_type="run.cancelled", status="cancelled", error_code="cancelled"
            )
            raise
        except TimeoutError:
            limit = max(1, round(self._test_run_timeout_seconds or 0))
            failure_status = 504
            failure_code = "test_run_timeout"
            failure_message = f"test run exceeded {limit}s time limit"
        except ServiceError as error:
            failure_status = error.status if error.status in {429, 503} else 422
            failure_code = str(getattr(error, "code", "") or "test_run_failed")
            failure_message = str(error) or "test run failed"
        except EXPECTED_ERRORS as error:
            failure_status = 422
            failure_code = str(getattr(error, "code", "") or "test_run_failed")
            failure_message = str(error) or "test run failed"
        except Exception as error:
            logger.warning("Team test-run failed: %s", type(error).__name__)
            failure_status = 422
            failure_code = "test_run_failed"
            failure_message = "test run failed"
        finally:
            collected_messages, temp_sessions = self._collect_test_messages(collector)
            self._cleanup_test_artifacts(
                team_id=str(team["id"]), run_id=record["id"], sessions=temp_sessions
            )

        if failure_code is not None:
            record["_test_result"] = None
            record["phase"] = "failed"
            record["error_code"] = failure_code
            record["failed_step_id"] = self._failed_step_id(record)
            record["_test_http_status"] = failure_status
            await self._finalize(record, "failed", error=failure_message)
            self._emit_run_event(
                record, event_type="run.failed", status="failed", error_code=failure_code
            )
            return

        output_markdown = str(summary or "").strip()
        if not output_markdown or _RAW_TOOL_CALL.search(output_markdown):
            record["_test_result"] = None
            record["phase"] = "failed"
            record["error_code"] = "test_run_failed"
            record["failed_step_id"] = self._failed_step_id(record)
            record["_test_http_status"] = 422
            await self._finalize(record, "failed", error="test run produced empty output")
            self._emit_run_event(
                record, event_type="run.failed", status="failed", error_code="test_run_failed"
            )
            return

        prompt = str(record.get("task") or "").strip()
        citations = extract_citations_from_messages(
            collected_messages,
            output_text=output_markdown,
        )
        bundled_agents = self._test_bundled_agents(team, workflow)
        bundle_digest = compute_task_bundle_digest(
            team,
            portability=getattr(self.platform, "portability", None),
            repository=self.repository,
        )
        test_proof = sign_test_proof(
            team_id=str(team["id"]),
            prompt=prompt,
            output_markdown=output_markdown,
            citations=citations,
            bundle_digest=bundle_digest,
        )
        latency_ms = max(1, round((time.monotonic() - started) * 1000))
        record["orchestrator_summary"] = self._cap(output_markdown)
        record["_test_result"] = {
            "test_run_id": record["id"],
            "team_id": str(team["id"]),
            "prompt": prompt,
            "output_markdown": output_markdown,
            "latency_ms": latency_ms,
            "bundled_agents": bundled_agents,
            "citations": citations,
            "bundle_digest": bundle_digest,
            "test_proof": test_proof,
        }
        record["phase"] = "completed"
        record["error_code"] = None
        record["failed_step_id"] = None
        self._persist_completion_review_intent(
            record, output_text=output_markdown, is_test_run=True
        )
        await self._finalize(record, "completed")
        self._finalize_r2_outcome(record, output_text=output_markdown, is_test_run=True)

    def _persist_test_run_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        if self._test_run_store is None:
            return
        try:
            self._test_run_store.put_snapshot(snapshot, keep=MAX_PERSISTED_TEST_RUNS)
        except (StoreError, OSError) as error:
            logger.warning("Failed to persist test run snapshot: %s", error)

    def _heal_persisted_test_run(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        snap = dict(snapshot)
        if snap.get("status") not in TERMINAL_STATUSES:
            run_id = str(snap.get("test_run_id") or "")
            active = self._test_runs.get(run_id)
            is_running = active is not None and active.task is not None and not active.task.done()
            if not is_running:
                now = iso()
                ended = snap.get("ended_at") or now
                snap["status"] = "failed"
                snap["phase"] = "failed"
                snap["error"] = "interrupted_by_restart"
                snap["error_code"] = "interrupted_by_restart"
                snap["ended_at"] = ended
                snap["updated_at"] = now
                healed_steps: list[dict[str, Any]] = []
                for raw_step in snap.get("steps") or []:
                    if not isinstance(raw_step, Mapping):
                        continue
                    step = dict(raw_step)
                    if step.get("status") not in TERMINAL_STATUSES:
                        step["status"] = "cancelled"
                        step["error"] = step.get("error") or "interrupted_by_restart"
                        step["ended_at"] = step.get("ended_at") or ended
                    healed_steps.append(step)
                snap["steps"] = healed_steps
                self._persist_test_run_snapshot(snap)
        return snap

    def _fallback_test_run_from_execution_state(
        self, team_id: str, test_run_id: str
    ) -> dict[str, Any] | None:
        state = self.execution_events.get_run_state(test_run_id)
        if not isinstance(state, Mapping):
            return None
        if str(state.get("run_kind") or "") != "test":
            return None
        # Managed runs store the department in team_id. Only the execution
        # team's identifier can scope the Runtime lookup when present.
        state_team_id = str(state.get("runtime_team_id") or state.get("team_id") or "")
        if not state_team_id or state_team_id != str(team_id) or state.get("run_id") != test_run_id:
            return None
        raw_steps = state.get("steps")
        steps: list[dict[str, Any]] = []
        if isinstance(raw_steps, Mapping):
            for step_id, raw_step in raw_steps.items():
                if not isinstance(raw_step, Mapping):
                    continue
                sid = str(raw_step.get("id") or step_id or "")
                role = str(raw_step.get("role") or "").strip()
                agent_id = str(raw_step.get("agent_id") or "")
                steps.append(
                    {
                        "id": sid,
                        "name": role or sid,
                        "agent_id": agent_id,
                        "agent_title": agent_id,
                        "role": role,
                        "task": "",
                        "needs": [],
                        "status": str(raw_step.get("status") or "pending"),
                        "summary": "",
                        "error": raw_step.get("error_code"),
                        "started_at": raw_step.get("started_at"),
                        "ended_at": raw_step.get("ended_at"),
                    }
                )
        timestamps = state.get("timestamps") if isinstance(state.get("timestamps"), Mapping) else {}
        status = str(state.get("status") or "failed")
        err_code = state.get("error_code")
        snap: dict[str, Any] = {
            "test_run_id": str(state.get("run_id") or test_run_id),
            "team_id": state_team_id,
            "prompt": str(state.get("workflow_name") or ""),
            "status": status,
            "phase": status,
            "error": err_code,
            "error_code": err_code,
            "failed_step_id": next((s["id"] for s in steps if s.get("status") == "failed"), None),
            "revision": int(state.get("revision") or 0),
            "created_at": state.get("created_at") or timestamps.get("created_at"),
            "started_at": timestamps.get("started_at"),
            "ended_at": timestamps.get("failed_at")
            or timestamps.get("canceled_at")
            or timestamps.get("completed_at"),
            "updated_at": state.get("updated_at"),
            "steps": steps,
            "result": None,
        }
        return self._heal_persisted_test_run(snap)

    def _finish_test_run_entry(self, run_id: str) -> None:
        self._mcp_grants.pop(run_id, None)
        entry = self._test_runs.get(run_id)
        if entry is not None:
            self._persist_test_run_snapshot(entry.snapshot)
            if entry.activity is not None:
                entry.activity.close()
                entry.activity = None
        self._prune_test_runs()

    def _prune_test_runs(self) -> None:
        finished = [
            entry
            for entry in self._test_runs.values()
            if entry.record.get("status") in TERMINAL_STATUSES
            and (entry.task is None or entry.task.done())
        ]
        if len(finished) <= MAX_RETAINED_TEST_RUNS:
            return
        finished.sort(key=lambda item: item.created_monotonic)
        for stale in finished[: len(finished) - MAX_RETAINED_TEST_RUNS]:
            self._test_runs.pop(stale.run_id, None)

    @staticmethod
    def _failed_step_id(record: Mapping[str, Any]) -> str | None:
        steps = record.get("steps") or []
        root_failure = next(
            (
                step
                for step in steps
                if step.get("status") == "failed" and step.get("error") != "dependency_failed"
            ),
            None,
        )
        if root_failure is not None:
            return str(root_failure["id"])
        any_failure = next((step for step in steps if step.get("status") == "failed"), None)
        return str(any_failure["id"]) if any_failure is not None else None

    @staticmethod
    def _build_test_run_snapshot(
        record: Mapping[str, Any],
        agents_by_id: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        steps: list[dict[str, Any]] = []
        for step in record.get("steps") or []:
            agent_id = str(step.get("agent_id") or "")
            meta = agents_by_id.get(agent_id) or {}
            agent_title = (
                str(meta.get("display_name") or meta.get("title") or agent_id).strip() or agent_id
            )
            step_id = str(step.get("id") or "")
            role = str(step.get("role") or "").strip()
            name = str(step.get("name") or role or step_id).strip() or step_id
            steps.append(
                {
                    "id": step_id,
                    "name": name,
                    "agent_id": agent_id,
                    "agent_title": agent_title,
                    "role": role,
                    "task": str(step.get("task") or ""),
                    "needs": [str(need) for need in step.get("needs") or []],
                    "status": str(step.get("status") or "pending"),
                    "summary": str(step.get("summary") or ""),
                    "branch_key": step.get("branch_key"),
                    "session_date": step.get("session_date"),
                    "evidence_refs": list(step.get("evidence_refs") or []),
                    "reused_from_attempt": step.get("reused_from_attempt"),
                    "error": step.get("error"),
                    "started_at": step.get("started_at"),
                    "ended_at": step.get("ended_at"),
                }
            )
        raw_result = record.get("_test_result")
        result = (
            dict(raw_result)
            if record.get("status") == "completed" and isinstance(raw_result, Mapping)
            else None
        )
        snap: dict[str, Any] = {
            "test_run_id": str(record["id"]),
            "team_id": str(record["team_id"]),
            "prompt": str(record.get("task") or ""),
            "status": str(record.get("status") or "pending"),
            "phase": str(record.get("phase") or "queued"),
            "error": record.get("error"),
            "error_code": record.get("error_code"),
            "failed_step_id": record.get("failed_step_id"),
            "revision": int(record.get("revision", 0)),
            "created_at": record.get("created_at"),
            "started_at": record.get("started_at"),
            "ended_at": record.get("ended_at"),
            "updated_at": record.get("updated_at"),
            "steps": steps,
            "result": result,
        }
        if isinstance(record.get("briefing_validation"), Mapping):
            snap["briefing_validation"] = dict(record["briefing_validation"])
        return snap

    def _collect_test_messages(
        self, collector: list[tuple[str, Mapping[str, Any]]]
    ) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
        messages: list[dict[str, Any]] = []
        sessions: list[tuple[str, str]] = []
        get_conversation = getattr(self.agents, "get_conversation", None)
        for agent_id, result in collector:
            if not isinstance(result, Mapping):
                continue
            direct_messages = result.get("messages")
            if isinstance(direct_messages, list):
                messages.extend(dict(item) for item in direct_messages if isinstance(item, Mapping))
            elif isinstance(result.get("tool_calls"), list):
                messages.append({"role": "assistant", "tool_calls": list(result["tool_calls"])})
            conversation_id = str(result.get("conversation_id") or "").strip()
            if conversation_id:
                sessions.append((agent_id, conversation_id))
                if not isinstance(direct_messages, list) and callable(get_conversation):
                    with suppress(Exception):
                        convo = get_conversation(agent_id, conversation_id)
                        convo_messages = (
                            convo.get("messages") if isinstance(convo, Mapping) else None
                        )
                        if isinstance(convo_messages, list):
                            messages.extend(
                                dict(item) for item in convo_messages if isinstance(item, Mapping)
                            )
        return messages, sessions

    def _cleanup_test_artifacts(
        self, *, team_id: str, run_id: str, sessions: list[tuple[str, str]]
    ) -> None:
        delete_conversation = getattr(self.agents, "delete_conversation", None)
        if callable(delete_conversation):
            for agent_id, conversation_id in dict.fromkeys(sessions):
                with suppress(Exception):
                    delete_conversation(agent_id, conversation_id)
        with suppress(Exception):
            shutil.rmtree(
                self.repository.teams_root / "workspaces" / team_id / run_id,
                ignore_errors=True,
            )

    def _test_bundled_agents(
        self, team: Mapping[str, Any], workflow: list[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        index_fn = getattr(self.platform, "_team_agents_index", None)
        agents_by_id = index_fn() if callable(index_fn) else {}
        members_by_id = {
            str(m.get("agent_id") or ""): m
            for m in team.get("members", []) or []
            if isinstance(m, Mapping)
        }
        steps_by_agent: dict[str, Mapping[str, Any]] = {}
        for step in workflow:
            aid = str(step.get("agent_id") or "")
            if aid and aid not in steps_by_agent:
                steps_by_agent[aid] = step
        bundled: list[dict[str, Any]] = []
        for agent_id in team_bundled_agent_ids(team):
            meta = agents_by_id.get(agent_id) or {}
            member = members_by_id.get(agent_id) or {}
            step = steps_by_agent.get(agent_id) or {}
            title = (
                str(meta.get("display_name") or meta.get("title") or agent_id).strip() or agent_id
            )
            model = str(step.get("model") or meta.get("model") or "").strip()
            role = str(member.get("role") or step.get("role") or "specialist").strip()
            tools = [
                str(t)
                for t in (member.get("allowed_tools") or step.get("allowed_tools") or [])
                if str(t).strip()
            ]
            bundled.append(
                {
                    "id": agent_id,
                    "title": title,
                    "model": model,
                    "role": role,
                    "tools": tools,
                }
            )
        return bundled

    @workspace_activity(lambda self: self.repository.data_dir)
    async def _run_sync(
        self,
        team_id: str,
        body: Mapping[str, Any],
        *,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        self.platform.runtime_updates.require_dispatch()
        team = self.platform.get_team(team_id)
        if not team.get("enabled", True):
            raise ServiceError("team is disabled", status=409, code="team_disabled")
        workflow = self.platform._build_team_workflow(team, body)
        exec_ctx = self._prepare_execution_context(
            team, body, workflow, is_test_run=False, trusted_context=trusted_context
        )
        self._guard_capacity(str(team["id"]))
        await self._require_execution_budgets(team, workflow)
        record = self._new_record(team, body, workflow, mode="sync")
        self._init_run_tracking(record, team, workflow, exec_ctx)
        self.repository.put_team_run(record)
        self._register(record, task=asyncio.current_task())
        try:
            await self._drive(record, team, workflow)
        finally:
            self._deregister(record["id"])
        return record

    def _build_workflow(self, team, body):
        return self.platform._build_team_workflow(team, body)

    def _keep_mcp_grant(self, run_id: str, grant: str) -> None:
        """Let a personal run's steps use the MCP connections of its owner."""
        if grant and not getattr(self.platform, "organization_id", None):
            self._mcp_grants[run_id] = grant

    def _room_turn(self, record):
        if not record["id"].startswith(ROOM_RUN_PREFIX):
            return None
        rooms = getattr(self.platform, "team_rooms", None)
        turn = rooms.run_turn(record) if rooms is not None else None
        if turn is None:
            raise ServiceError("Room turn unavailable", status=404, code="room_not_found")
        return turn

    async def _room_chat(self, record, turn, agent_id, request, on_started):
        return await self.platform.team_rooms.chat_stage(
            record, turn, agent_id, request, on_started
        )

    async def _chat_stage(self, record, turn, agent_id, request):
        if turn is None:
            request = {**request, "parent_run_id": record["id"]}
            grant = self._mcp_grants.get(record["id"])
            if grant:
                request["_mcp_grant"] = grant
            result = await self.agents.chat(agent_id, request)
            collector = record.get("_test_collector")
            if isinstance(collector, list):
                collector.append((agent_id, result))
            return result

        async def on_started():
            active = record.setdefault("active_agent_ids", [])
            active.append(agent_id)
            await self._persist(record)

        try:
            return await self._room_chat(record, turn, agent_id, request, on_started)
        finally:
            active = record.get("active_agent_ids", [])
            if agent_id in active:
                active.remove(agent_id)
                await self._persist(record)

    def get_run(self, team_id: str, run_id: str) -> dict[str, Any]:
        record = self._heal_if_stale(self.repository.get_team_run(team_id, run_id))
        return self._hydrate_execution_metadata(record)

    async def get_run_session(
        self, team_id: str, run_id: str, session_id: str, principal: Any = None
    ) -> dict[str, Any]:
        """Read an isolated agent execution session strictly through Team run authorization."""
        rooms = getattr(self.platform, "team_rooms", None)
        if rooms is not None and principal is not None:
            rooms.authorize(principal)
        team = self.platform.get_team(team_id)
        record = self.get_run(team_id, run_id)
        agent_id = ""
        role = ""
        step_id = None
        if record.get("coordinator_conversation_id") == session_id:
            agent_id = str(record.get("orchestrator_id") or team["orchestrator_id"])
            role = "Coordinator"
        elif record.get("synthesis_conversation_id") == session_id:
            agent_id = str(
                record.get("synthesis_agent_id")
                or team.get("synthesis_agent_id")
                or record.get("orchestrator_id")
                or team["orchestrator_id"]
            )
            role = "Synthesizer"
        else:
            for step in record.get("steps") or []:
                if step.get("conversation_id") == session_id:
                    agent_id = str(step.get("agent_id") or "")
                    role = str(step.get("role") or "")
                    step_id = str(step.get("id") or "")
                    break
        if not agent_id:
            raise ServiceError(
                "Team execution session not found",
                status=404,
                code="team_run_session_not_found",
            )
        try:
            payload = self.agents.get_conversation(agent_id, session_id)
        except EXPECTED_ERRORS as error:
            if getattr(error, "status", None) == 404:
                raise ServiceError(
                    "Team execution session not found",
                    status=404,
                    code="team_run_session_not_found",
                ) from error
            raise
        usage = None
        usage_fn = getattr(self.platform, "conversation_usage", None) or getattr(
            getattr(self.platform, "native_platform", None), "conversation_usage", None
        )
        if callable(usage_fn):
            try:
                maybe_usage = usage_fn(agent_id, session_id)
                usage = await maybe_usage if inspect.isawaitable(maybe_usage) else maybe_usage
            except EXPECTED_ERRORS:
                usage = None
        return {
            "team_id": team_id,
            "run_id": run_id,
            "session_id": session_id,
            "conversation_id": session_id,
            "agent_id": agent_id,
            "role": role,
            "step_id": step_id,
            "messages": payload.get("messages") or [],
            "usage": usage,
            "readonly": True,
        }

    def list_runs(self, team_id: str, limit: Any = None) -> list[dict[str, Any]]:
        self.platform.get_team(team_id)
        rows = self.repository.list_team_runs(team_id, limit=self._clamp_limit(limit))
        return [
            self._hydrate_execution_metadata(self._summarize_for_list(self._heal_if_stale(record)))
            for record in rows
        ]

    async def cancel_run(self, team_id: str, run_id: str) -> dict[str, Any]:
        self.platform.get_team(team_id)
        entry = self._active.get(run_id)
        if entry and entry.team_id == team_id and entry.task and not entry.task.done():
            entry.task.cancel()
            with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(entry.task), timeout=30)
            return self.get_run(team_id, run_id)
        record = self._heal_if_stale(self.repository.get_team_run(team_id, run_id))
        if record["status"] in TERMINAL_STATUSES:
            raise ServiceError("run has already finished", status=409, code="run_already_finished")
        capacity = getattr(self.platform, "run_admission", None)
        if capacity is not None and capacity.store.is_waiting(record["id"]):
            await self._finalize(record, "cancelled", error="cancelled")
            self._emit_run_event(
                record,
                event_type="run.canceled",
                status="canceled",
                error_code="cancelled",
            )
        return record

    def delete_run(self, team_id: str, run_id: str) -> dict[str, Any]:
        self.platform.get_team(team_id)
        record = self._heal_if_stale(self.repository.get_team_run(team_id, run_id))
        if record["status"] not in TERMINAL_STATUSES:
            raise ServiceError(
                "cancel the active run before deleting it",
                status=409,
                code="team_run_active",
            )
        if not self.repository.delete_team_run(team_id, run_id):
            raise ServiceError("team run not found", status=404, code="run_not_found")
        return {"id": run_id, "team_id": team_id, "deleted": True}

    async def shutdown(self) -> None:
        tasks = [
            entry.task
            for entry in list(self._active.values())
            if entry.task and not entry.task.done()
        ] + [
            entry.task
            for entry in list(self._test_runs.values())
            if entry.task and not entry.task.done()
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task

    def registry_entry(self, run_id: str) -> _ActiveRun | None:
        return self._active.get(run_id)

    async def _require_execution_budgets(
        self,
        team: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
    ) -> None:
        """Gate a team task once, before any coordinator or worker call starts."""
        if self.analytics is None:
            return
        agent_ids = {
            str(team["orchestrator_id"]),
            str(team.get("synthesis_agent_id") or team["orchestrator_id"]),
            *(str(step["agent_id"]) for step in workflow),
        }
        for agent_id in sorted(agent_ids):
            await self.analytics.require_execution_budget(agent_id)

    def sanitized(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Full record with only whitelisted keys (records are built clean, so
        this is a defensive copy — never composed prompts, stderr, or reasoning)."""
        return dict(record)

    # ---- registry -------------------------------------------------------

    def _guard_capacity(self, team_id: str) -> None:
        if team_id in self._by_team:
            raise ServiceError(
                "a run is already active for this team", status=409, code="team_run_active"
            )
        if len(self._active) >= MAX_ACTIVE_TEAM_RUNS:
            raise ServiceError("too many active team runs", status=409, code="too_many_team_runs")

    def _register(self, record: Mapping[str, Any], task: asyncio.Task | None) -> _ActiveRun:
        entry = _ActiveRun(run_id=str(record["id"]), team_id=str(record["team_id"]), task=task)
        entry.activity = WorkspaceActivity(self.repository.data_dir)
        self._active[entry.run_id] = entry
        self._by_team[entry.team_id] = entry.run_id
        return entry

    def _deregister(self, run_id: str) -> None:
        entry = self._active.pop(run_id, None)
        if entry and entry.activity:
            entry.activity.close()
        if entry and entry.executor_fence is not None:
            release(entry.executor_fence)
        if entry and self._by_team.get(entry.team_id) == run_id:
            self._by_team.pop(entry.team_id, None)

    # ---- record shaping -------------------------------------------------

    def _new_record(
        self,
        team: Mapping[str, Any],
        body: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
        *,
        mode: str,
    ) -> dict[str, Any]:
        now = iso()
        task = str(body.get("task") or "").strip()
        synthesis = str(
            body.get("synthesis")
            or team.get("synthesis_instruction")
            or "Synthesize these workflow results into one final answer."
        ).strip()
        steps = [
            {
                "id": str(step["id"]),
                "agent_id": str(step["agent_id"]),
                "role": str(step["role"]),
                "task": str(step["task"]),
                "model": step.get("model"),
                "needs": [str(need) for need in step["needs"]],
                "allowed_tools": [str(tool) for tool in step["allowed_tools"]],
                "skills": [str(skill) for skill in step.get("skills") or []],
                **{
                    key: step[key]
                    for key in ("timeout_seconds", "branch_key")
                    if step.get(key) is not None
                },
                "status": "pending",
                "summary": "",
                "summary_chars": 0,
                "error": None,
                "conversation_id": None,
                "started_at": None,
                "ended_at": None,
            }
            for step in workflow
        ]
        return {
            "id": "tr_" + uuid.uuid4().hex,
            "team_id": str(team["id"]),
            "status": "pending",
            "error": None,
            "mode": mode,
            "task": task,
            "synthesis_instruction": synthesis,
            "orchestrator_id": str(team["orchestrator_id"]),
            "orchestrator_summary": "",
            "coordinator_conversation_id": None,
            "synthesis_conversation_id": None,
            "created_at": now,
            "started_at": None,
            "ended_at": None,
            "completed_at": None,
            "updated_at": now,
            "revision": 0,
            "steps": steps,
        }

    def _summarize_for_list(self, record: Mapping[str, Any]) -> dict[str, Any]:
        trimmed = dict(record)
        trimmed["orchestrator_summary"] = ""
        steps = []
        for step in record["steps"]:
            item = dict(step)
            item["summary_chars"] = int(step.get("summary_chars") or len(step.get("summary") or ""))
            item["summary"] = ""
            steps.append(item)
        trimmed["steps"] = steps
        return trimmed

    @staticmethod
    def _clamp_limit(limit: Any) -> int:
        try:
            return max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            return 20

    @staticmethod
    def _cap(text: str) -> str:
        return text[:SUMMARY_CAP] + "\n…[truncated]" if len(text) > SUMMARY_CAP else text

    def _enabled_agent_skills(self, agent_id: str) -> list[str]:
        try:
            skills = self.agents.list_skills(agent_id).get("skills", [])
        except EXPECTED_ERRORS:
            return []
        return sorted(
            {
                str(item.get("skill_id") or "").strip()
                for item in skills
                if item.get("enabled", True) and str(item.get("skill_id") or "").strip()
            }
        )

    # ---- persistence + staleness ---------------------------------------

    async def _persist(self, record: dict[str, Any]) -> None:
        if record.get("mode") == "test":
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = iso()
            entry = self._test_runs.get(str(record["id"]))
            if entry is not None:
                entry.snapshot = self._build_test_run_snapshot(record, entry.agents_by_id)
                self._persist_test_run_snapshot(entry.snapshot)
                entry.changed.set()
                entry.changed.clear()
            return
        if getattr(self.platform, "run_admission", None) is not None:
            latest = self.repository.get_team_run(record["team_id"], record["id"])
            if latest["status"] in TERMINAL_STATUSES and record["status"] not in TERMINAL_STATUSES:
                record.update(latest)
                return
        record["revision"] = int(record.get("revision", 0)) + 1
        record["updated_at"] = iso()
        self.repository.put_team_run(record)
        rooms = getattr(self.platform, "team_rooms", None)
        if rooms is not None:
            rooms.observe_team_run(record)
        entry = self._active.get(record["id"])
        if entry is not None:
            entry.changed.set()
            entry.changed.clear()

    def _heal_if_stale(self, record: dict[str, Any]) -> dict[str, Any]:
        capacity = getattr(self.platform, "run_admission", None)
        if capacity is not None and (
            capacity.store.is_waiting(record["id"]) or capacity.store.team_active(record["id"])
        ):
            return record
        # Runs created before terminal agents exposed their own sessions do not
        # contain these fields. Normalize them at the API boundary so callers
        # can distinguish "no session" from a missing/legacy contract.
        record.setdefault("coordinator_conversation_id", None)
        record.setdefault("synthesis_conversation_id", None)
        record.setdefault("completed_at", record.get("ended_at"))
        if record.get("status") in {"pending", "running"} and record.get("id") not in self._active:
            # The caller may have read this record before the executor finished.
            # An executor persists its terminal record before it stops being
            # active, so only a fresh read can prove that the run was abandoned.
            latest = self.repository.get_team_run(record["team_id"], record["id"])
            if latest["status"] in TERMINAL_STATUSES:
                record.clear()
                record.update(latest)
                return record
            record["status"] = "failed"
            if "active_agent_ids" in record:
                record["active_agent_ids"] = []
            record["error"] = "interrupted_by_restart"
            record["ended_at"] = iso()
            record["completed_at"] = None
            self._cancel_open_steps(record)
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = iso()
            self._record_pending_terminalization(record, status="failed")
            self.repository.put_team_run(record)
            self._emit_run_event(
                record,
                event_type="run.failed",
                status="failed",
                error_code="interrupted_by_restart",
            )
        return record

    @staticmethod
    def _cancel_open_steps(record: dict[str, Any]) -> None:
        for step in record["steps"]:
            if step["status"] not in {"completed", "failed"}:
                step["status"] = "cancelled"
                if step.get("ended_at") is None:
                    step["ended_at"] = iso()

    @staticmethod
    def _apply_binding_to_context(ctx: dict[str, Any], binding_id: str) -> None:
        ctx["binding_id"] = binding_id
        ctx["delegation_id"] = binding_id
        ctx["binding_activated"] = True
        nested = ctx.get("document_access_context")
        if isinstance(nested, Mapping):
            updated_nested = dict(nested)
            updated_nested["binding_id"] = binding_id
            updated_nested["delegation_id"] = binding_id
            ctx["document_access_context"] = updated_nested

    def _persist_acknowledged_binding(
        self,
        record: dict[str, Any],
        run_ctx: dict[str, Any],
        confirmed_binding_id: str,
    ) -> None:
        """Persist Control's acknowledged child binding across run state, record, and queue."""
        import json

        binding_id = str(confirmed_binding_id or "").strip()
        if not binding_id:
            return
        run_id = str(record["id"])
        self._apply_binding_to_context(run_ctx, binding_id)
        if record.get("mode") != "test":
            with suppress(StoreError):
                latest = self.repository.get_team_run(record["team_id"], run_id)
                if latest.get("status") in TERMINAL_STATUSES:
                    record.update(latest)
        record["binding_id"] = binding_id
        record["binding_activated"] = True
        if record.get("mode") != "test":
            with suppress(StoreError):
                self.repository.put_team_run(record)
        persisted_state = self.execution_events.get_run_state(run_id)
        if isinstance(persisted_state, dict):
            self._apply_binding_to_context(persisted_state, binding_id)
            with suppress(StoreError):
                self.execution_events.repository.put_run_state(run_id, persisted_state)
        capacity = getattr(self.platform, "run_admission", None)
        store = getattr(capacity, "store", None) if capacity is not None else None
        conn_factory = getattr(store, "connection", None) if store is not None else None
        if callable(conn_factory):
            try:
                with conn_factory() as db:
                    row = db.execute(
                        "SELECT payload FROM pending_runs WHERE id = ?",
                        (run_id,),
                    ).fetchone()
                    if row is not None:
                        payload = json.loads(row["payload"])
                        if isinstance(payload, dict):
                            exec_ctx = payload.get("execution_context")
                            if isinstance(exec_ctx, dict):
                                self._apply_binding_to_context(exec_ctx, binding_id)
                            queued_record = payload.get("_record")
                            if isinstance(queued_record, dict):
                                queued_record["binding_id"] = binding_id
                                queued_record["binding_activated"] = True
                            db.execute(
                                "UPDATE pending_runs SET payload = ? WHERE id = ?",
                                (json.dumps(payload, ensure_ascii=False), run_id),
                            )
            except Exception:
                logger.warning(
                    "Failed to persist acknowledged binding into admission queue",
                    extra={"event": "team_run_binding_queue_persist_failed", "run_id": run_id},
                )

    def _resolve_terminalization_context(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve execution context for terminalization, preserving acknowledged child binding."""
        run_id = str(record["id"])
        resolved: dict[str, Any] = {}
        persisted_state = self.execution_events.get_run_state(run_id)
        if isinstance(persisted_state, Mapping):
            resolved.update(persisted_state)
        in_memory = self._run_contexts.get(run_id)
        if isinstance(in_memory, Mapping):
            for key, value in in_memory.items():
                if value is not None or key not in resolved:
                    resolved[key] = value
        acknowledged_binding = str(record.get("binding_id") or "").strip()
        if acknowledged_binding:
            self._apply_binding_to_context(resolved, acknowledged_binding)
        elif record.get("binding_activated"):
            resolved["binding_activated"] = True
        return resolved

    def _build_terminalization_context(self, record: Mapping[str, Any]) -> Any:
        if record.get("mode") == "test" or self.r3_adapter is None:
            return None
        run_ctx = self._resolve_terminalization_context(record)
        if not should_terminalize_team_binding(record, run_ctx):
            return None
        try:
            steps = record.get("steps") or []
            agent_id = str(
                (steps[0].get("agent_id") if steps else None)
                or record.get("orchestrator_id")
                or "brain"
            )
            return self.r3_adapter.build_context(
                run_ctx,
                run_id=str(record["id"]),
                step_id="finalize",
                agent_id=agent_id,
                attempt=int(run_ctx.get("attempt") or 1),
            )
        except Exception:
            return None

    def _record_pending_terminalization(
        self,
        record: Mapping[str, Any],
        *,
        status: str,
        term_ctx: Any = None,
    ) -> Any:
        if status not in TERMINAL_STATUSES or self.r3_adapter is None:
            return None
        resolved_ctx = (
            term_ctx if term_ctx is not None else self._build_terminalization_context(record)
        )
        if resolved_ctx is None:
            return None
        record_fn = getattr(self.r3_adapter, "record_pending_terminalization", None)
        if callable(record_fn):
            with suppress(Exception):
                record_fn(resolved_ctx, status=status)
        return resolved_ctx

    async def _finalize(
        self, record: dict[str, Any], status: str, *, error: str | None = None
    ) -> None:
        self._mcp_grants.pop(record["id"], None)
        record["status"] = status
        if "active_agent_ids" in record:
            record["active_agent_ids"] = []
        if error is not None:
            record["error"] = error
        record["ended_at"] = iso()
        record["completed_at"] = record["ended_at"] if status == "completed" else None
        if status in {"cancelled", "failed"}:
            self._cancel_open_steps(record)
        # Write durable terminalization intent before persisting terminal record state.
        term_ctx = self._record_pending_terminalization(record, status=status)
        await self._persist(record)
        if term_ctx is not None and self.r3_adapter is not None:
            with suppress(Exception):
                await self.r3_adapter.terminalize_execution(term_ctx, status=status)

    # ---- background driver + engine ------------------------------------

    async def _drive(
        self, record: dict[str, Any], team: Mapping[str, Any], workflow: list[Mapping[str, Any]]
    ) -> None:
        try:
            latest = self.repository.get_team_run(record["team_id"], record["id"])
            if latest["status"] in TERMINAL_STATUSES:
                return
            run_id = str(record["id"])
            run_ctx = self._run_contexts.get(run_id)
            if run_ctx is None:
                persisted_state = self.execution_events.get_run_state(run_id)
                if record.get("capacity") is not None or isinstance(persisted_state, Mapping):
                    run_ctx = self.restore_queued_execution_policy(
                        record, team, workflow, persisted_state
                    )
            confirmed_act_ctx = None
            if (
                isinstance(run_ctx, dict)
                and record.get("mode") != "test"
                and has_project_document_scope(run_ctx)
                and self.r3_adapter is not None
                and self.document_access_verifier is None
            ):
                initial_agent_id = str(
                    (workflow[0].get("agent_id") if workflow else None)
                    or team.get("orchestrator_id")
                    or "brain"
                )
                act_ctx = self.r3_adapter.build_context(
                    run_ctx,
                    run_id=run_id,
                    step_id=str(workflow[0].get("id") if workflow else "step-1"),
                    agent_id=initial_agent_id,
                    attempt=int(run_ctx.get("attempt") or 1),
                )
                if act_ctx is not None:
                    confirmed = await self.r3_adapter.activate_execution(act_ctx)
                    confirmed_act_ctx = confirmed
                    self._persist_acknowledged_binding(record, run_ctx, confirmed.binding_id)
                    if record.get("status") in TERMINAL_STATUSES:
                        self._record_pending_terminalization(
                            record, status=str(record["status"]), term_ctx=confirmed_act_ctx
                        )
                        with suppress(Exception):
                            await self.r3_adapter.terminalize_execution(
                                confirmed_act_ctx, status=str(record["status"])
                            )
                        return
            record["status"] = "running"
            record["started_at"] = iso()
            await self._persist(record)
            if record["status"] != "running":
                if confirmed_act_ctx is not None and self.r3_adapter is not None:
                    self._record_pending_terminalization(
                        record, status=str(record["status"]), term_ctx=confirmed_act_ctx
                    )
                    with suppress(Exception):
                        await self.r3_adapter.terminalize_execution(
                            confirmed_act_ctx, status=str(record["status"])
                        )
                return
            self._emit_run_event(record, event_type="run.started", status="running")
            summary = await self._execute_workflow(record, team, workflow)
            record["orchestrator_summary"] = self._cap(summary)
            if record.get("briefing_validation", {}).get("status") == "blocked":
                raise ServiceError(
                    "Market briefing validation blocked",
                    status=422,
                    code="briefing_validation_not_verified",
                )
            self._persist_completion_review_intent(record, output_text=summary, is_test_run=False)
            await self._finalize(record, "completed")
            self._finalize_r2_outcome(record, output_text=summary, is_test_run=False)
        except asyncio.CancelledError:
            await self._finalize(record, "cancelled", error="cancelled")
            self._emit_run_event(
                record, event_type="run.cancelled", status="cancelled", error_code="cancelled"
            )
            raise
        except EXPECTED_ERRORS as error:
            code = str(getattr(error, "code", "worker_failed"))
            await self._finalize(record, "failed", error=code)
            self._emit_run_event(record, event_type="run.failed", status="failed", error_code=code)
        except Exception as error:
            logger.warning("Team execution failed: %s", type(error).__name__)
            await self._finalize(record, "failed", error="internal_error")
            self._emit_run_event(
                record, event_type="run.failed", status="failed", error_code="internal_error"
            )

    async def _execute_workflow(
        self, record: dict[str, Any], team: Mapping[str, Any], workflow: list[Mapping[str, Any]]
    ) -> str:
        room_turn = self._room_turn(record)
        organization_execution = bool(getattr(self.platform, "organization_id", None))
        bind_stage = room_turn is not None or organization_execution
        is_test_run = record.get("mode") == "test"
        run_id = str(record["id"])
        run_ctx = self._run_contexts.get(run_id)
        if run_ctx is None:
            if record.get("capacity") is not None:
                run_ctx = self.restore_queued_execution_policy(record, team, workflow)
            else:
                run_ctx = {}
        require_result_review = bool(run_ctx.get("_require_result_review", False))
        blocked_actions: list[dict[str, Any]] = run_ctx.setdefault("_blocked_actions", [])

        def _collect_stage_invocations(
            gate: WorkflowInvocationGate,
            stage_result: Mapping[str, Any],
            stage_step_id: str | None,
        ) -> None:
            seen_inv_ids = {
                str(item.get("id") or "") for item in gate.invocations if isinstance(item, Mapping)
            }
            raw_invocations = stage_result.get("workflow_invocations")
            if isinstance(raw_invocations, list):
                for item in raw_invocations:
                    if not isinstance(item, Mapping):
                        continue
                    inv_id = str(item.get("id") or "").strip()
                    if inv_id and inv_id in seen_inv_ids:
                        continue
                    if inv_id:
                        seen_inv_ids.add(inv_id)
                    gate.invocations.append(dict(item))

            seen_ids = {str(item.get("action_id") or "") for item in blocked_actions}
            for action in gate.blocked_actions:
                aid = str(action.get("action_id") or "")
                if aid and aid not in seen_ids:
                    blocked_actions.append(action)
                    seen_ids.add(aid)

            raw_blocked = stage_result.get("blocked_invocations")
            if isinstance(raw_blocked, list):
                for idx, item in enumerate(raw_blocked):
                    if not isinstance(item, Mapping):
                        continue
                    tool_name = str(item.get("tool_name") or item.get("name") or "").strip()
                    if not tool_name:
                        continue
                    aid = str(
                        item.get("action_id")
                        or item.get("id")
                        or f"{stage_step_id or 'stage'}:{tool_name}:{idx}"
                    ).strip()
                    if aid in seen_ids:
                        continue
                    action_record = build_blocked_action_record(
                        action_id=aid,
                        tool_name=tool_name,
                        step_id=str(item.get("step_id") or stage_step_id or "") or None,
                        arguments=(
                            item.get("payload")
                            if isinstance(item.get("payload"), Mapping)
                            else item.get("arguments")
                            if isinstance(item.get("arguments"), Mapping)
                            else None
                        ),
                        connection_id=item.get("connection_id") or item.get("mcp_connection_id"),
                        mcp_server=item.get("mcp_server"),
                        files=item.get("files") if isinstance(item.get("files"), list) else None,
                        is_test_run=is_test_run,
                    )
                    if item.get("destination_digest"):
                        action_record["destination_digest"] = str(item["destination_digest"])
                        action_record["target_digest"] = str(item["destination_digest"])
                    if item.get("summary"):
                        action_record["summary"] = str(item["summary"])[:512]
                    if item.get("destination_summary"):
                        action_record["destination_summary"] = str(item["destination_summary"])[
                            :256
                        ]
                    blocked_actions.append(action_record)
                    seen_ids.add(aid)

            if is_test_run or require_result_review:
                direct_calls = stage_result.get("tool_calls")
                if isinstance(direct_calls, list):
                    for idx, item in enumerate(direct_calls):
                        if not isinstance(item, Mapping):
                            continue
                        fn = item.get("function")
                        tool_name = str(
                            (fn.get("name") if isinstance(fn, Mapping) else None)
                            or item.get("name")
                            or item.get("tool")
                            or ""
                        ).strip()
                        if not tool_name or not is_external_send_tool(tool_name):
                            continue
                        status = str(item.get("status") or "").strip().casefold()
                        if status not in {"blocked", "dry_run"}:
                            continue
                        aid = str(
                            item.get("id") or f"{stage_step_id or 'stage'}:{tool_name}:{idx}"
                        ).strip()
                        if aid in seen_ids:
                            continue
                        args_obj = (
                            fn.get("arguments")
                            if isinstance(fn, Mapping) and isinstance(fn.get("arguments"), Mapping)
                            else item.get("arguments")
                            if isinstance(item.get("arguments"), Mapping)
                            else item.get("payload")
                            if isinstance(item.get("payload"), Mapping)
                            else None
                        )
                        action_record = build_blocked_action_record(
                            action_id=aid,
                            tool_name=tool_name,
                            step_id=stage_step_id,
                            arguments=args_obj,
                            connection_id=item.get("connection_id")
                            or item.get("mcp_connection_id"),
                            mcp_server=item.get("mcp_server"),
                            files=item.get("files")
                            if isinstance(item.get("files"), list)
                            else None,
                            is_test_run=is_test_run,
                        )
                        blocked_actions.append(action_record)
                        seen_ids.add(aid)

        async def chat(agent_id, request):
            result = await self._chat_stage(record, room_turn, agent_id, request)
            cleaned_response, had_cli_warnings = sanitize_cli_output(
                str(result.get("response") or "")
            )
            if isinstance(result, dict):
                result["response"] = cleaned_response
                if had_cli_warnings:
                    result["had_cli_warnings"] = True
            if (
                result.get("failed")
                or _RAW_TOOL_CALL.search(cleaned_response)
                or result.get("exit_code", 0) != 0
                or (not cleaned_response and not (room_turn and result.get("artifact_ref")))
            ):
                code = (
                    "worker_warning_only_or_empty"
                    if had_cli_warnings and not cleaned_response and result.get("exit_code", 0) == 0
                    else "worker_failed"
                )
                raise ServiceError("Team worker did not complete", status=502, code=code)
            return result

        communication_level = max(0, min(3, int(team.get("communication_level", 1))))
        # L3 is deliberately turn-based. Serializing stages avoids two dialogue
        # participants holding each other's per-profile execution lock.
        max_parallel = 1 if communication_level >= 3 else max(1, int(team.get("max_parallel") or 1))
        semaphore = asyncio.Semaphore(max_parallel)
        agent_locks: dict[str, asyncio.Lock] = {}
        steps_by_id = {str(step["id"]): step for step in record["steps"]}
        workflow_by_id = {str(step["id"]): step for step in workflow}
        scratchpad_lock = asyncio.Lock()
        scratchpad = None
        if room_turn is None and (communication_level >= 2 or team.get("shared_workspace")):
            scratchpad = (
                self.repository.teams_root
                / "workspaces"
                / str(team["id"])
                / str(record["id"])
                / "SCRATCHPAD.md"
            )
            self.repository.atomic_write(
                scratchpad,
                (f"# Shared scratchpad\n\nTeam: {team['name']}\nRun: {record['id']}\n\n").encode(),
                mode=0o640,
            )

        coordinator_guidance = ""
        coordinator_prompt = (
            str(team.get("coordinator_prompt") or "").strip() or DEFAULT_TEAM_COORDINATOR_PROMPT
        )
        if coordinator_prompt:
            workflow_outline = "\n".join(
                f"- {step['id']} ({step['role']}): {step['task']}" for step in workflow
            )
            coordinator_request: dict[str, Any] = {
                "message": (
                    f"{coordinator_prompt}\n\n"
                    f"Team objective:\n{record.get('task') or 'Use the saved workflow objective.'}\n\n"
                    f"Workflow:\n{workflow_outline}\n\n"
                    "Return concise execution guidance for the worker stages."
                ),
            }
            if bind_stage:
                coordinator_request["_room_stage"] = "plan"
            if team.get("coordinator_model"):
                coordinator_request["model"] = team["coordinator_model"]
            coordinator_skills = team.get("coordinator_skills")
            if coordinator_skills is None:
                coordinator_skills = self._enabled_agent_skills(str(team["orchestrator_id"]))
            if coordinator_skills:
                coordinator_request["skills"] = list(coordinator_skills)
            coord_gate = build_invocation_gate(
                run_id=run_id,
                step_id="__coordination__",
                configured_tools=list(team.get("coordinator_allowed_tools") or []),
                is_test_run=is_test_run,
                require_result_review=require_result_review,
            )
            if is_test_run or require_result_review:
                coordinator_request["toolsets"] = list(coord_gate.allowed_toolsets)
                coordinator_request["_deny_all_tools"] = coord_gate.deny_all
                coordinator_request["_workflow_invocation_gate"] = coord_gate
            elif team.get("coordinator_allowed_tools"):
                coordinator_request["toolsets"] = list(coord_gate.allowed_toolsets)
            if is_test_run or require_result_review:
                with bind_invocation_gate(coord_gate):
                    coordinated = await chat(
                        str(team["orchestrator_id"]),
                        coordinator_request,
                    )
            else:
                coordinated = await chat(
                    str(team["orchestrator_id"]),
                    coordinator_request,
                )
            _collect_stage_invocations(coord_gate, coordinated, "__coordination__")
            coordinator_guidance = str(coordinated.get("response") or "").strip()
            if coordinated.get("conversation_id"):
                record["coordinator_conversation_id"] = str(coordinated["conversation_id"])
                await self._persist(record)

        def request_for(
            step: Mapping[str, Any],
            message: str,
            *,
            extra_allowed_tools: list[str] | None = None,
            scoped_mcp_tools: Sequence[str] | None = None,
        ) -> tuple[dict[str, Any], WorkflowInvocationGate]:
            request: dict[str, Any] = {"message": message}
            if bind_stage:
                request.update(_room_stage="step", _room_step_id=step["id"])
            if step.get("model"):
                request["model"] = step["model"]
            gate = build_invocation_gate(
                run_id=run_id,
                step_id=str(step["id"]),
                configured_tools=list(step["allowed_tools"]),
                is_test_run=is_test_run,
                require_result_review=require_result_review,
                extra_allowed_tools=extra_allowed_tools,
                scoped_mcp_tools=list(scoped_mcp_tools) if scoped_mcp_tools else None,
                allow_default_test_tools=True,
            )
            if is_test_run or require_result_review or scoped_mcp_tools:
                request["toolsets"] = list(gate.allowed_toolsets)
                request["_deny_all_tools"] = gate.deny_all
                request["_workflow_invocation_gate"] = gate
            elif step["allowed_tools"]:
                request["toolsets"] = list(gate.allowed_toolsets)
            if step.get("skills"):
                request["skills"] = list(step["skills"])
            return request, gate

        def review_request(
            step: Mapping[str, Any], message: str
        ) -> tuple[dict[str, Any], WorkflowInvocationGate]:
            allowed_review = (
                ["todo"]
                if (
                    (not organization_execution and not is_test_run and not require_result_review)
                    or "todo" in step["allowed_tools"]
                )
                else []
            )
            gate = build_invocation_gate(
                run_id=run_id,
                step_id=str(step["id"]),
                configured_tools=allowed_review,
                is_test_run=is_test_run,
                require_result_review=require_result_review,
            )
            request: dict[str, Any] = {"message": message, "toolsets": list(gate.allowed_toolsets)}
            if is_test_run or require_result_review:
                request["_deny_all_tools"] = gate.deny_all
                request["_workflow_invocation_gate"] = gate
            if bind_stage:
                request.update(_room_stage="review", _room_step_id=step["id"])
                if step.get("model"):
                    request["model"] = step["model"]
            return request, gate

        async def append_scratchpad(step: Mapping[str, Any], summary: str) -> None:
            if scratchpad is None:
                return
            async with scratchpad_lock:
                current = scratchpad.read_text(encoding="utf-8")
                addition = f"\n## {step['id']} · {step['role']}\n\n{self._cap(summary)}\n"
                self.repository.atomic_write(
                    scratchpad,
                    (current + addition).encode("utf-8"),
                    mode=0o640,
                )

        async def run_step(
            step: Mapping[str, Any], completed: Mapping[str, Mapping[str, Any]]
        ) -> dict[str, Any]:
            step_record = steps_by_id[str(step["id"])]
            if any(completed[dependency]["status"] != "completed" for dependency in step["needs"]):
                step_record.update(status="failed", error="dependency_failed", ended_at=iso())
                await self._persist(record)
                self._emit_run_event(
                    record,
                    event_type="run.step.failed",
                    status="failed",
                    step_id=str(step["id"]),
                    error_code="dependency_failed",
                )
                return {
                    "id": step["id"],
                    "role": step["role"],
                    "status": "failed",
                    "error": "dependency_failed",
                }
            agent_lock = agent_locks.setdefault(str(step["agent_id"]), asyncio.Lock())
            async with agent_lock, semaphore:
                step_record["status"] = "running"
                step_record["started_at"] = iso()
                await self._persist(record)
                self._emit_run_event(
                    record,
                    event_type="run.step.started",
                    status="running",
                    step_id=str(step["id"]),
                )
                upstream = []
                for dependency in step["needs"]:
                    result = completed[dependency]
                    value = (
                        result.get("summary")
                        or f"Failed with {result.get('error', 'worker_failed')}"
                    )
                    upstream.append(f"[{dependency}] {value}")
                prompt = (
                    f"Role: {step['role']}\n"
                    "Do not ask for clarification or write memory. Return only a final summary.\n\n"
                    f"Task: {step['task']}"
                )
                if record.get("mode") == "test":
                    prompt += (
                        "\n\nSource citation requirement: whenever you report figures, facts, "
                        "or documents retrieved from the web, MCP tools, APIs, or workspace files, "
                        "cite the exact source name, URL or MCP tool/query, and data date/period."
                    )
                if upstream and communication_level >= 1:
                    prompt += "\n\nUpstream results:\n" + "\n\n".join(upstream)
                if coordinator_guidance:
                    prompt += "\n\nCoordinator guidance:\n" + coordinator_guidance
                if scratchpad is not None and getattr(self.platform, "distributed_workers", False):
                    prompt += "\n\nTeam findings:\n" + self._cap(
                        scratchpad.read_text(encoding="utf-8")
                    )
                elif scratchpad is not None:
                    prompt += (
                        f"\n\nShared team scratchpad: {scratchpad}\n"
                        "Read it before working. You may add useful intermediate findings "
                        "when file access is enabled; do not overwrite other agents' entries."
                    )
                try:
                    doc_context = self._build_step_document_context(record, step, run_ctx)
                    await self._verify_step_document_access(
                        record, step, run_ctx, doc_context=doc_context
                    )
                    step_id_str = str(step["id"])
                    raw_step_mcp = (
                        (run_ctx.get("step_mcp_grants") or {}).get(step_id_str)
                        if isinstance(run_ctx.get("step_mcp_grants"), Mapping)
                        else None
                    )
                    required_mcp_steps = {
                        str(sid).strip()
                        for sid in (run_ctx.get("required_mcp_step_ids") or ())
                        if str(sid).strip()
                    }
                    step_mcp_scope: WorkflowStepMCPScope | None = None
                    if (
                        isinstance(raw_step_mcp, Mapping)
                        and str(raw_step_mcp.get("grant") or "").strip()
                    ):
                        expires_at_raw = str(raw_step_mcp.get("expires_at") or "").strip()
                        if expires_at_raw:
                            try:
                                exp_dt = datetime.fromisoformat(
                                    expires_at_raw.replace("Z", "+00:00")
                                )
                                if exp_dt.tzinfo is None:
                                    exp_dt = exp_dt.replace(tzinfo=UTC)
                                if exp_dt <= datetime.now(UTC):
                                    raise ServiceError(
                                        "Step MCP grant is expired; fresh authorization required",
                                        status=403,
                                        code="reauthorization_required",
                                    )
                            except ValueError as exc:
                                raise ServiceError(
                                    "Step MCP grant expiration is invalid",
                                    status=403,
                                    code="reauthorization_required",
                                ) from exc
                        step_mcp_scope = WorkflowStepMCPScope(
                            run_id=run_id,
                            attempt=int(run_ctx.get("attempt") or 1),
                            step_id=step_id_str,
                            catalog_id=str(
                                raw_step_mcp.get("catalog_id") or "xno-financial-statements"
                            ),
                            grant=str(raw_step_mcp.get("grant") or ""),
                            allowed_tools=tuple(
                                str(t).strip()
                                for t in (raw_step_mcp.get("allowed_tools") or ())
                                if str(t).strip()
                            ),
                            max_rows=int(raw_step_mcp.get("max_rows") or 500),
                            expires_at=expires_at_raw,
                            session_id=f"wf:{run_id}:{step['id']}",
                            agent_id=str(step["agent_id"]),
                        )
                    elif step_id_str in required_mcp_steps:
                        raise ServiceError(
                            "Step requires fresh MCP authorization before tool execution",
                            status=403,
                            code="reauthorization_required",
                        )
                    extra_step_tools: list[str] = []
                    if doc_context is not None:
                        extra_step_tools.append(PROJECT_DOC_TOOLSET)
                    if step_mcp_scope is not None:
                        extra_step_tools.append(WORKFLOW_MCP_TOOLSET)
                    target_session = str(run_ctx.get("target_session_date") or "").strip()
                    if target_session:
                        step_record["session_date"] = target_session
                    if step.get("branch_key"):
                        step_record["branch_key"] = str(step["branch_key"])
                    if target_session and step_mcp_scope is not None:
                        prompt += f"\n\nTarget market trading session date: {target_session}"
                    step_request, step_gate = request_for(
                        step,
                        prompt,
                        extra_allowed_tools=extra_step_tools or None,
                        scoped_mcp_tools=step_mcp_scope.allowed_hermes_tool_names()
                        if step_mcp_scope is not None
                        else None,
                    )
                    if doc_context is not None:
                        step_request["_project_document_context"] = doc_context
                        step_request["_project_document_session_id"] = doc_context.session_id
                        existing_toolsets = list(step_request.get("toolsets") or [])
                        if PROJECT_DOC_TOOLSET not in existing_toolsets:
                            existing_toolsets.append(PROJECT_DOC_TOOLSET)
                        step_request["toolsets"] = existing_toolsets
                    if step_mcp_scope is not None:
                        step_request["_workflow_mcp_scope"] = step_mcp_scope
                        existing_toolsets = list(step_request.get("toolsets") or [])
                        if WORKFLOW_MCP_TOOLSET not in existing_toolsets:
                            existing_toolsets.append(WORKFLOW_MCP_TOOLSET)
                        step_request["toolsets"] = existing_toolsets
                    accessed_doc_refs: list[dict[str, str]] = []
                    sticky_auth_failure: dict[str, Any] | None = None
                    raw_step_timeout = step.get("timeout_seconds")
                    step_timeout = float(raw_step_timeout) if raw_step_timeout else None

                    async def _invoke_step_worker() -> Any:
                        nonlocal accessed_doc_refs, sticky_auth_failure
                        if doc_context is not None and self.r3_adapter is not None:
                            with self.r3_adapter.bind_step_tools(doc_context):
                                out = await chat(
                                    str(step["agent_id"]),
                                    step_request,
                                )
                                accessed_doc_refs = project_doc_accessed_references(
                                    doc_context.session_id
                                )
                                sticky_auth_failure = project_doc_authorization_failure(
                                    doc_context.session_id
                                )
                                return out
                        return await chat(
                            str(step["agent_id"]),
                            step_request,
                        )

                    mcp_cm = (
                        bind_workflow_mcp_run(
                            step_mcp_scope,
                            session_id=step_mcp_scope.session_id,
                            register_with_engine=False,
                        )
                        if step_mcp_scope is not None
                        else nullcontext()
                    )
                    with (
                        bind_invocation_gate(step_gate if step_gate.policy_active else None),
                        mcp_cm as mcp_collector,
                    ):
                        if step_timeout is not None and step_timeout > 0:
                            try:
                                result = await asyncio.wait_for(
                                    _invoke_step_worker(), timeout=step_timeout
                                )
                            except TimeoutError as error:
                                raise ServiceError(
                                    f"Step {step['id']} exceeded timeout ({int(step_timeout)}s)",
                                    status=504,
                                    code="step_timeout",
                                ) from error
                        else:
                            result = await _invoke_step_worker()
                    step_evidence = list(result.get("evidence_records") or [])
                    if not step_evidence and mcp_collector is not None:
                        step_evidence = mcp_collector.evidence_records()
                    if step_mcp_scope is not None and not step_evidence:
                        raise ServiceError(
                            f"Step {step['id']} exited without recording required MCP evidence",
                            status=422,
                            code="missing_mcp_evidence",
                        )
                    if step_evidence:
                        all_ev = run_ctx.setdefault("_evidence_records", [])
                        all_ev.extend(step_evidence)
                        step_record["evidence_refs"] = [
                            {
                                "evidence_id": ev.get("evidence_id"),
                                "tool_name": ev.get("tool_name"),
                                "row_count": ev.get("row_count"),
                                "truncated": bool(ev.get("truncated", False)),
                                "payload_sha256": ev.get("payload_sha256"),
                            }
                            for ev in step_evidence
                        ]
                    _collect_stage_invocations(step_gate, result, str(step["id"]))
                    await self._verify_step_citations(
                        record,
                        step,
                        run_ctx,
                        result,
                        doc_context=doc_context,
                        accessed_refs=accessed_doc_refs,
                        sticky_failure=sticky_auth_failure,
                    )
                    artifact = result.get("artifact_ref") if room_turn else None
                    summary = str(result.get("response") or "")
                    if communication_level >= 3 and step["needs"]:
                        feedback = []
                        for dependency in step["needs"]:
                            parent = workflow_by_id[str(dependency)]
                            parent_doc_ctx = None
                            if doc_context is not None:
                                parent_doc_ctx = self._build_step_document_context(
                                    record, parent, run_ctx
                                )
                                await self._verify_step_document_access(
                                    record, parent, run_ctx, doc_context=parent_doc_ctx
                                )
                            feedback_prompt = (
                                f"You are the upstream {parent['role']} agent in a team dialogue. "
                                f"Review the downstream {step['role']} draft against your findings "
                                "and return concise, actionable corrections only.\n\n"
                                f"Your result:\n{completed[dependency].get('summary', '')}\n\n"
                                f"Downstream draft:\n{summary}"
                            )
                            parent_lock = agent_locks.setdefault(
                                str(parent["agent_id"]), asyncio.Lock()
                            )
                            try:
                                parent_req, parent_gate = review_request(parent, feedback_prompt)
                                with bind_invocation_gate(
                                    parent_gate if (is_test_run or require_result_review) else None
                                ):
                                    if str(parent["agent_id"]) == str(step["agent_id"]):
                                        response = await chat(
                                            str(parent["agent_id"]),
                                            parent_req,
                                        )
                                    else:
                                        async with parent_lock:
                                            response = await chat(
                                                str(parent["agent_id"]),
                                                parent_req,
                                            )
                                _collect_stage_invocations(parent_gate, response, str(parent["id"]))
                            except EXPECTED_ERRORS:
                                continue
                            if parent_doc_ctx is not None:
                                await self._verify_step_citations(
                                    record,
                                    parent,
                                    run_ctx,
                                    response,
                                    doc_context=parent_doc_ctx,
                                )
                            text = str(response.get("response") or "").strip()
                            if text:
                                feedback.append(f"[{dependency}] {text}")
                        if feedback:
                            if doc_context is not None:
                                await self._verify_step_document_access(
                                    record, step, run_ctx, doc_context=doc_context
                                )
                            revision_prompt = (
                                f"Role: {step['role']}\n"
                                "Revise your draft using the upstream agents' feedback. "
                                "This is a review-only pass: do not repeat file, workspace, "
                                "network, or other external side effects. Return only the "
                                "improved final summary.\n\n"
                                f"Task: {step['task']}\n\nDraft:\n{summary}\n\n"
                                "Team feedback:\n" + "\n\n".join(feedback)
                            )
                            rev_req, rev_gate = review_request(step, revision_prompt)
                            with bind_invocation_gate(
                                rev_gate if (is_test_run or require_result_review) else None
                            ):
                                result = await chat(
                                    str(step["agent_id"]),
                                    rev_req,
                                )
                            _collect_stage_invocations(rev_gate, result, str(step["id"]))
                            if rev_gate.invocations:
                                existing_step_inv_ids = {
                                    str(item.get("id") or "")
                                    for item in step_gate.invocations
                                    if isinstance(item, Mapping)
                                }
                                for inv in rev_gate.invocations:
                                    inv_id = str(inv.get("id") or "").strip()
                                    if inv_id and inv_id in existing_step_inv_ids:
                                        continue
                                    if inv_id:
                                        existing_step_inv_ids.add(inv_id)
                                    step_gate.invocations.append(dict(inv))
                            summary = str(result.get("response") or summary)
                            if doc_context is not None:
                                await self._verify_step_citations(
                                    record,
                                    step,
                                    run_ctx,
                                    result,
                                    doc_context=doc_context,
                                )
                    await append_scratchpad(step, summary)
                    step_record["summary"] = self._cap(summary)
                    step_record["summary_chars"] = len(summary)
                    if artifact:
                        step_record["artifact_ref"] = artifact
                    if result.get("conversation_id"):
                        step_record["conversation_id"] = str(result["conversation_id"])
                    step_record["status"] = "completed"
                    step_record["ended_at"] = iso()
                    await self._persist(record)
                    tools_used = extract_tools_used(
                        result,
                        step_id=str(step["id"]),
                        recorded_invocations=step_gate.invocations,
                        is_test_run=is_test_run,
                    )
                    self._emit_run_event(
                        record,
                        event_type="run.step.completed",
                        status="completed",
                        step_id=str(step["id"]),
                        tools_used=tools_used,
                        metadata={
                            "evidence_refs": list(step_record.get("evidence_refs") or []),
                            "session_date": step_record.get("session_date"),
                            "actual_model": step.get("model"),
                            "agent_snapshot_id": run_ctx.get("agent_snapshot_id"),
                            "parent_attempt_id": run_ctx.get("parent_attempt_id"),
                            "outcome": "completed",
                        },
                    )
                    return {
                        "id": step["id"],
                        "agent_id": step["agent_id"],
                        "role": step["role"],
                        "needs": list(step["needs"]),
                        "status": "completed",
                        "summary": summary,
                        "branch_key": step_record.get("branch_key"),
                        "session_date": step_record.get("session_date"),
                        "evidence_refs": list(step_record.get("evidence_refs") or []),
                    }
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    code = str(getattr(error, "code", "worker_failed"))
                    step_record["status"] = "failed"
                    step_record["error"] = code
                    step_record["ended_at"] = iso()
                    await self._persist(record)
                    self._emit_run_event(
                        record,
                        event_type="run.step.failed",
                        status="failed",
                        step_id=str(step["id"]),
                        error_code=code,
                    )
                    return {
                        "id": step["id"],
                        "agent_id": step["agent_id"],
                        "role": step["role"],
                        "needs": list(step["needs"]),
                        "status": "failed",
                        "error": code,
                    }

        if record.get("mode") == "test" and record.get("phase") != "running_steps":
            record["phase"] = "running_steps"
            await self._persist(record)

        pending = {str(step["id"]): step for step in workflow}
        completed: dict[str, dict[str, Any]] = {}
        preserved_steps = run_ctx.get("_preserved_steps")
        if isinstance(preserved_steps, Mapping):
            for pid, prev_step in preserved_steps.items():
                if pid not in pending or not isinstance(prev_step, Mapping):
                    continue
                step_record = steps_by_id[pid]
                now_ts = iso()
                prev_summary = str(prev_step.get("summary") or "")
                prev_evidence = list(prev_step.get("evidence_refs") or [])
                step_record["status"] = "completed"
                step_record["summary"] = self._cap(prev_summary)
                step_record["summary_chars"] = len(prev_summary)
                if prev_step.get("branch_key"):
                    step_record["branch_key"] = prev_step["branch_key"]
                step_record["session_date"] = prev_step.get("session_date")
                step_record["evidence_refs"] = prev_evidence
                step_record["reused_from_attempt"] = prev_step.get("reused_from_attempt")
                step_record["started_at"] = now_ts
                step_record["ended_at"] = now_ts
                if isinstance(prev_step.get("_evidence_records"), list):
                    run_ctx.setdefault("_evidence_records", []).extend(
                        prev_step["_evidence_records"]
                    )
                await self._persist(record)
                self._emit_run_event(
                    record,
                    event_type="run.step.completed",
                    status="completed",
                    step_id=pid,
                    metadata={
                        "evidence_refs": prev_evidence,
                        "session_date": prev_step.get("session_date"),
                        "agent_snapshot_id": run_ctx.get("agent_snapshot_id"),
                        "parent_attempt_id": run_ctx.get("parent_attempt_id"),
                        "outcome": "reused",
                    },
                )
                completed[pid] = {
                    "id": pid,
                    "agent_id": pending[pid]["agent_id"],
                    "role": pending[pid]["role"],
                    "needs": list(pending[pid]["needs"]),
                    "status": "completed",
                    "summary": prev_summary,
                    "branch_key": prev_step.get("branch_key"),
                    "session_date": prev_step.get("session_date"),
                    "evidence_refs": prev_evidence,
                    "reused_from_attempt": prev_step.get("reused_from_attempt"),
                }
                pending.pop(pid, None)
        while pending:
            ready = [
                step
                for step in pending.values()
                if all(need in completed for need in step["needs"])
            ]
            if not ready:
                raise ServiceError("workflow contains a dependency cycle", code="workflow_cycle")
            batch = await asyncio.gather(*(run_step(step, completed) for step in ready))
            for result in batch:
                completed[result["id"]] = result
                pending.pop(result["id"], None)

        results = [completed[str(step["id"])] for step in workflow]
        if any(item["status"] != "completed" for item in results):
            failure = next(
                (item.get("error") for item in results if item["status"] != "completed"), None
            )
            code = failure if room_turn and failure else "worker_failed"
            raise ServiceError("Team workflow has failed stages", status=502, code=code)
        artifact_guidance = (
            "\n\nWorkers ran on separate member machines. Their files are not available "
            "in this workspace. Use the reported findings and clearly identify unverified artifacts."
            if getattr(self.platform, "distributed_workers", False)
            and not (room_turn and room_turn.get("workspace") is True)
            else "\n\nBefore making exact claims about shared artifacts, re-read their current "
            "contents with the configured read tools; do not infer final state only from stage summaries."
        )
        if record.get("mode") == "test":
            record["phase"] = "synthesizing"
            await self._persist(record)
        grants = run_ctx.get("step_mcp_grants") or {}
        briefing = run_ctx.get("market_briefing_required") or is_market_briefing(grants)
        synth_target_session = str(run_ctx.get("target_session_date") or "").strip()
        objective = str(record.get("task") or "").strip()
        objective_guidance = (
            f"\n\nOriginal request:\n{objective}\n\n"
            "Deliver the result in the form the original request asks for. If it asks for a file "
            "(for example Word, Excel, PowerPoint or PDF) and no worker has already produced it, "
            "create that file in your workspace with your tools, check that it opens, and state "
            "its file name. If you cannot create it, say so plainly; never mention a file that "
            "does not exist."
            if objective
            else ""
        )
        synthesis = (
            record["synthesis_instruction"]
            + (
                f"\n\nTarget market trading session date: {synth_target_session}"
                if synth_target_session
                else ""
            )
            + (
                "\nReturn only a JSON object, no markdown. Use vnindex with value, prior, "
                "change_pct, total_val and foreign_tickers with three objects containing "
                "symbol, buy_val, sell_val, net_val. Include total_foreign_net for those "
                "three symbols. Use decimal points without thousands separators. "
                "Use null for missing values. Runtime attaches MCP evidence separately."
                if briefing
                else ""
            )
            + objective_guidance
            + artifact_guidance
            + (
                "\n\nSource citation requirement: preserve and clearly list all data sources "
                "(web URLs, MCP tools/queries, APIs, and files) used by the worker stages so "
                "organization reviewers can verify every figure and claim."
                if record.get("mode") == "test" and not briefing
                else ""
            )
            + "\n\n"
            + "\n\n".join(
                f"[{item['id']}] {item['role']}: {item.get('summary') or item.get('error', 'worker_failed')}"
                for item in results
            )
        )
        try:
            synthesis_request: dict[str, Any] = {"message": synthesis}
            if bind_stage:
                synthesis_request["_room_stage"] = "synthesis"
            if team.get("synthesis_model"):
                synthesis_request["model"] = team["synthesis_model"]
            synthesis_agent = str(team.get("synthesis_agent_id") or team["orchestrator_id"])
            synthesis_skills = team.get("synthesis_skills")
            if synthesis_skills is None:
                synthesis_skills = self._enabled_agent_skills(synthesis_agent)
            if synthesis_skills:
                synthesis_request["skills"] = list(synthesis_skills)
            synthesis_step = {"id": "synthesis", "agent_id": synthesis_agent}
            synth_doc_ctx = self._build_step_document_context(record, synthesis_step, run_ctx)
            synth_gate = build_invocation_gate(
                run_id=run_id,
                step_id="__synthesis__",
                configured_tools=list(team.get("synthesis_allowed_tools") or []),
                is_test_run=is_test_run,
                require_result_review=require_result_review,
                extra_allowed_tools=[PROJECT_DOC_TOOLSET] if synth_doc_ctx is not None else None,
            )
            if is_test_run or require_result_review:
                synthesis_request["toolsets"] = list(synth_gate.allowed_toolsets)
                synthesis_request["_deny_all_tools"] = synth_gate.deny_all
                synthesis_request["_workflow_invocation_gate"] = synth_gate
            elif team.get("synthesis_allowed_tools"):
                synthesis_request["toolsets"] = list(synth_gate.allowed_toolsets)
            if has_project_document_scope(run_ctx):
                await self._verify_step_document_access(
                    record, synthesis_step, run_ctx, doc_context=synth_doc_ctx
                )
            if synth_doc_ctx is not None:
                synthesis_request["_project_document_context"] = synth_doc_ctx
                synthesis_request["_project_document_session_id"] = synth_doc_ctx.session_id
                existing_synth_toolsets = list(synthesis_request.get("toolsets") or [])
                if PROJECT_DOC_TOOLSET not in existing_synth_toolsets:
                    existing_synth_toolsets.append(PROJECT_DOC_TOOLSET)
                synthesis_request["toolsets"] = existing_synth_toolsets
            synth_accessed_refs: list[dict[str, str]] = []
            synth_sticky_failure: dict[str, Any] | None = None
            with bind_invocation_gate(
                synth_gate if (is_test_run or require_result_review) else None
            ):
                if synth_doc_ctx is not None and self.r3_adapter is not None:
                    with self.r3_adapter.bind_step_tools(synth_doc_ctx):
                        final = await chat(
                            synthesis_agent,
                            synthesis_request,
                        )
                        synth_accessed_refs = project_doc_accessed_references(
                            synth_doc_ctx.session_id
                        )
                        synth_sticky_failure = project_doc_authorization_failure(
                            synth_doc_ctx.session_id
                        )
                else:
                    final = await chat(
                        synthesis_agent,
                        synthesis_request,
                    )
            _collect_stage_invocations(synth_gate, final, "__synthesis__")
            if synth_doc_ctx is not None:
                await self._verify_step_citations(
                    record,
                    synthesis_step,
                    run_ctx,
                    final,
                    doc_context=synth_doc_ctx,
                    accessed_refs=synth_accessed_refs,
                    sticky_failure=synth_sticky_failure,
                )
            if final.get("conversation_id"):
                record["synthesis_conversation_id"] = str(final["conversation_id"])
            if room_turn and final.get("artifact_ref"):
                record["room_reply"] = {
                    "agent_id": synthesis_agent,
                    "text": self._cap(str(final.get("response") or "")),
                    "artifact_ref": final["artifact_ref"],
                }
        except asyncio.CancelledError:
            raise
        except EXPECTED_ERRORS as error:
            raise ServiceError(
                "team synthesis failed",
                status=502,
                code=error.code if room_turn else "synthesis_failed",
            ) from error
        output = str(final.get("response") or "")
        if briefing:
            record["briefing_validation"] = validate_briefing_output(
                output, run_ctx.get("_evidence_records") or [], grants, synth_target_session
            )
        return output

    # ---- R2 unified execution events, retry, and delivery gating --------

    def _prepare_execution_context(
        self,
        team: Mapping[str, Any],
        body: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
        *,
        is_test_run: bool,
        trusted_context: Any = None,
        trusted_internal: bool = False,
    ) -> dict[str, Any]:
        raw_ctx = body.get("execution_context") if isinstance(body, Mapping) else None
        is_trusted = trusted_internal or self._is_trusted_control(trusted_context)
        if raw_ctx is not None and not is_trusted:
            raise ServiceError(
                "Untrusted execution context override is forbidden",
                status=403,
                code="untrusted_execution_context",
            )
        ctx = normalize_execution_context(
            raw_ctx,
            default_team_id=str(team["id"]),
            default_run_kind="test" if is_test_run else "manual",
            default_trigger="test" if is_test_run else "manual",
        )
        if self._is_trusted_control(trusted_context):
            trusted_org = self._trusted_control_org(trusted_context)
            ctx_org = str(ctx.get("org_id") or "").strip()
            if ctx_org and ctx_org != trusted_org:
                raise ServiceError(
                    "Organization does not match trusted Control identity",
                    status=403,
                    code="organization_mismatch",
                )
            ctx["org_id"] = trusted_org
            is_scheduled = (
                ctx.get("run_kind") in {"schedule", "scheduled"}
                or ctx.get("trigger") == "schedule"
                or ctx.get("execution_kind") == "workflow_run_schedule"
            )
            if not is_scheduled:
                if not ctx.get("actor_id"):
                    ctx["actor_id"] = str(trusted_context.subject).strip()
                if not ctx.get("delegator_user_id") and ctx.get("actor_id"):
                    ctx["delegator_user_id"] = ctx["actor_id"]
        if is_test_run:
            ctx["run_kind"] = "test"
            ctx["trigger"] = "test"
        if not ctx.get("workflow_name") and team.get("name"):
            ctx["workflow_name"] = str(team["name"])
        if team.get("result_review") and (
            not isinstance(raw_ctx, Mapping) or "result_review" not in raw_ctx
        ):
            ctx["result_review"] = str(team["result_review"])
        require_review = validate_workflow_gating_support(
            workflow,
            result_review=ctx.get("result_review"),
            org_result_review_required=bool(ctx.get("org_result_review_required", False)),
            external_actions=ctx.get("external_actions"),
        )
        ctx["_require_result_review"] = require_review
        ctx["_has_external_actions"] = workflow_has_external_actions(
            workflow, external_actions=ctx.get("external_actions")
        )
        ctx["_blocked_actions"] = []
        if trusted_internal and isinstance(raw_ctx, Mapping):
            if raw_ctx.get("market_briefing_required"):
                ctx["market_briefing_required"] = True
            if isinstance(raw_ctx.get("_preserved_steps"), Mapping):
                ctx["_preserved_steps"] = dict(raw_ctx["_preserved_steps"])
            if isinstance(raw_ctx.get("_retry_step_ids"), list):
                ctx["_retry_step_ids"] = list(raw_ctx["_retry_step_ids"])
        return ctx

    def restore_queued_execution_policy(
        self,
        record: Mapping[str, Any],
        team: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
        persisted_context: Mapping[str, Any] | None = None,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Restore trusted review/execution policy on queued run recovery; fail closed if missing."""
        run_id = str(record["id"])
        existing = self._run_contexts.get(run_id)
        if (
            not force_refresh
            and isinstance(existing, dict)
            and "_require_result_review" in existing
        ):
            return existing

        source_ctx: Mapping[str, Any] | None = (
            persisted_context if isinstance(persisted_context, Mapping) else None
        )
        persisted_state = self.execution_events.get_run_state(run_id)
        if source_ctx is None and isinstance(persisted_state, Mapping):
            source_ctx = persisted_state

        if source_ctx is None:
            raise ServiceError(
                "Trusted execution review policy is missing for queued run recovery",
                status=422,
                code="review_policy_missing",
            )

        raw_review = source_ctx.get("result_review")
        has_org_flag = "org_result_review_required" in source_ctx
        if not isinstance(raw_review, str) or not raw_review.strip() or not has_org_flag:
            raise ServiceError(
                "Trusted execution review policy is incomplete for queued run recovery",
                status=422,
                code="review_policy_missing",
            )

        restored = dict(source_ctx)
        restored.pop("read_grant", None)
        prior_org_required = bool(
            isinstance(existing, Mapping) and existing.get("org_result_review_required", False)
        )
        prior_require_review = bool(
            isinstance(existing, Mapping) and existing.get("_require_result_review", False)
        )
        org_required = bool(restored.get("org_result_review_required", False) or prior_org_required)
        restored["org_result_review_required"] = org_required
        external_actions = (
            list(restored.get("external_actions") or [])
            if isinstance(restored.get("external_actions"), list)
            else []
        )
        require_review = validate_workflow_gating_support(
            workflow,
            result_review=raw_review,
            org_result_review_required=org_required,
            external_actions=external_actions,
        )
        intent = (
            persisted_state.get("completion_review_intent")
            if isinstance(persisted_state, Mapping)
            and isinstance(persisted_state.get("completion_review_intent"), Mapping)
            else None
        )
        # Never weaken a persisted review requirement during queued recovery.
        restored["_require_result_review"] = bool(
            require_review
            or prior_require_review
            or restored.get("_require_result_review", False)
            or (isinstance(intent, Mapping) and intent.get("require_result_review", False))
        )
        restored["_has_external_actions"] = bool(
            workflow_has_external_actions(workflow, external_actions=external_actions)
            or restored.get("_has_external_actions", False)
        )
        restored_blocked = [
            dict(item)
            for item in (restored.get("_blocked_actions") or [])
            if isinstance(item, Mapping)
        ]
        seen_ids = {str(item.get("action_id") or "") for item in restored_blocked}
        for candidate_list in (
            persisted_state.get("pending_actions")
            if isinstance(persisted_state, Mapping)
            else None,
            restored.get("pending_actions"),
        ):
            if not isinstance(candidate_list, list):
                continue
            for item in candidate_list:
                if not isinstance(item, Mapping):
                    continue
                aid = str(item.get("action_id") or "")
                if aid and aid in seen_ids:
                    continue
                restored_blocked.append(dict(item))
                if aid:
                    seen_ids.add(aid)
        restored["_blocked_actions"] = restored_blocked
        self._run_contexts[run_id] = restored
        return restored

    def _attach_execution_metadata(
        self,
        record: dict[str, Any],
        state: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(state, Mapping):
            return record
        run_kind = canonical_run_kind(state.get("run_kind"), trigger=state.get("trigger"))
        trigger = str(state.get("trigger") or run_kind or "manual")
        is_scheduled = (
            run_kind == "schedule" or state.get("execution_kind") == "workflow_run_schedule"
        )
        actor_kind = str(state.get("actor_kind") or "").strip().casefold()
        if actor_kind not in {"user", "schedule"}:
            actor_kind = "schedule" if is_scheduled else "user"
        actor_id = (
            None
            if actor_kind == "schedule"
            else (state.get("actor_id") or state.get("actor_user_id"))
        )
        delegator_id = (
            state.get("delegator_user_id")
            if is_scheduled
            else (state.get("delegator_user_id") or actor_id)
        )
        record["trigger"] = trigger
        record["run_kind"] = run_kind
        record["actor_id"] = actor_id
        record["actor_kind"] = actor_kind
        record["delegator_user_id"] = delegator_id
        record["execution_team_id"] = state.get("team_id")
        record["project_id"] = state.get("project_id")
        record["project_task_id"] = state.get("project_task_id")
        for key in ("schedule_id", "execution_kind"):
            if state.get(key):
                record[key] = state[key]
        if state.get("delivery_status") and state["delivery_status"] != "not_required":
            record["delivery_status"] = state["delivery_status"]
        if state.get("parent_run_id"):
            record["parent_run_id"] = state.get("parent_run_id")
        if state.get("attempt"):
            record["attempt"] = int(state.get("attempt") or 1)
        if state.get("accounting_context"):
            record["accounting_context"] = state.get("accounting_context")
        return record

    def _hydrate_execution_metadata(self, record: dict[str, Any]) -> dict[str, Any]:
        run_id = str(record.get("id") or "").strip()
        if not run_id:
            return record
        if record.get("execution_team_id") or record.get("trigger"):
            return record
        state = self.execution_events.get_run_state(run_id)
        if state is None:
            return record
        enriched = dict(record)
        return self._attach_execution_metadata(enriched, state)

    def _init_run_tracking(
        self,
        record: Mapping[str, Any],
        team: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
        exec_ctx: dict[str, Any],
    ) -> None:
        run_id = str(record["id"])
        if is_market_briefing(exec_ctx.get("step_mcp_grants") or {}):
            exec_ctx["market_briefing_required"] = True
        if exec_ctx.get("market_briefing_required") and not exec_ctx.get("target_session_date"):
            exec_ctx["target_session_date"] = (
                VietnamTradingCalendar().latest_closed_trading_session().isoformat()
            )
        self._run_contexts[run_id] = exec_ctx
        self.execution_events.register_run(
            run_id=run_id,
            team_id=str(team["id"]),
            context=exec_ctx,
            workflow_steps=workflow,
            status=str(record.get("status") or "pending"),
            created_at=str(record.get("created_at") or iso()),
        )
        event_type = (
            "run.retry_started"
            if exec_ctx.get("trigger") == "retry" or int(exec_ctx.get("attempt") or 1) > 1
            else "run.created"
        )
        self.execution_events.emit_event(
            run_id=run_id,
            source="team_run",
            event_type=event_type,
            status=str(record.get("status") or "pending"),
            revision=int(record.get("revision") or 0),
        )

    def _emit_run_event(
        self,
        record: Mapping[str, Any],
        *,
        event_type: str,
        status: str,
        step_id: str | None = None,
        error_code: str | None = None,
        tools_used: list[dict[str, Any]] | None = None,
        delivery_status: str | None = None,
        content_digest: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        run_id = str(record["id"])
        timestamps = {
            "created_at": record.get("created_at"),
            "started_at": record.get("started_at"),
            "completed_at": record.get("completed_at"),
        }
        norm_status = str(status or "").strip().casefold()
        if norm_status in {"cancelled", "canceled"} and record.get("ended_at"):
            timestamps["canceled_at"] = record.get("ended_at")
        elif norm_status == "failed" and record.get("ended_at"):
            timestamps["failed_at"] = record.get("ended_at")
        meta = dict(metadata or {})
        meta.setdefault("root_run_id", str(record.get("parent_run_id") or run_id))
        if record.get("briefing_validation") is not None:
            meta.setdefault("briefing_validation", record.get("briefing_validation"))
        self.execution_events.emit_event(
            run_id=run_id,
            source="team_run",
            event_type=event_type,
            status=status,
            revision=int(record.get("revision") or 0),
            step_id=step_id,
            error_code=error_code,
            tools_used=tools_used,
            delivery_status=delivery_status,
            content_digest=content_digest,
            timestamps=timestamps,
            metadata=meta,
        )

    def _build_step_document_context(
        self,
        record: Mapping[str, Any],
        step: Mapping[str, Any],
        run_ctx: Mapping[str, Any],
    ) -> Any:
        if not has_project_document_scope(run_ctx):
            return None
        if self.r3_adapter is None:
            if self.document_access_verifier is not None:
                return None
            raise ServiceError(
                "Project document verification adapter is unavailable",
                status=503,
                code="document_access_verification_failed",
            )
        if (
            self.document_access_verifier is not None
            and not str(
                run_ctx.get("project_id")
                or (
                    run_ctx.get("document_access_context").get("project_id")
                    if isinstance(run_ctx.get("document_access_context"), Mapping)
                    else ""
                )
                or ""
            ).strip()
        ):
            # Legacy test/hook passed custom document_access_verifier with minimal doc_ctx.
            return None
        return self.r3_adapter.build_context(
            run_ctx,
            run_id=str(record["id"]),
            step_id=str(step["id"]),
            agent_id=str(step.get("agent_id") or ""),
            attempt=int(run_ctx.get("attempt") or 1),
        )

    def _collect_run_document_references(
        self,
        record: Mapping[str, Any],
        run_ctx: Mapping[str, Any],
        *,
        extra_refs: Any = (),
    ) -> list[dict[str, str]]:
        raw_refs: list[Any] = []
        if isinstance(run_ctx.get("document_references"), list):
            raw_refs.extend(run_ctx["document_references"])
        state = self.execution_repository.get_run_state(str(record["id"]))
        if isinstance(state, Mapping):
            for key in ("document_references", "verified_citations"):
                items = state.get(key)
                if isinstance(items, list):
                    raw_refs.extend(items)
        if isinstance(extra_refs, list):
            raw_refs.extend(extra_refs)
        refs = extract_document_references(raw_refs)
        return [{"file_id": ref.file_id, "version_id": ref.version_id} for ref in refs]

    async def _verify_step_document_access(
        self,
        record: Mapping[str, Any],
        step: Mapping[str, Any],
        run_ctx: Mapping[str, Any],
        *,
        doc_context: Any = None,
    ) -> None:
        if not has_project_document_scope(run_ctx):
            return
        verifier = self.document_access_verifier
        if verifier is None and self.r3_adapter is not None:
            verifier = self.r3_adapter.verify_step_access
        if verifier is None:
            raise ServiceError(
                "Document access verification is unavailable",
                status=503,
                code="document_access_verification_failed",
            )
        accumulated_refs = self._collect_run_document_references(record, run_ctx)
        payload = {
            "run_id": str(record["id"]),
            "step_id": str(step["id"]),
            "agent_id": str(step.get("agent_id") or ""),
            "org_id": run_ctx.get("org_id"),
            "workflow_id": run_ctx.get("workflow_id"),
            "attempt": int(run_ctx.get("attempt") or 1),
            "document_access_context": run_ctx.get("document_access_context"),
            "document_references": accumulated_refs,
            "run_context": run_ctx,
            "project_document_context": doc_context,
        }
        result = verifier(payload)
        allowed = await result if inspect.isawaitable(result) else result
        if not allowed:
            raise ServiceError(
                "Document access denied for workflow step",
                status=403,
                code="document_access_denied",
            )

    @staticmethod
    def _validate_strict_result_references(raw_refs: Any) -> list[Any]:
        from pydantic import ValidationError

        from ..models.project_documents import DocumentReference

        if raw_refs is None:
            return []
        if not isinstance(raw_refs, list):
            raise ServiceError(
                "Malformed document references in worker result",
                status=403,
                code="document_access_verification_failed",
            )
        validated: list[DocumentReference] = []
        for item in raw_refs:
            if isinstance(item, DocumentReference):
                validated.append(item)
                continue
            if not isinstance(item, Mapping):
                raise ServiceError(
                    "Malformed document reference entry in worker result",
                    status=403,
                    code="document_access_verification_failed",
                )
            file_id = item.get("file_id") if "file_id" in item else item.get("document_id")
            version_id = item.get("version_id")
            if not isinstance(file_id, str) or not isinstance(version_id, str):
                raise ServiceError(
                    "Malformed document reference identifier in worker result",
                    status=403,
                    code="document_access_verification_failed",
                )
            try:
                validated.append(DocumentReference(file_id=file_id, version_id=version_id))
            except ValidationError as error:
                raise ServiceError(
                    "Invalid document reference identifier in worker result",
                    status=403,
                    code="document_access_verification_failed",
                ) from error
        return validated

    async def _verify_step_citations(
        self,
        record: Mapping[str, Any],
        step: Mapping[str, Any],
        run_ctx: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        doc_context: Any = None,
        accessed_refs: list[dict[str, str]] | None = None,
        sticky_failure: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if doc_context is None or self.r3_adapter is None:
            return []
        raw_failure = (
            sticky_failure if sticky_failure is not None else result.get("authorization_failure")
        )
        if raw_failure is not None:
            if not isinstance(raw_failure, Mapping):
                raise ServiceError(
                    "Malformed authorization failure in worker result",
                    status=403,
                    code="document_access_verification_failed",
                )
            raise ServiceError(
                str(raw_failure.get("message") or "Project document verification failed"),
                status=503 if raw_failure.get("retryable") else 403,
                code=str(raw_failure.get("code") or "document_access_verification_failed"),
            )
        raw_refs: list[Any] = []
        raw_refs.extend(self._validate_strict_result_references(result.get("document_references")))
        raw_refs.extend(self._validate_strict_result_references(result.get("citations")))
        raw_refs.extend(self._validate_strict_result_references(accessed_refs))
        if isinstance(run_ctx.get("document_references"), list):
            raw_refs.extend(run_ctx["document_references"])
        refs = extract_document_references(raw_refs)
        if not refs:
            # Always reauthorize postflight even when no document references were emitted,
            # so mid-step revocation blocks acceptance or reuse of worker output.
            await self.r3_adapter.verify_reuse(doc_context, references=())
            return []
        verified = await self.r3_adapter.verify_citations(doc_context, references=refs)
        verified_keys = {(str(c.get("file_id")), str(c.get("version_id"))) for c in verified}
        exact_refs = [{"file_id": ref.file_id, "version_id": ref.version_id} for ref in refs]
        if isinstance(run_ctx, dict):
            existing_ctx_refs = extract_document_references(
                list(run_ctx.get("document_references") or []) + exact_refs
            )
            run_ctx["document_references"] = [
                {"file_id": ref.file_id, "version_id": ref.version_id} for ref in existing_ctx_refs
            ]
        state = self.execution_repository.get_run_state(str(record["id"]))
        if state is not None:
            steps_map = dict(state.get("steps") or {})
            step_entry = dict(steps_map.get(str(step["id"])) or {"id": str(step["id"])})
            step_entry["verified_citations"] = verified
            step_entry["document_references"] = exact_refs
            steps_map[str(step["id"])] = step_entry
            state["steps"] = steps_map
            existing_cites = list(state.get("verified_citations") or [])
            seen = {(str(c.get("file_id")), str(c.get("version_id"))) for c in existing_cites}
            for cite in verified:
                key = (str(cite.get("file_id")), str(cite.get("version_id")))
                if key not in seen:
                    existing_cites.append(cite)
                    seen.add(key)
            state["verified_citations"] = existing_cites
            existing_refs = list(state.get("document_references") or [])
            seen_refs = {(str(r.get("file_id")), str(r.get("version_id"))) for r in existing_refs}
            for ref in refs:
                if ref.dedupe_key not in seen_refs:
                    existing_refs.append({"file_id": ref.file_id, "version_id": ref.version_id})
                    seen_refs.add(ref.dedupe_key)
            state["document_references"] = existing_refs
            self.execution_repository.put_run_state(str(record["id"]), state)
        if not all(ref.dedupe_key in verified_keys for ref in refs):
            raise ServiceError(
                "Document access denied for cited reference",
                status=403,
                code="document_access_denied",
            )
        return verified

    def _collect_completion_actions(
        self,
        run_ctx: Mapping[str, Any],
        persisted_state: Mapping[str, Any] | None,
    ) -> list[dict[str, Any]]:
        all_actions: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        sources = (
            run_ctx.get("external_actions"),
            run_ctx.get("_blocked_actions"),
            persisted_state.get("pending_actions")
            if isinstance(persisted_state, Mapping)
            else None,
        )
        for source in sources:
            if not isinstance(source, list):
                continue
            for item in source:
                if not isinstance(item, Mapping):
                    continue
                aid = str(item.get("action_id") or "")
                if aid and aid in seen_ids:
                    continue
                all_actions.append(dict(item))
                if aid:
                    seen_ids.add(aid)
        return all_actions

    def _persist_completion_review_intent(
        self,
        record: Mapping[str, Any],
        *,
        output_text: str,
        is_test_run: bool,
    ) -> None:
        """Persist review intent and frozen blocked actions before terminal completion."""
        run_id = str(record["id"])
        run_ctx = self._run_contexts.get(run_id) or {}
        persisted_state = self.execution_repository.get_run_state(run_id)
        require_review = bool(run_ctx.get("_require_result_review", False))
        all_actions = (
            self._collect_completion_actions(run_ctx, persisted_state)
            if is_test_run or require_review
            else []
        )
        content_digest = compute_content_digest(output_text)

        if all_actions:
            persisted_state = self.delivery_gate.record_pending_delivery(
                run_id=run_id,
                workflow_id=run_ctx.get("workflow_id"),
                workflow_version=run_ctx.get("workflow_version"),
                output_text=output_text,
                actions=all_actions,
                is_test_run=is_test_run,
            )

        if isinstance(persisted_state, Mapping):
            updated = dict(persisted_state)
            updated["completion_review_intent"] = {
                "prepared": True,
                "require_result_review": require_review,
                "has_blocked_actions": bool(all_actions),
                "blocked_action_count": len(all_actions),
                "content_digest": content_digest,
                "is_test_run": bool(is_test_run),
            }
            self.execution_repository.put_run_state(run_id, updated)

    def _finalize_r2_outcome(
        self,
        record: Mapping[str, Any],
        *,
        output_text: str,
        is_test_run: bool,
    ) -> None:
        run_id = str(record["id"])
        run_ctx = self._run_contexts.get(run_id) or {}
        persisted_state = self.execution_repository.get_run_state(run_id)
        intent = (
            persisted_state.get("completion_review_intent")
            if isinstance(persisted_state, Mapping)
            and isinstance(persisted_state.get("completion_review_intent"), Mapping)
            else None
        )
        require_review = bool(
            run_ctx.get("_require_result_review", False)
            or (isinstance(intent, Mapping) and intent.get("require_result_review", False))
        )
        all_actions = self._collect_completion_actions(run_ctx, persisted_state)
        persisted_digest = (
            str(persisted_state.get("content_digest") or "").strip()
            if isinstance(persisted_state, Mapping)
            else ""
        )
        if not persisted_digest and isinstance(intent, Mapping):
            persisted_digest = str(intent.get("content_digest") or "").strip()
        content_digest = persisted_digest or compute_content_digest(output_text)
        expected_delivery_status = "dry_run" if is_test_run else "blocked"
        already_frozen = (
            isinstance(persisted_state, Mapping)
            and bool(persisted_state.get("pending_actions"))
            and str(persisted_state.get("delivery_status") or "").strip().lower()
            == expected_delivery_status
        )

        if is_test_run:
            if all_actions and not already_frozen:
                self.delivery_gate.record_pending_delivery(
                    run_id=run_id,
                    workflow_id=run_ctx.get("workflow_id"),
                    workflow_version=run_ctx.get("workflow_version"),
                    output_text=output_text,
                    actions=all_actions,
                    is_test_run=True,
                )
            self._emit_run_event(
                record,
                event_type="run.completed",
                status="completed",
                delivery_status="dry_run" if all_actions else "not_required",
                content_digest=content_digest,
            )
            return

        if require_review and all_actions:
            if not already_frozen:
                self.delivery_gate.record_pending_delivery(
                    run_id=run_id,
                    workflow_id=run_ctx.get("workflow_id"),
                    workflow_version=run_ctx.get("workflow_version"),
                    output_text=output_text,
                    actions=all_actions,
                    is_test_run=False,
                )
            self._emit_run_event(
                record,
                event_type="delivery.blocked",
                status="awaiting_review",
                delivery_status="blocked",
                content_digest=content_digest,
            )
            self._emit_run_event(
                record,
                event_type="run.awaiting_review",
                status="awaiting_review",
                delivery_status="blocked",
                content_digest=content_digest,
            )
            return

        self._emit_run_event(
            record,
            event_type="run.completed",
            status="completed",
            delivery_status="not_required",
            content_digest=content_digest,
        )

    @staticmethod
    def _state_runtime_team_id(state: Mapping[str, Any]) -> str:
        team_val = str(state.get("runtime_team_id") or "").strip()
        if not team_val:
            team_val = str(state.get("team_id") or "").strip()
        return team_val

    @staticmethod
    def _state_has_scheduled_identity(state: Mapping[str, Any]) -> bool:
        nested = state.get("document_access_context")
        nested_kind = (
            str(nested.get("execution_kind") or "").strip().lower()
            if isinstance(nested, Mapping)
            else ""
        )
        nested_sched = (
            str(nested.get("schedule_task_id") or nested.get("schedule_id") or "").strip()
            if isinstance(nested, Mapping)
            else ""
        )
        return (
            str(state.get("execution_kind") or "").strip().lower() == "workflow_run_schedule"
            or nested_kind == "workflow_run_schedule"
            or str(state.get("actor_kind") or "").strip().lower() in {"schedule", "scheduled"}
            or str(state.get("run_kind") or "").strip().lower() in {"schedule", "scheduled"}
            or str(state.get("trigger") or "").strip().lower() in {"schedule", "scheduled"}
            or bool(str(state.get("schedule_id") or state.get("schedule_task_id") or "").strip())
            or bool(nested_sched)
        )

    def get_execution_summary(
        self, team_id: str, run_id: str, *, trusted_context: Any = None
    ) -> dict[str, Any]:
        """Return durable R2 execution summary and frozen-team-scoped lineage state."""
        trusted = self._require_trusted_control(trusted_context)
        trusted_org = self._trusted_control_org(trusted)
        expected_team = str(team_id or "").strip()
        self.platform.get_team(expected_team)

        state = self.execution_events.get_run_state(run_id)
        if state is not None:
            state_org = str(state.get("organization_id") or state.get("org_id") or "").strip()
            if not state_org or trusted_org != state_org:
                raise ServiceError(
                    "Organization does not match trusted Control identity",
                    status=403,
                    code="organization_mismatch",
                )
            if self._state_runtime_team_id(state) != expected_team:
                raise ServiceError(
                    "workflow execution not found",
                    status=404,
                    code="run_not_found",
                )
            root_run_id = str(state.get("parent_run_id") or run_id).strip()
        else:
            # Pruned-root fallback: root run_state may be absent while durable lineage
            # children remain for this frozen team and organization.
            list_lineage_fn = getattr(self.execution_events, "list_lineage_run_states", None)
            raw_lineage_states = (
                list_lineage_fn(run_id) if callable(list_lineage_fn) else []
            ) or []
            matched_lineage_states: list[dict[str, Any]] = []
            for st in raw_lineage_states:
                if not isinstance(st, Mapping):
                    continue
                st_org = str(st.get("organization_id") or st.get("org_id") or "").strip()
                if st_org and st_org != trusted_org:
                    raise ServiceError(
                        "Organization does not match trusted Control identity",
                        status=403,
                        code="organization_mismatch",
                    )
                if st_org == trusted_org and self._state_runtime_team_id(st) == expected_team:
                    matched_lineage_states.append(dict(st))
            if not matched_lineage_states:
                raise ServiceError(
                    "workflow execution not found",
                    status=404,
                    code="run_not_found",
                )
            base_st = matched_lineage_states[-1]
            root_run_id = str(base_st.get("parent_run_id") or run_id).strip()
            state = dict(base_st)
            state["run_id"] = run_id
            state["parent_run_id"] = None if run_id == root_run_id else root_run_id
            state["attempt"] = (
                1
                if run_id == root_run_id
                else int(base_st.get("attempt_no") or base_st.get("attempt") or 1)
            )
            state["attempt_no"] = state["attempt"]

        # Build frozen-team-scoped durable lineage across all attempts for root_run_id.
        lineage_states_by_id: dict[str, Mapping[str, Any]] = {run_id: state}
        list_lineage_fn = getattr(self.execution_events, "list_lineage_run_states", None)
        if callable(list_lineage_fn):
            for st in list_lineage_fn(root_run_id) or []:
                if not isinstance(st, Mapping):
                    continue
                st_id = str(st.get("run_id") or "").strip()
                if not st_id:
                    continue
                st_org = str(st.get("organization_id") or st.get("org_id") or "").strip()
                if st_org != trusted_org or self._state_runtime_team_id(st) != expected_team:
                    continue
                lineage_states_by_id[st_id] = st

        lineage_records_by_id: dict[str, Mapping[str, Any]] = {}
        list_by_root_fn = getattr(self.repository, "list_team_runs_by_root", None)
        if callable(list_by_root_fn):
            for rec in list_by_root_fn(expected_team, root_run_id) or []:
                if not isinstance(rec, Mapping):
                    continue
                rec_id = str(rec.get("id") or "").strip()
                if not rec_id:
                    continue
                rec_state = lineage_states_by_id.get(rec_id) or self.execution_events.get_run_state(
                    rec_id
                )
                if isinstance(rec_state, Mapping):
                    rec_org = str(
                        rec_state.get("organization_id") or rec_state.get("org_id") or ""
                    ).strip()
                    if (
                        rec_org != trusted_org
                        or self._state_runtime_team_id(rec_state) != expected_team
                    ):
                        continue
                    lineage_states_by_id.setdefault(rec_id, rec_state)
                lineage_records_by_id[rec_id] = rec

        lineage_attempts_by_id: dict[str, dict[str, Any]] = {}
        get_lineage_fn = getattr(self.execution_events, "get_lineage", None)
        if callable(get_lineage_fn):
            lineage_doc = get_lineage_fn(root_run_id)
            if isinstance(lineage_doc, Mapping):
                for item in lineage_doc.get("attempts") or []:
                    if not isinstance(item, Mapping):
                        continue
                    att_rid = str(item.get("run_id") or "").strip()
                    if not att_rid:
                        continue
                    att_state = lineage_states_by_id.get(
                        att_rid
                    ) or self.execution_events.get_run_state(att_rid)
                    if isinstance(att_state, Mapping):
                        att_org = str(
                            att_state.get("organization_id") or att_state.get("org_id") or ""
                        ).strip()
                        if (
                            att_org != trusted_org
                            or self._state_runtime_team_id(att_state) != expected_team
                        ):
                            continue
                        lineage_states_by_id.setdefault(att_rid, att_state)
                    lineage_attempts_by_id[att_rid] = dict(item)

        for item in state.get("attempts") or []:
            if isinstance(item, Mapping):
                att_rid = str(item.get("run_id") or "").strip()
                if att_rid and att_rid not in lineage_attempts_by_id:
                    lineage_attempts_by_id[att_rid] = dict(item)

        terminal_statuses = TERMINAL_STATUSES | {"canceled"}
        all_ids = (
            set(lineage_states_by_id) | set(lineage_records_by_id) | set(lineage_attempts_by_id)
        )

        latest_run_id = run_id
        latest_attempt = max(1, int(state.get("attempt_no") or state.get("attempt") or 1))
        latest_status = str(state.get("status") or "").strip().lower()
        latest_delivery_status = str(state.get("delivery_status") or "").strip().lower()
        has_active_attempt = False
        lineage_scheduled = self._state_has_scheduled_identity(state)
        lineage_schedule_id = str(
            state.get("schedule_id") or state.get("schedule_task_id") or ""
        ).strip()
        lineage_delegator_id = str(state.get("delegator_user_id") or "").strip()
        lineage_project_id = str(state.get("project_id") or "").strip()
        lineage_task = ""
        merged_attempts: list[dict[str, Any]] = []

        for active_id, active_entry in list(self._active.items()):
            if active_entry.team_id != expected_team:
                continue
            active_ctx = (
                self._run_contexts.get(active_id)
                or self.execution_events.get_run_state(active_id)
                or {}
            )
            active_parent = str(active_ctx.get("parent_run_id") or "").strip()
            if active_id == root_run_id or active_parent == root_run_id:
                has_active_attempt = True

        for lid in all_ids:
            st = lineage_states_by_id.get(lid) or {}
            rec = lineage_records_by_id.get(lid) or {}
            att_entry = lineage_attempts_by_id.get(lid) or {}

            lid_attempt = max(
                1,
                int(
                    st.get("attempt_no")
                    or st.get("attempt")
                    or rec.get("attempt")
                    or att_entry.get("attempt_no")
                    or att_entry.get("attempt")
                    or 1
                ),
            )
            lid_status = (
                str(st.get("status") or rec.get("status") or att_entry.get("status") or "")
                .strip()
                .lower()
            )
            rec_status = str(rec.get("status") or "").strip().lower()
            if (lid_status and lid_status not in terminal_statuses) or (
                rec_status and rec_status not in terminal_statuses
            ):
                has_active_attempt = True

            lid_delivery = (
                str(st.get("delivery_status") or rec.get("delivery_status") or "").strip().lower()
            )

            if self._state_has_scheduled_identity(st):
                lineage_scheduled = True
            if not lineage_schedule_id:
                nested = st.get("document_access_context")
                lineage_schedule_id = str(
                    st.get("schedule_id")
                    or st.get("schedule_task_id")
                    or (
                        (nested.get("schedule_task_id") or nested.get("schedule_id"))
                        if isinstance(nested, Mapping)
                        else ""
                    )
                    or ""
                ).strip()
            if not lineage_delegator_id:
                lineage_delegator_id = str(st.get("delegator_user_id") or "").strip()
            if not lineage_project_id:
                lineage_project_id = str(st.get("project_id") or "").strip()
            if not lineage_task and rec.get("task"):
                lineage_task = str(rec.get("task") or "").strip()

            merged_attempts.append(
                {
                    **att_entry,
                    "attempt": lid_attempt,
                    "attempt_no": lid_attempt,
                    "attempt_id": st.get("attempt_id") or att_entry.get("attempt_id"),
                    "run_id": lid,
                    "status": lid_status or att_entry.get("status"),
                    "delivery_status": lid_delivery or att_entry.get("delivery_status"),
                    "error_code": st.get("error_code") or att_entry.get("error_code"),
                }
            )

            if lid_attempt > latest_attempt or (
                lid_attempt == latest_attempt and lid == latest_run_id
            ):
                latest_attempt = lid_attempt
                latest_run_id = lid
                if lid_status:
                    latest_status = lid_status
                if lid_delivery:
                    latest_delivery_status = lid_delivery
                if rec.get("task"):
                    lineage_task = str(rec.get("task") or "").strip()

        merged_attempts.sort(
            key=lambda item: (
                int(item.get("attempt_no") or item.get("attempt") or 1),
                str(item.get("run_id") or ""),
            )
        )

        enriched = dict(state)
        enriched["root_run_id"] = root_run_id
        enriched["latest_run_id"] = latest_run_id
        enriched["latest_attempt"] = latest_attempt
        enriched["latest_status"] = latest_status or str(enriched.get("status") or "")
        if latest_delivery_status:
            enriched["latest_delivery_status"] = latest_delivery_status
        enriched["has_active_attempt"] = has_active_attempt
        if merged_attempts:
            enriched["attempts"] = merged_attempts
        if lineage_scheduled:
            enriched["execution_kind"] = "workflow_run_schedule"
            if lineage_schedule_id and not enriched.get("schedule_id"):
                enriched["schedule_id"] = lineage_schedule_id
            if lineage_delegator_id and not enriched.get("delegator_user_id"):
                enriched["delegator_user_id"] = lineage_delegator_id
        if lineage_project_id and not enriched.get("project_id"):
            enriched["project_id"] = lineage_project_id
        if lineage_task and not enriched.get("task"):
            enriched["task"] = lineage_task
        return enriched

    def list_execution_events(
        self,
        *,
        after_sequence: int = 0,
        limit: int = 100,
        org_id: str | None = None,
        team_id: str | None = None,
        workflow_id: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        include_test: bool = False,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Recovery/reconciliation feed for trusted Control (K2, K5, K6, F1)."""
        trusted = self._require_trusted_control(trusted_context)
        trusted_org = self._trusted_control_org(trusted)
        requested_org = str(org_id or "").strip()
        if requested_org and requested_org != trusted_org:
            raise ServiceError(
                "Organization does not match trusted Control identity",
                status=403,
                code="organization_mismatch",
            )
        return self.execution_events.list_events(
            after_sequence=after_sequence,
            limit=limit,
            org_id=trusted_org,
            team_id=team_id,
            workflow_id=workflow_id,
            run_id=run_id,
            task_id=task_id,
            include_test=include_test,
        )

    async def retry_run(
        self,
        team_id: str,
        run_id: str,
        body: Mapping[str, Any] | None = None,
        *,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Retry a finished/failed run as the next attempt, preserving card/run lineage."""
        prev_state = self.execution_events.get_run_state(run_id) or {}
        try:
            previous_record = self.get_run(team_id, run_id)
        except StoreError as exc:
            if getattr(exc, "status", 0) != 404:
                raise
            state_team = self._state_runtime_team_id(prev_state) if prev_state else ""
            if not prev_state or state_team != str(team_id):
                list_lineage_fn = getattr(self.execution_events, "list_lineage_run_states", None)
                lineage_states = [
                    st
                    for st in (list_lineage_fn(run_id) if callable(list_lineage_fn) else [])
                    if isinstance(st, Mapping) and self._state_runtime_team_id(st) == str(team_id)
                ]
                if not lineage_states:
                    raise
                latest_st = lineage_states[-1]
                prev_state = dict(latest_st)
                previous_record = {
                    "id": run_id,
                    "team_id": str(team_id),
                    "parent_run_id": None,
                    "attempt": 1,
                    "status": str(latest_st.get("status") or ""),
                    "task": str(latest_st.get("workflow_name") or ""),
                }
            else:
                previous_record = {
                    "id": run_id,
                    "team_id": str(team_id),
                    "parent_run_id": prev_state.get("parent_run_id"),
                    "attempt": int(prev_state.get("attempt_no") or prev_state.get("attempt") or 1),
                    "status": str(prev_state.get("status") or ""),
                    "task": str(prev_state.get("workflow_name") or ""),
                }
        root_run_id = str(
            prev_state.get("parent_run_id") or previous_record.get("parent_run_id") or run_id
        ).strip()
        in_flight_key = (str(team_id), root_run_id)
        with self._retry_lock:
            if in_flight_key in self._retry_in_flight:
                raise ServiceError(
                    "A retry for this run is already in progress",
                    status=409,
                    code="workflow_run_already_retried",
                )
            self._retry_in_flight.add(in_flight_key)

        try:
            return await self._retry_run_reserved(
                team_id=team_id,
                run_id=run_id,
                root_run_id=root_run_id,
                previous_record=previous_record,
                prev_state=prev_state,
                body=body,
                trusted_context=trusted_context,
            )
        finally:
            with self._retry_lock:
                self._retry_in_flight.discard(in_flight_key)

    async def _retry_run_reserved(
        self,
        *,
        team_id: str,
        run_id: str,
        root_run_id: str,
        previous_record: Mapping[str, Any],
        prev_state: Mapping[str, Any],
        body: Mapping[str, Any] | None = None,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        if str(previous_record.get("status") or "").strip().lower() not in (
            TERMINAL_STATUSES | {"canceled"}
        ):
            raise ServiceError(
                "active run cannot be retried before it finishes",
                status=409,
                code="team_run_active",
            )
        payload = dict(body or {})
        raw_override = payload.get("execution_context")
        is_trusted = self._is_trusted_control(trusted_context)
        if raw_override is not None and not is_trusted:
            raise ServiceError(
                "Untrusted execution context override is forbidden",
                status=403,
                code="untrusted_execution_context",
            )
        root_state = self.execution_events.get_run_state(root_run_id) or {}
        prev_org = str(
            prev_state.get("organization_id")
            or prev_state.get("org_id")
            or root_state.get("organization_id")
            or root_state.get("org_id")
            or ""
        ).strip()
        if prev_org:
            trusted = self._require_trusted_control(trusted_context)
            trusted_org = self._trusted_control_org(trusted)
            if trusted_org != prev_org:
                raise ServiceError(
                    "Organization does not match trusted Control identity",
                    status=403,
                    code="organization_mismatch",
                )
        override = dict(raw_override) if isinstance(raw_override, Mapping) and is_trusted else {}
        if is_trusted:
            trusted_org = self._trusted_control_org(trusted_context)
            override_org = str(
                override.get("organization_id") or override.get("org_id") or ""
            ).strip()
            if override_org and override_org != trusted_org:
                raise ServiceError(
                    "Organization does not match trusted Control identity",
                    status=403,
                    code="organization_mismatch",
                )
            override["org_id"] = trusted_org

        target_attempt = max(
            1,
            int(
                prev_state.get("attempt_no")
                or prev_state.get("attempt")
                or previous_record.get("attempt")
                or 1
            ),
        )
        latest_attempt = target_attempt
        latest_state: Mapping[str, Any] = prev_state
        latest_record: Mapping[str, Any] = previous_record
        previous_binding_ids: set[str] = set()

        def _collect_binding_ids(state_obj: Mapping[str, Any] | None) -> None:
            if not isinstance(state_obj, Mapping):
                return
            for key in ("binding_id", "delegation_id"):
                val = str(state_obj.get(key) or "").strip()
                if val:
                    previous_binding_ids.add(val)
            nested = state_obj.get("document_access_context")
            if isinstance(nested, Mapping):
                for key in ("binding_id", "delegation_id"):
                    val = str(nested.get(key) or "").strip()
                    if val:
                        previous_binding_ids.add(val)

        _collect_binding_ids(prev_state)
        _collect_binding_ids(root_state)

        for active_id in list(self._active):
            active_ctx = (
                self._run_contexts.get(active_id)
                or self.execution_events.get_run_state(active_id)
                or {}
            )
            active_parent = str(active_ctx.get("parent_run_id") or "").strip()
            if active_id == root_run_id or active_parent == root_run_id:
                raise ServiceError(
                    "A retry for this run already exists",
                    status=409,
                    code="workflow_run_already_retried",
                )

        terminal_statuses = TERMINAL_STATUSES | {"canceled"}
        existing_attempts: set[int] = {target_attempt}
        lineage_records_by_id: dict[str, Mapping[str, Any]] = {run_id: previous_record}
        lineage_states_by_id: dict[str, Mapping[str, Any]] = {}
        if prev_state:
            lineage_states_by_id[run_id] = prev_state
        if root_state:
            lineage_states_by_id[root_run_id] = root_state
            existing_attempts.add(
                max(1, int(root_state.get("attempt_no") or root_state.get("attempt") or 1))
            )

        # Uncapped team run lookup (backward-compatible with pre-index or pre-R2 runs).
        list_by_root_fn = getattr(self.repository, "list_team_runs_by_root", None)
        if callable(list_by_root_fn):
            candidate_records = list_by_root_fn(team_id, root_run_id) or []
        else:
            list_runs_fn = getattr(self.repository, "list_team_runs", None)
            candidate_records = (
                list_runs_fn(team_id, limit=100) or [] if callable(list_runs_fn) else []
            )
        for existing in candidate_records:
            if not isinstance(existing, Mapping):
                continue
            existing_id = str(existing.get("id") or "").strip()
            if not existing_id:
                continue
            existing_ctx = (
                self._run_contexts.get(existing_id)
                or self.execution_events.get_run_state(existing_id)
                or {}
            )
            existing_parent = str(
                existing.get("parent_run_id") or existing_ctx.get("parent_run_id") or ""
            ).strip()
            if existing_id != root_run_id and existing_parent != root_run_id:
                continue
            lineage_records_by_id[existing_id] = existing
            if existing_ctx:
                lineage_states_by_id[existing_id] = existing_ctx

        # Durable lineage lookup beyond capped listings (with backward-compatible scan fallback).
        list_lineage_fn = getattr(self.execution_events, "list_lineage_run_states", None)
        if callable(list_lineage_fn):
            for st in list_lineage_fn(root_run_id) or []:
                if not isinstance(st, Mapping):
                    continue
                st_id = str(st.get("run_id") or "").strip()
                if st_id:
                    lineage_states_by_id[st_id] = st

        for ctx_id, ctx_obj in list(self._run_contexts.items()):
            if not isinstance(ctx_obj, Mapping):
                continue
            ctx_parent = str(ctx_obj.get("parent_run_id") or "").strip()
            if ctx_id == root_run_id or ctx_parent == root_run_id:
                lineage_states_by_id.setdefault(ctx_id, ctx_obj)

        lineage_attempts: list[Mapping[str, Any]] = []
        get_lineage_fn = getattr(self.execution_events, "get_lineage", None)
        if callable(get_lineage_fn):
            lineage_doc = get_lineage_fn(root_run_id)
            if isinstance(lineage_doc, Mapping):
                lineage_attempts.extend(
                    item
                    for item in (lineage_doc.get("attempts") or [])
                    if isinstance(item, Mapping)
                )
        for att in root_state.get("attempts") or []:
            if isinstance(att, Mapping):
                lineage_attempts.append(att)

        lineage_attempts_by_id: dict[str, Mapping[str, Any]] = {}
        for att in lineage_attempts:
            att_run_id = str(att.get("run_id") or "").strip()
            att_no = int(att.get("attempt_no") or att.get("attempt") or 0)
            if att_no > 0:
                existing_attempts.add(att_no)
            if att_run_id:
                lineage_attempts_by_id[att_run_id] = att
                if att_run_id not in lineage_states_by_id:
                    att_state = self.execution_events.get_run_state(att_run_id)
                    if att_state:
                        lineage_states_by_id[att_run_id] = att_state
            else:
                att_status = str(att.get("status") or "").strip().lower()
                if att_status and att_status not in terminal_statuses:
                    raise ServiceError(
                        "A retry for this run already exists",
                        status=409,
                        code="workflow_run_already_retried",
                    )
                if att_no > latest_attempt:
                    latest_attempt = att_no

        all_lineage_ids = (
            set(lineage_states_by_id) | set(lineage_records_by_id) | set(lineage_attempts_by_id)
        )
        for lid in all_lineage_ids:
            st = lineage_states_by_id.get(lid) or {}
            rec = lineage_records_by_id.get(lid) or {}
            att_entry = lineage_attempts_by_id.get(lid) or {}
            _collect_binding_ids(st)
            _collect_binding_ids(self._run_contexts.get(lid))
            resolved_status = (
                str(st.get("status") or rec.get("status") or att_entry.get("status") or "")
                .strip()
                .lower()
            )
            rec_status = str(rec.get("status") or "").strip().lower()
            if (resolved_status and resolved_status not in terminal_statuses) or (
                rec_status and rec_status not in terminal_statuses
            ):
                raise ServiceError(
                    "A retry for this run already exists",
                    status=409,
                    code="workflow_run_already_retried",
                )
            lid_attempt = max(
                1,
                int(
                    st.get("attempt_no")
                    or st.get("attempt")
                    or rec.get("attempt")
                    or att_entry.get("attempt_no")
                    or att_entry.get("attempt")
                    or 1
                ),
            )
            existing_attempts.add(lid_attempt)
            if lid_attempt > latest_attempt:
                latest_attempt = lid_attempt
                if rec:
                    latest_record = rec
                if st:
                    latest_state = st

        if run_id != root_run_id:
            if latest_attempt > target_attempt:
                raise ServiceError(
                    "A retry for this run already exists",
                    status=409,
                    code="workflow_run_already_retried",
                )
            next_attempt = target_attempt + 1
            effective_prev_state = prev_state
        else:
            next_attempt = latest_attempt + 1
            effective_prev_state = latest_state or prev_state
        if next_attempt in existing_attempts:
            raise ServiceError(
                "A retry for this run already exists",
                status=409,
                code="workflow_run_already_retried",
            )

        def _lineage_value(key: str, default: Any = None) -> Any:
            val = effective_prev_state.get(key)
            if val is not None and val != "":
                return val
            val = prev_state.get(key)
            if val is not None and val != "":
                return val
            val = root_state.get(key)
            if val is not None and val != "":
                return val
            return default

        override_doc_ctx = (
            override.get("document_access_context")
            if isinstance(override.get("document_access_context"), Mapping)
            else None
        )
        raw_override_attempt = override.get("attempt")
        if raw_override_attempt is not None:
            try:
                parsed_attempt = int(raw_override_attempt)
            except (TypeError, ValueError) as exc:
                raise ServiceError(
                    "Invalid retry attempt",
                    status=400,
                    code="invalid_retry_attempt",
                ) from exc
            if parsed_attempt != next_attempt:
                raise ServiceError(
                    "Retry attempt does not match expected next attempt",
                    status=409,
                    code="retry_attempt_mismatch",
                )
        if override_doc_ctx is not None and override_doc_ctx.get("attempt") is not None:
            try:
                nested_attempt = int(override_doc_ctx.get("attempt"))
            except (TypeError, ValueError) as exc:
                raise ServiceError(
                    "Invalid nested retry attempt",
                    status=400,
                    code="invalid_retry_attempt",
                ) from exc
            if nested_attempt != next_attempt:
                raise ServiceError(
                    "Nested document_access_context attempt mismatch",
                    status=409,
                    code="retry_attempt_mismatch",
                )

        prev_result_review = str(_lineage_value("result_review", "inherit") or "inherit")
        override_review = str(override.get("result_review") or prev_result_review)
        # Never allow a retry to weaken per-result review or org-mandatory review policy.
        effective_review = (
            "required"
            if (
                str(root_state.get("result_review") or "") == "required"
                or str(prev_state.get("result_review") or "") == "required"
                or str(effective_prev_state.get("result_review") or "") == "required"
                or override_review == "required"
            )
            else override_review
        )
        effective_org_required = bool(
            root_state.get("org_result_review_required", False)
            or prev_state.get("org_result_review_required", False)
            or effective_prev_state.get("org_result_review_required", False)
            or override.get("org_result_review_required", False)
        )
        effective_auto_complete = (
            bool(
                override.get(
                    "auto_complete_allowed",
                    _lineage_value("auto_complete_allowed", False),
                )
            )
            if is_trusted
            else bool(_lineage_value("auto_complete_allowed", False))
        )

        def _state_is_scheduled(st: Mapping[str, Any]) -> bool:
            nested = st.get("document_access_context")
            nested_kind = (
                str(nested.get("execution_kind") or "").strip().lower()
                if isinstance(nested, Mapping)
                else ""
            )
            return (
                str(st.get("execution_kind") or "").strip().lower() == "workflow_run_schedule"
                or nested_kind == "workflow_run_schedule"
                or str(st.get("actor_kind") or "").strip().lower() in {"schedule", "scheduled"}
                or str(st.get("run_kind") or "").strip().lower() in {"schedule", "scheduled"}
                or str(st.get("trigger") or "").strip().lower() in {"schedule", "scheduled"}
            )

        prev_was_scheduled = (
            _state_is_scheduled(effective_prev_state)
            or _state_is_scheduled(prev_state)
            or _state_is_scheduled(root_state)
        )
        override_exec_kind = str(override.get("execution_kind") or "").strip().lower()
        if prev_was_scheduled:
            if override_exec_kind and override_exec_kind != "workflow_run_schedule":
                raise ServiceError(
                    "Scheduled workflow retry cannot downgrade execution_kind",
                    status=409,
                    code="scheduled_identity_downgrade",
                )
            if str(override.get("actor_id") or override.get("actor_user_id") or "").strip():
                raise ServiceError(
                    "Scheduled workflow retry cannot supply a human actor_id",
                    status=409,
                    code="scheduled_identity_downgrade",
                )
            if override_doc_ctx is not None:
                nested_kind = str(override_doc_ctx.get("execution_kind") or "").strip().lower()
                if nested_kind and nested_kind != "workflow_run_schedule":
                    raise ServiceError(
                        "Scheduled workflow retry cannot downgrade nested execution_kind",
                        status=409,
                        code="scheduled_identity_downgrade",
                    )
                if str(
                    override_doc_ctx.get("actor_user_id") or override_doc_ctx.get("actor_id") or ""
                ).strip():
                    raise ServiceError(
                        "Scheduled workflow retry cannot supply nested actor_user_id",
                        status=409,
                        code="scheduled_identity_downgrade",
                    )
            retry_exec_kind = "workflow_run_schedule"
            retry_actor_id = None
            retry_actor_kind = "schedule"
            retry_delegator_id = str(
                override.get("delegator_user_id") or ""
            ).strip() or _lineage_value("delegator_user_id")
        elif override_exec_kind == "workflow_run_schedule":
            retry_exec_kind = "workflow_run_schedule"
            retry_actor_id = None
            retry_actor_kind = "schedule"
            retry_delegator_id = str(
                override.get("delegator_user_id") or ""
            ).strip() or _lineage_value("delegator_user_id")
        else:
            prev_state_exec_kind = str(_lineage_value("execution_kind") or "").strip().lower()
            retry_exec_kind = (
                override_exec_kind
                or prev_state_exec_kind
                or (
                    "workflow_run_manual"
                    if (override.get("workflow_id") or _lineage_value("workflow_id"))
                    else "brain_task"
                )
            )
            retry_actor_id = str(
                override.get("actor_id") or override.get("actor_user_id") or ""
            ).strip() or _lineage_value("actor_id")
            retry_actor_kind = "user"
            retry_delegator_id = str(
                override.get("delegator_user_id") or ""
            ).strip() or _lineage_value("delegator_user_id")

        # Never reuse ANY previous attempt's document execution binding in the lineage.
        raw_override_binding = str(
            override.get("binding_id") or override.get("delegation_id") or ""
        ).strip()
        nested_override_binding = (
            str(
                override_doc_ctx.get("binding_id") or override_doc_ctx.get("delegation_id") or ""
            ).strip()
            if override_doc_ctx is not None
            else ""
        )
        if (
            raw_override_binding
            and nested_override_binding
            and raw_override_binding != nested_override_binding
        ):
            raise ServiceError(
                "Retry binding_id must match nested document_access_context",
                status=403,
                code="document_access_verification_failed",
            )
        if previous_binding_ids and (
            raw_override_binding in previous_binding_ids
            or nested_override_binding in previous_binding_ids
        ):
            raise ServiceError(
                "Retry cannot reuse previous document execution binding",
                status=409,
                code="stale_execution_binding",
            )
        retry_binding_id = raw_override_binding or None

        retry_org_id = override.get("org_id", _lineage_value("org_id"))
        retry_project_id = override.get("project_id", _lineage_value("project_id"))
        retry_schedule_id = (
            str(
                override.get("schedule_id")
                or (override_doc_ctx.get("schedule_task_id") if override_doc_ctx else "")
                or _lineage_value("schedule_id")
                or ""
            ).strip()
            or None
        )
        retry_doc_ctx: dict[str, Any] | None = None
        if override_doc_ctx is not None:
            nested_org = str(
                override_doc_ctx.get("organization_id") or override_doc_ctx.get("org_id") or ""
            ).strip()
            if nested_org and retry_org_id and nested_org != str(retry_org_id).strip():
                raise ServiceError(
                    "Nested document_access_context organization_id mismatch",
                    status=403,
                    code="organization_mismatch",
                )
            nested_proj = str(override_doc_ctx.get("project_id") or "").strip()
            if nested_proj and retry_project_id and nested_proj != str(retry_project_id).strip():
                raise ServiceError(
                    "Nested document_access_context project_id mismatch",
                    status=403,
                    code="document_access_verification_failed",
                )
            nested_kind = str(override_doc_ctx.get("execution_kind") or "").strip().lower()
            if nested_kind and nested_kind != retry_exec_kind:
                raise ServiceError(
                    "Nested document_access_context execution_kind mismatch",
                    status=403,
                    code="document_access_verification_failed",
                )
            if retry_exec_kind == "workflow_run_schedule":
                nested_delegator = str(
                    override_doc_ctx.get("delegator_user_id")
                    or override_doc_ctx.get("delegated_by_user_id")
                    or ""
                ).strip()
                if (
                    nested_delegator
                    and retry_delegator_id
                    and nested_delegator != str(retry_delegator_id).strip()
                ):
                    raise ServiceError(
                        "Nested document_access_context delegator_user_id mismatch",
                        status=403,
                        code="document_access_verification_failed",
                    )
            else:
                nested_actor = str(
                    override_doc_ctx.get("actor_user_id") or override_doc_ctx.get("actor_id") or ""
                ).strip()
                if nested_actor and retry_actor_id and nested_actor != str(retry_actor_id).strip():
                    raise ServiceError(
                        "Nested document_access_context actor_user_id mismatch",
                        status=403,
                        code="document_access_verification_failed",
                    )
            retry_doc_ctx = {
                k: v
                for k, v in override_doc_ctx.items()
                if k
                not in {
                    "actor_user_id",
                    "actor_id",
                    "delegator_user_id",
                    "delegated_by_user_id",
                    "binding_id",
                    "delegation_id",
                }
            }
        elif retry_project_id:
            retry_doc_ctx = {}

        if retry_doc_ctx is not None:
            retry_doc_ctx["execution_kind"] = retry_exec_kind
            if retry_org_id:
                retry_doc_ctx["organization_id"] = retry_org_id
            if retry_project_id:
                retry_doc_ctx["project_id"] = retry_project_id
            retry_doc_ctx["attempt"] = next_attempt
            if retry_binding_id:
                retry_doc_ctx["binding_id"] = retry_binding_id
                retry_doc_ctx["delegation_id"] = retry_binding_id
            if retry_exec_kind == "workflow_run_schedule":
                if retry_delegator_id:
                    retry_doc_ctx["delegator_user_id"] = retry_delegator_id
                if retry_schedule_id:
                    retry_doc_ctx["schedule_task_id"] = retry_schedule_id
            else:
                if retry_actor_id:
                    retry_doc_ctx["actor_user_id"] = retry_actor_id

        raw_retry_steps = [
            str(item).strip() for item in (payload.get("step_ids") or ()) if str(item).strip()
        ]
        preserve_siblings = (
            bool(payload.get("preserve_valid_siblings", True)) if raw_retry_steps else False
        )
        preserved_steps: dict[str, dict[str, Any]] = {}
        if raw_retry_steps and preserve_siblings:
            team_def = self.platform.get_team(team_id)
            wf_defs = list(team_def.get("workflow") or [])
            rerun_set = set(raw_retry_steps)
            changed = True
            while changed:
                changed = False
                for st_def in wf_defs:
                    sid = str(st_def.get("id") or "")
                    if (
                        sid
                        and sid not in rerun_set
                        and any(n in rerun_set for n in (st_def.get("needs") or ()))
                    ):
                        rerun_set.add(sid)
                        changed = True
            prev_attempt_ctx = self._run_contexts.get(run_id) or {}
            prev_all_ev = [
                ev
                for ev in (prev_attempt_ctx.get("_evidence_records") or ())
                if isinstance(ev, Mapping)
            ]
            for prev_st in previous_record.get("steps") or ():
                if not isinstance(prev_st, Mapping):
                    continue
                sid = str(prev_st.get("id") or "")
                if sid and sid not in rerun_set and str(prev_st.get("status") or "") == "completed":
                    step_ev_records = [
                        dict(ev) for ev in prev_all_ev if str(ev.get("step_id") or "") == sid
                    ]
                    preserved_steps[sid] = {
                        "summary": str(prev_st.get("summary") or ""),
                        "branch_key": prev_st.get("branch_key"),
                        "session_date": prev_st.get("session_date"),
                        "evidence_refs": list(prev_st.get("evidence_refs") or []),
                        "reused_from_attempt": target_attempt,
                        "_evidence_records": step_ev_records,
                    }

        prev_attempt_id = str(prev_state.get("attempt_id") or f"att_{root_run_id}_{target_attempt}")
        retry_ctx: dict[str, Any] = {
            "org_id": retry_org_id,
            "team_id": override.get("team_id", _lineage_value("team_id") or team_id),
            "actor_id": retry_actor_id,
            "actor_kind": retry_actor_kind,
            "delegator_user_id": retry_delegator_id,
            "project_id": retry_project_id,
            "project_task_id": override.get("project_task_id", _lineage_value("project_task_id")),
            "delegation_id": retry_binding_id,
            "binding_id": retry_binding_id,
            "execution_kind": retry_exec_kind,
            "workflow_id": override.get("workflow_id", _lineage_value("workflow_id") or team_id),
            "workflow_version": override.get(
                "workflow_version", _lineage_value("workflow_version")
            ),
            "workflow_version_id": override.get(
                "workflow_version_id", _lineage_value("workflow_version_id")
            ),
            "workflow_name": override.get("workflow_name", _lineage_value("workflow_name")),
            "task_id": override.get("task_id", _lineage_value("task_id")),
            "runtime_task_id": payload.get("runtime_task_id")
            or override.get("runtime_task_id", _lineage_value("runtime_task_id")),
            "schedule_id": retry_schedule_id,
            "parent_run_id": root_run_id,
            "parent_attempt_id": prev_attempt_id,
            "run_kind": "retry",
            "trigger": "retry",
            "attempt": next_attempt,
            "attempt_id": f"att_{root_run_id}_{next_attempt}",
            "target_session_date": override.get(
                "target_session_date", _lineage_value("target_session_date")
            ),
            "market_briefing_required": bool(_lineage_value("market_briefing_required")),
            "step_mcp_grants": override.get("step_mcp_grants"),
            "_retry_step_ids": raw_retry_steps,
            "_preserved_steps": preserved_steps,
            "result_review": effective_review,
            "org_result_review_required": effective_org_required,
            "auto_complete_allowed": effective_auto_complete,
            "agent_snapshot_id": override.get(
                "agent_snapshot_id", _lineage_value("agent_snapshot_id")
            ),
            "approved_digest": override.get("approved_digest", _lineage_value("approved_digest")),
            "document_references": [
                {"file_id": ref.file_id, "version_id": ref.version_id}
                for ref in extract_document_references(
                    list(root_state.get("document_references") or [])
                    + list(effective_prev_state.get("document_references") or [])
                    + list(effective_prev_state.get("verified_citations") or [])
                    + (
                        list(override.get("document_references") or [])
                        if isinstance(override.get("document_references"), list)
                        else []
                    )
                )
            ],
            "accounting_context": override.get(
                "accounting_context", _lineage_value("accounting_context")
            ),
            "document_access_context": retry_doc_ctx,
        }
        start_body: dict[str, Any] = {
            "task": payload.get("task")
            or latest_record.get("task")
            or previous_record.get("task")
            or "",
            "execution_context": retry_ctx,
        }
        return await self.start_run(
            team_id,
            start_body,
            trusted_context=trusted_context,
            _trusted_internal=True,
        )

    def _require_delivery_team(self, state: Mapping[str, Any], team_id: str) -> None:
        # The route names the frozen Runtime team, not the organization department.
        if not team_id.strip() or self._state_runtime_team_id(state) != team_id:
            raise ServiceError("workflow execution not found", status=404, code="run_not_found")

    async def execute_approved_delivery(
        self,
        team_id: str,
        run_id: str,
        body: Mapping[str, Any],
        *,
        executor: Any = None,
        document_access_verifier: Any = None,
        permission_verifier: Any = None,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Execute a gated external delivery strictly after trusted Control K6 approval."""
        trusted = self._require_trusted_control(trusted_context)
        trusted_org = self._trusted_control_org(trusted)
        self.platform.get_team(team_id)
        command_data = dict(body)
        command_data.setdefault("run_id", run_id)
        if str(command_data["run_id"]) != run_id:
            raise ServiceError(
                "Delivery command run_id does not match route run_id",
                status=400,
                code="run_id_mismatch",
            )
        run_state = self.execution_events.get_run_state(run_id)
        if run_state is not None:
            self._require_delivery_team(run_state, team_id)
            state_org = str(
                run_state.get("organization_id") or run_state.get("org_id") or ""
            ).strip()
            is_test_state = str(run_state.get("run_kind") or "").strip().lower() == "test"
            if (not state_org and not is_test_state) or (state_org and trusted_org != state_org):
                raise ServiceError(
                    "Organization does not match trusted Control identity",
                    status=403,
                    code="organization_mismatch",
                )
        chosen_executor = executor or self.delivery_executor
        if chosen_executor is None:
            raise ServiceError(
                "External delivery executor is not configured",
                status=503,
                code="delivery_executor_unavailable",
            )
        chosen_doc_verifier = (
            document_access_verifier
            or self.document_access_verifier
            or (self.r3_adapter.verify_pre_delivery if self.r3_adapter is not None else None)
        )
        chosen_perm_verifier = permission_verifier or self.delivery_permission_verifier
        return await self.delivery_gate.execute_approved_delivery(
            command_data,
            executor=chosen_executor,
            document_access_verifier=chosen_doc_verifier,
            permission_verifier=chosen_perm_verifier,
        )

    def reconcile_delivery(
        self,
        team_id: str,
        run_id: str,
        body: Mapping[str, Any],
        *,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Reconcile an unconfirmed external delivery before retrying (trusted Control only)."""
        trusted = self._require_trusted_control(trusted_context)
        trusted_org = self._trusted_control_org(trusted)
        self.platform.get_team(team_id)
        run_state = self.execution_events.get_run_state(run_id)
        if run_state is not None:
            self._require_delivery_team(run_state, team_id)
            state_org = str(
                run_state.get("organization_id") or run_state.get("org_id") or ""
            ).strip()
            if not state_org or trusted_org != state_org:
                raise ServiceError(
                    "Organization does not match trusted Control identity",
                    status=403,
                    code="organization_mismatch",
                )
        return self.delivery_gate.reconcile_unconfirmed_delivery(run_id, body)
