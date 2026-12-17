"""Scheduled workflow binding persistence and frozen-engine execution bridge."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from ..integrations.kanban_support import connection as kanban_connection
from ..integrations.kanban_workflow_schedules import (
    WORKFLOW_KANBAN_BOARD_SLUG,
    deterministic_schedule_run_id,
    put_workflow_schedule_binding,
    update_workflow_schedule_occurrence,
    validate_workflow_schedule_binding,
)
from ..integrations.workload_identity import WorkloadIdentityError, resolve_service_identity
from ..repositories.base import StoreError
from .base import ServiceError

_TRANSIENT_DISPATCH_ERROR_CODES = frozenset(
    {
        "runtime_update_active",
        "capacity_queue_full",
        "capacity_storage_unavailable",
        "capacity_service_unavailable",
    }
)

logger = logging.getLogger(__name__)

_CONTROL_V2_INTERNAL_ORGS_PATH = "/xnobrain/api/control/internal/v2/organizations"
_SCHEDULE_AUTH_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class ScheduleFireDecision:
    """Result of Control pre-fire verification for a scheduled workflow occurrence."""

    allowed: bool
    deny_code: str = ""
    transient: bool = False
    org_result_review_required: bool | None = None
    target_session_date: str = ""
    step_mcp_grants: dict[str, Any] | None = None


class ControlWorkflowScheduleVerifier:
    """Authenticated Runtime-to-Control pre-fire verifier for workflow schedules."""

    def __init__(
        self,
        *,
        base_url: str = "",
        workspace_id: str = "",
        service_token: str = "",
        timeout_seconds: float = _SCHEDULE_AUTH_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._workspace_id = workspace_id.strip()
        self._service_token = service_token.strip()
        self._timeout_seconds = max(1.0, float(timeout_seconds))

    def _resolved_config(self) -> tuple[str, str, str]:
        base_url = (self._base_url or os.getenv("RUNTIME_CONTROL_URL", "")).strip().rstrip("/")
        workspace_id = (self._workspace_id or os.getenv("RUNTIME_WORKSPACE_ID", "")).strip()
        service_token = (
            self._service_token or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
        ).strip()
        return base_url, workspace_id, service_token

    def is_managed_env(self) -> bool:
        base_url, workspace_id, service_token = self._resolved_config()
        return bool(base_url or workspace_id or service_token)

    async def authorize_fire(
        self,
        *,
        schedule_task_id: str,
        binding: Mapping[str, Any],
        scheduled_for: str = "",
        run_id: str = "",
    ) -> ScheduleFireDecision:
        base_url, workspace_id, service_token = self._resolved_config()
        # A source mount has a workload bearer, never an instance credential.
        # Resolve the pair together on each fire so rotations take effect.
        if base_url and not workspace_id and not self._base_url and not self._service_token:
            try:
                source = await asyncio.to_thread(resolve_service_identity)
            except (WorkloadIdentityError, OSError):
                source = None
            if source is not None and source.kind == "source":
                workspace_id, service_token = source.workspace_id, source.token
        parsed = urlparse(base_url) if base_url else None
        if (
            not parsed
            or parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or not workspace_id
            or not service_token
            or any(ch.isspace() for ch in service_token)
        ):
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_unavailable",
                transient=False,
            )

        org_id = str(binding.get("organization_id") or binding.get("org_id") or "").strip()
        workflow_id = str(binding.get("workflow_id") or "").strip()
        resolved_schedule_task_id = str(schedule_task_id or "").strip()
        runtime_team_id = str(binding.get("runtime_team_id") or "").strip()
        delegator_user_id = str(binding.get("delegator_user_id") or "").strip()
        raw_version = binding.get("workflow_version")
        if isinstance(raw_version, bool):
            workflow_version = 0
        else:
            try:
                workflow_version = int(raw_version) if raw_version is not None else 0
            except (TypeError, ValueError):
                workflow_version = 0
        if (
            not org_id
            or not workflow_id
            or not resolved_schedule_task_id
            or not runtime_team_id
            or not delegator_user_id
            or workflow_version < 1
        ):
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_binding_invalid",
                transient=False,
            )

        endpoint = (
            f"{base_url}{_CONTROL_V2_INTERNAL_ORGS_PATH}"
            f"/{quote(org_id, safe='')}/workflows/{quote(workflow_id, safe='')}"
            "/schedules/authorize-fire"
        )
        payload = {
            "schedule_task_id": resolved_schedule_task_id,
            "workflow_version": workflow_version,
            "workflow_version_id": str(binding.get("workflow_version_id") or ""),
            "runtime_team_id": runtime_team_id,
            "delegator_user_id": delegator_user_id,
            "result_review": str(binding.get("result_review") or "inherit"),
            "org_result_review_required": bool(binding.get("org_result_review_required", False)),
            "project_id": str(binding.get("project_id") or ""),
        }
        resolved_sf = str(scheduled_for or binding.get("scheduled_for") or "").strip()
        resolved_rid = str(run_id or binding.get("run_id") or "").strip()
        if resolved_sf:
            payload["scheduled_for"] = resolved_sf
        if resolved_rid:
            payload["run_id"] = resolved_rid
        headers = {
            "Authorization": f"Bearer {service_token}",
            "X-XNOBrain-Workspace-ID": workspace_id,
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                follow_redirects=False,
            ) as client:
                resp = await client.post(endpoint, json=payload, headers=headers)
        except httpx.HTTPError:
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_unavailable",
                transient=True,
            )

        if resp.status_code >= 500 or resp.status_code == 429:
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_unavailable",
                transient=True,
            )
        if resp.status_code in {401, 403}:
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_unauthorized",
                transient=False,
            )

        try:
            body = resp.json()
        except ValueError:
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_failed",
                transient=True,
            )

        if resp.status_code >= 400:
            code = ""
            if isinstance(body, Mapping):
                code = str(body.get("message") or body.get("code") or "").strip()
            return ScheduleFireDecision(
                allowed=False,
                deny_code=code or "workflow_schedule_denied",
                transient=False,
            )

        data = (
            body.get("data")
            if isinstance(body, Mapping) and isinstance(body.get("data"), Mapping)
            else body
        )
        if not isinstance(data, Mapping):
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_failed",
                transient=True,
            )
        if data.get("allowed") is True:
            org_required_raw = data.get("org_result_review_required")
            raw_grants = data.get("step_mcp_grants")
            return ScheduleFireDecision(
                allowed=True,
                org_result_review_required=(
                    org_required_raw if isinstance(org_required_raw, bool) else None
                ),
                target_session_date=str(data.get("target_session_date") or "").strip(),
                step_mcp_grants=dict(raw_grants) if isinstance(raw_grants, Mapping) else None,
            )
        deny_code = str(data.get("deny_code") or "").strip() or "workflow_schedule_denied"
        return ScheduleFireDecision(allowed=False, deny_code=deny_code, transient=False)


def schedule_binding_from_context(
    ctx: Mapping[str, Any],
    *,
    fallback_runtime_team_id: str = "",
) -> tuple[str, dict[str, Any]]:
    """Build (schedule_task_id, binding) for live Control reauthorization from run context."""
    schedule_task_id = str(ctx.get("schedule_task_id") or ctx.get("schedule_id") or "").strip()
    org_id = str(ctx.get("organization_id") or ctx.get("org_id") or "").strip()
    binding = {
        "organization_id": org_id,
        "org_id": org_id,
        "workflow_id": str(ctx.get("workflow_id") or "").strip(),
        "workflow_version": ctx.get("workflow_version"),
        "workflow_version_id": str(ctx.get("workflow_version_id") or "").strip(),
        "runtime_team_id": str(
            ctx.get("runtime_team_id") or fallback_runtime_team_id or ""
        ).strip(),
        "delegator_user_id": str(
            ctx.get("delegator_user_id") or ctx.get("delegated_by_user_id") or ""
        ).strip(),
        "result_review": str(ctx.get("result_review") or "inherit").strip() or "inherit",
        "org_result_review_required": bool(ctx.get("org_result_review_required", False)),
        "project_id": str(ctx.get("project_id") or "").strip(),
    }
    return schedule_task_id, binding


def _scheduled_iso(scheduled_for: Any) -> tuple[str, int | None]:
    if isinstance(scheduled_for, (int, float)):
        epoch = int(scheduled_for)
        iso_str = datetime.fromtimestamp(epoch, tz=UTC).isoformat().replace("+00:00", "Z")
        return iso_str, epoch
    text = str(scheduled_for or "").strip()
    if not text:
        return "", None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return (
            parsed.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            int(parsed.timestamp()),
        )
    except ValueError:
        return text, None


def _is_workflow_create_payload(board: str, body: Mapping[str, Any]) -> bool:
    if str(body.get("status") or "todo").strip() != "scheduled":
        return False
    if str(board or "").strip().casefold() == WORKFLOW_KANBAN_BOARD_SLUG:
        return True
    raw_ctx = body.get("execution_context")
    if isinstance(raw_ctx, Mapping):
        if any(
            str(raw_ctx.get(key) or "").strip()
            for key in ("workflow_id", "runtime_team_id", "frozen_runtime_team_id")
        ):
            return True
        if str(raw_ctx.get("execution_kind") or "").strip() == "workflow_run_schedule":
            return True
    return False


class ScheduledWorkflowExecutionService:
    """Persist Control-signed workflow schedule bindings and run occurrences via TeamRunService."""

    def __init__(self, platform: Any, *, schedule_fire_verifier: Any = None):
        self.platform = platform
        self.schedule_fire_verifier = schedule_fire_verifier
        self._default_verifier = ControlWorkflowScheduleVerifier()
        self._lock = threading.Lock()
        self._dispatched: dict[tuple[str, str], dict[str, Any]] = {}
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    async def _authorize_schedule_fire(
        self,
        *,
        schedule_task_id: str,
        validated_binding: Mapping[str, Any],
        scheduled_for: str = "",
        run_id: str = "",
    ) -> ScheduleFireDecision:
        call_binding = dict(validated_binding)
        if scheduled_for:
            call_binding["scheduled_for"] = scheduled_for
        if run_id:
            call_binding["run_id"] = run_id
        verifier = self.schedule_fire_verifier
        if verifier is not None:
            try:
                if hasattr(verifier, "authorize_fire") and callable(verifier.authorize_fire):
                    raw = verifier.authorize_fire(
                        schedule_task_id=schedule_task_id,
                        binding=call_binding,
                    )
                elif callable(verifier):
                    raw = verifier(
                        schedule_task_id=schedule_task_id,
                        binding=call_binding,
                    )
                else:
                    return ScheduleFireDecision(
                        allowed=False,
                        deny_code="workflow_schedule_verification_unavailable",
                        transient=False,
                    )
                if inspect.isawaitable(raw):
                    raw = await raw
            except Exception:
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_verification_unavailable",
                    transient=True,
                )
            if isinstance(raw, ScheduleFireDecision):
                return raw
            if isinstance(raw, bool):
                return ScheduleFireDecision(
                    allowed=raw,
                    deny_code="" if raw else "workflow_schedule_denied",
                )
            if isinstance(raw, Mapping):
                allowed = raw.get("allowed") is True
                org_required_raw = raw.get("org_result_review_required")
                raw_grants = raw.get("step_mcp_grants")
                return ScheduleFireDecision(
                    allowed=allowed,
                    deny_code=""
                    if allowed
                    else str(raw.get("deny_code") or "workflow_schedule_denied"),
                    transient=bool(raw.get("transient", False)),
                    org_result_review_required=(
                        org_required_raw if isinstance(org_required_raw, bool) else None
                    ),
                    target_session_date=str(raw.get("target_session_date") or "").strip(),
                    step_mcp_grants=dict(raw_grants) if isinstance(raw_grants, Mapping) else None,
                )
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_failed",
                transient=False,
            )

        if self._default_verifier.is_managed_env():
            return await self._default_verifier.authorize_fire(
                schedule_task_id=schedule_task_id,
                binding=call_binding,
                scheduled_for=scheduled_for,
                run_id=run_id,
            )
        return ScheduleFireDecision(allowed=True)

    async def authorize_queued_run(
        self,
        *,
        schedule_task_id: str,
        binding: Mapping[str, Any],
        scheduled_for: str = "",
        run_id: str = "",
    ) -> ScheduleFireDecision:
        """Live-reauthorize a queued scheduled workflow right before actual execution."""
        return await self._authorize_schedule_fire(
            schedule_task_id=schedule_task_id,
            validated_binding=binding,
            scheduled_for=scheduled_for,
            run_id=run_id,
        )

    def extract_create_task_binding(
        self,
        board: str,
        body: Mapping[str, Any],
        *,
        trusted_context: Any = None,
    ) -> dict[str, Any] | None:
        """Validate a Control-signed scheduled workflow binding before task creation."""
        if not _is_workflow_create_payload(board, body):
            return None

        trusted_org = str(getattr(trusted_context, "control_execution_org", "") or "").strip()
        trusted_subject = str(getattr(trusted_context, "subject", "") or "").strip()
        if not trusted_org or not trusted_subject:
            raise ServiceError(
                "Untrusted execution context override is forbidden",
                status=403,
                code="untrusted_execution_context",
            )

        raw_ctx = body.get("execution_context")
        if not isinstance(raw_ctx, Mapping):
            raise ServiceError(
                "Workflow schedule execution context is required",
                status=422,
                code="workflow_schedule_binding_missing",
            )

        ctx_org = str(raw_ctx.get("org_id") or raw_ctx.get("organization_id") or "").strip()
        if ctx_org and ctx_org != trusted_org:
            raise ServiceError(
                "Organization does not match trusted Control identity",
                status=403,
                code="organization_mismatch",
            )

        candidate = {
            "organization_id": trusted_org,
            "org_id": trusted_org,
            "team_id": raw_ctx.get("team_id"),
            "workflow_id": raw_ctx.get("workflow_id"),
            "workflow_version": raw_ctx.get("workflow_version"),
            "workflow_version_id": raw_ctx.get("workflow_version_id"),
            "workflow_name": raw_ctx.get("workflow_name") or body.get("title"),
            "runtime_team_id": (
                raw_ctx.get("runtime_team_id") or raw_ctx.get("frozen_runtime_team_id")
            ),
            "delegator_user_id": (
                raw_ctx.get("delegator_user_id") or raw_ctx.get("delegated_by_user_id")
            ),
            "result_review": raw_ctx.get("result_review") or "inherit",
            "org_result_review_required": bool(raw_ctx.get("org_result_review_required", False)),
            "auto_complete_allowed": bool(raw_ctx.get("auto_complete_allowed", False)),
            "approved_digest": raw_ctx.get("approved_digest"),
            "project_id": raw_ctx.get("project_id") or body.get("project_id"),
            "project_task_id": (
                raw_ctx.get("project_task_id")
                or raw_ctx.get("task_id")
                or body.get("project_task_id")
            ),
            "delegation_id": (
                raw_ctx.get("binding_id")
                or raw_ctx.get("delegation_id")
                or body.get("binding_id")
                or body.get("delegation_id")
            ),
            "binding_id": (
                raw_ctx.get("binding_id")
                or raw_ctx.get("delegation_id")
                or body.get("binding_id")
                or body.get("delegation_id")
            ),
            "trusted_control_org": trusted_org,
            "trusted_subject": trusted_subject,
            "execution_context": dict(raw_ctx),
        }
        try:
            return validate_workflow_schedule_binding(candidate)
        except ValueError as exc:
            raise ServiceError(
                "Workflow schedule binding is invalid or incomplete",
                status=422,
                code=str(exc),
            ) from exc

    def persist_binding(
        self,
        board: str,
        task_id: str,
        binding: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Persist a validated workflow schedule binding beside the Kanban task."""
        with kanban_connection(board) as conn:
            return put_workflow_schedule_binding(conn, task_id, binding)

    async def drain(self) -> None:
        """Await any in-flight scheduled workflow dispatch tasks (for tests/shutdown)."""
        while self._pending_tasks:
            batch = list(self._pending_tasks)
            await asyncio.gather(*batch, return_exceptions=True)

    def _record_occurrence_status(
        self,
        board: str | None,
        schedule_task_id: str,
        scheduled_epoch: int | None,
        *,
        status: str,
        error_code: str | None = None,
    ) -> None:
        if not board or scheduled_epoch is None:
            return
        try:
            with kanban_connection(board) as conn:
                update_workflow_schedule_occurrence(
                    conn,
                    schedule_task_id,
                    scheduled_epoch,
                    status=status,
                    error_code=error_code,
                )
        except Exception:
            logger.debug("Unable to update scheduled workflow occurrence status", exc_info=True)

    def _existing_dispatched_run(
        self,
        runtime_team_id: str,
        run_id: str,
    ) -> dict[str, Any] | None:
        """Check durable and in-memory state to prevent double runs across restarts."""
        team_runs = getattr(self.platform, "team_runs", None)
        if team_runs is None:
            return None
        active = getattr(team_runs, "_active", None)
        if isinstance(active, Mapping) and run_id in active:
            return {"id": run_id, "team_id": runtime_team_id, "status": "running"}
        capacity = getattr(self.platform, "run_admission", None)
        store = getattr(capacity, "store", None) if capacity is not None else None
        if store is not None and callable(getattr(store, "contains", None)):
            try:
                if store.contains(run_id):
                    return {"id": run_id, "team_id": runtime_team_id, "status": "pending"}
            except StoreError:
                pass
        repository = getattr(team_runs, "repository", None)
        if repository is not None and callable(getattr(repository, "get_team_run", None)):
            try:
                return repository.get_team_run(runtime_team_id, run_id)
            except StoreError:
                return None
        return None

    def _dispatch_workflow_run(
        self,
        *,
        runtime_team_id: str,
        run_id: str,
        run_body: dict[str, Any],
        board: str | None,
        schedule_task_id: str,
        scheduled_epoch: int | None,
        validated_binding: Mapping[str, Any],
        dedupe_key: tuple[str, str] | None = None,
    ) -> None:
        team_runs = self.platform.team_runs
        run_exec_ctx = (
            dict(run_body.get("execution_context"))
            if isinstance(run_body.get("execution_context"), Mapping)
            else None
        )

        async def _start(wait_for_completion: bool = False) -> dict[str, Any] | None:
            existing = self._existing_dispatched_run(runtime_team_id, run_id)
            if existing is not None:
                self._record_occurrence_status(
                    board,
                    schedule_task_id,
                    scheduled_epoch,
                    status="dispatched",
                )
                return existing
            decision = await self._authorize_schedule_fire(
                schedule_task_id=schedule_task_id,
                validated_binding=validated_binding,
                scheduled_for=str((run_exec_ctx or {}).get("scheduled_at") or ""),
                run_id=run_id,
            )
            if not decision.allowed:
                error_code = decision.deny_code or "workflow_schedule_denied"
                if decision.transient:
                    if dedupe_key is not None:
                        with self._lock:
                            self._dispatched.pop(dedupe_key, None)
                    logger.warning(
                        "Scheduled workflow pre-fire verification deferred for recovery: run_id=%s code=%s",
                        run_id,
                        error_code,
                    )
                    return None
                team_runs.execution_events.emit_event(
                    run_id=run_id,
                    source="schedule",
                    event_type="run.failed",
                    status="failed",
                    error_code=error_code,
                    context=run_exec_ctx,
                )
                self._record_occurrence_status(
                    board,
                    schedule_task_id,
                    scheduled_epoch,
                    status="failed",
                    error_code=error_code,
                )
                logger.warning(
                    "Scheduled workflow pre-fire verification denied: run_id=%s code=%s",
                    run_id,
                    error_code,
                )
                return None
            if isinstance(run_exec_ctx, dict):
                if decision.target_session_date:
                    run_exec_ctx["target_session_date"] = decision.target_session_date
                if decision.step_mcp_grants:
                    run_exec_ctx["step_mcp_grants"] = dict(decision.step_mcp_grants)
                run_body["execution_context"] = run_exec_ctx
            try:
                record = await team_runs.start_run(
                    runtime_team_id,
                    run_body,
                    run_id=run_id,
                    _trusted_internal=True,
                )
                self._record_occurrence_status(
                    board,
                    schedule_task_id,
                    scheduled_epoch,
                    status="dispatched",
                )
                if wait_for_completion:
                    active = team_runs._active.get(str(record["id"]))
                    if active is not None and active.task is not None:
                        await active.task
                return record
            except ServiceError as exc:
                error_code = str(getattr(exc, "code", "") or "schedule_dispatch_failed")
                if (
                    getattr(exc, "status", None) == 503
                    or error_code in _TRANSIENT_DISPATCH_ERROR_CODES
                ):
                    if dedupe_key is not None:
                        with self._lock:
                            self._dispatched.pop(dedupe_key, None)
                    logger.warning(
                        "Scheduled workflow dispatch deferred for recovery: run_id=%s code=%s",
                        run_id,
                        error_code,
                    )
                    return None
                team_runs.execution_events.emit_event(
                    run_id=run_id,
                    source="schedule",
                    event_type="run.failed",
                    status="failed",
                    error_code=error_code,
                    context=run_exec_ctx,
                )
                self._record_occurrence_status(
                    board,
                    schedule_task_id,
                    scheduled_epoch,
                    status="failed",
                    error_code=error_code,
                )
                logger.warning(
                    "Scheduled workflow dispatch rejected: run_id=%s code=%s",
                    run_id,
                    error_code,
                )
                return None
            except Exception as exc:
                team_runs.execution_events.emit_event(
                    run_id=run_id,
                    source="schedule",
                    event_type="run.failed",
                    status="failed",
                    error_code="schedule_dispatch_failed",
                    context=run_exec_ctx,
                )
                self._record_occurrence_status(
                    board,
                    schedule_task_id,
                    scheduled_epoch,
                    status="failed",
                    error_code="schedule_dispatch_failed",
                )
                logger.warning(
                    "Scheduled workflow dispatch failed: run_id=%s error=%s",
                    run_id,
                    type(exc).__name__,
                )
                return None

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None:
            task = running_loop.create_task(
                _start(wait_for_completion=True),
                name=f"xnobrain-scheduled-workflow-{run_id}",
            )
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)
            return

        host_loop = getattr(self.platform, "event_loop", None)
        if host_loop is not None and host_loop.is_running():
            future = asyncio.run_coroutine_threadsafe(_start(wait_for_completion=False), host_loop)
            future.result(timeout=30.0)
            return

        asyncio.run(_start(wait_for_completion=True))

    def fire_schedule(
        self,
        *,
        schedule_task_id: str,
        occurrence_task_id: str,
        recurrence: str,
        scheduled_for: Any,
        board: str | None = None,
        run_id: str | None = None,
        workflow_binding: Mapping[str, Any] | None = None,
        task_title: str | None = None,
        task_body: str | None = None,
    ) -> dict[str, Any]:
        """Emit trusted schedule event and run frozen workflow engine for workflow schedules."""
        del task_body
        scheduled_iso, scheduled_epoch = _scheduled_iso(scheduled_for)
        is_workflow = (
            workflow_binding is not None
            or str(board or "").strip().casefold() == WORKFLOW_KANBAN_BOARD_SLUG
        )
        if not is_workflow:
            event, _ = self.platform.team_runs.execution_events.emit_schedule_event(
                schedule_task_id=str(schedule_task_id),
                occurrence_task_id=str(occurrence_task_id),
                recurrence=str(recurrence),
                scheduled_for=scheduled_iso,
                org_id=getattr(self.platform, "organization_id", None),
            )
            return event

        try:
            validated = validate_workflow_schedule_binding(workflow_binding)
        except ValueError as exc:
            raise ServiceError(
                "Scheduled workflow binding is missing or invalid",
                status=422,
                code=str(exc),
            ) from exc

        dedupe_key = (str(schedule_task_id), scheduled_iso or str(occurrence_task_id))
        with self._lock:
            existing = self._dispatched.get(dedupe_key)
            if existing is not None:
                return existing

        resolved_run_id = str(run_id or "").strip()
        if not resolved_run_id:
            if scheduled_epoch is not None:
                resolved_run_id = deterministic_schedule_run_id(
                    str(schedule_task_id), scheduled_epoch
                )
            else:
                resolved_run_id = f"wfsched_{occurrence_task_id}"

        base_ctx = dict(validated["execution_context"])
        workflow_name = (
            validated["workflow_name"] or str(task_title or "").strip() or "Scheduled workflow"
        )
        run_exec_ctx: dict[str, Any] = {
            **base_ctx,
            "org_id": validated["organization_id"],
            "organization_id": validated["organization_id"],
            "team_id": validated["team_id"] or None,
            "runtime_team_id": validated["runtime_team_id"],
            "project_id": validated["project_id"] or None,
            "project_task_id": validated["project_task_id"] or None,
            "actor_id": None,
            "actor_kind": "schedule",
            "delegator_user_id": validated["delegator_user_id"],
            "workflow_id": validated["workflow_id"],
            "workflow_version": validated["workflow_version"],
            "workflow_version_id": validated["workflow_version_id"] or None,
            "workflow_name": workflow_name,
            "task_id": validated["project_task_id"] or None,
            "runtime_task_id": str(occurrence_task_id),
            "schedule_id": str(schedule_task_id),
            "schedule_task_id": str(schedule_task_id),
            "scheduled_at": scheduled_iso,
            "run_kind": "schedule",
            "trigger": "schedule",
            "attempt": 1,
            "attempt_id": f"att_{occurrence_task_id}_1",
            "result_review": validated["result_review"],
            "org_result_review_required": validated["org_result_review_required"],
            "auto_complete_allowed": validated["auto_complete_allowed"],
            "approved_digest": validated["approved_digest"] or None,
        }

        event_id = f"evt:schedule:{schedule_task_id}:{occurrence_task_id}:{scheduled_iso}"
        event, _ = self.platform.team_runs.execution_events.emit_event(
            run_id=resolved_run_id,
            source="schedule",
            event_type="schedule.fired",
            status="queued" if str(recurrence) == "interval" else "scheduled",
            revision=0,
            attempt_no=1,
            event_id=event_id,
            timestamps={"scheduled_at": scheduled_iso},
            context=run_exec_ctx,
        )
        with self._lock:
            self._dispatched[dedupe_key] = event

        if self._existing_dispatched_run(validated["runtime_team_id"], resolved_run_id) is not None:
            self._record_occurrence_status(
                board,
                str(schedule_task_id),
                scheduled_epoch,
                status="dispatched",
            )
            return event

        run_body = {
            "task": workflow_name,
            "execution_context": run_exec_ctx,
        }
        self._dispatch_workflow_run(
            runtime_team_id=validated["runtime_team_id"],
            run_id=resolved_run_id,
            run_body=run_body,
            board=board,
            schedule_task_id=str(schedule_task_id),
            scheduled_epoch=scheduled_epoch,
            validated_binding=validated,
            dedupe_key=dedupe_key,
        )
        return event
