"""Scheduled workflow binding persistence and frozen-engine execution bridge."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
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
_DEFAULT_COMPLETED_CACHE_MAX_ENTRIES = 4096
_DEFAULT_COMPLETED_CACHE_TTL_SECONDS = 3600.0


class _RunLookupUnavailableError(RuntimeError):
    """Raised when durable run state cannot be read to verify whether a run already exists."""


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
        if not resolved_sf or not resolved_rid:
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_binding_invalid",
                transient=False,
            )
        payload["scheduled_for"] = resolved_sf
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
            if resp.status_code == 404:
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_endpoint_not_found",
                    transient=False,
                )
            if 400 <= resp.status_code < 500:
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_denied",
                    transient=False,
                )
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_failed",
                transient=True,
            )

        if resp.status_code == 404:
            code = ""
            if isinstance(body, Mapping):
                code = str(body.get("message") or body.get("code") or "").strip()
            return ScheduleFireDecision(
                allowed=False,
                deny_code=code or "workflow_schedule_endpoint_not_found",
                transient=False,
            )

        if resp.status_code >= 400:
            code = ""
            if isinstance(body, Mapping):
                err = body.get("error")
                if isinstance(err, Mapping):
                    code = str(err.get("code") or err.get("message") or "").strip()
                if not code:
                    code = str(body.get("message") or body.get("code") or "").strip()
            return ScheduleFireDecision(
                allowed=False,
                deny_code=code or "workflow_schedule_denied",
                transient=False,
            )

        if resp.status_code != 200 or not isinstance(body, Mapping):
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_failed",
                transient=True,
            )
        if (
            not ("success" in body or "ok" in body)
            or body.get("success", True) is not True
            or body.get("ok", True) is not True
            or body.get("error")
        ):
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_failed",
                transient=True,
            )
        data = body.get("data")
        if not isinstance(data, Mapping) or not isinstance(data.get("allowed"), bool):
            return ScheduleFireDecision(
                allowed=False,
                deny_code="workflow_schedule_verification_failed",
                transient=True,
            )
        if data["allowed"] is True:
            resp_org = str(data.get("organization_id") or "").strip()
            if resp_org and resp_org != org_id:
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_scope_mismatch",
                    transient=False,
                )
            resp_wf = str(data.get("workflow_id") or "").strip()
            if resp_wf != workflow_id:
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_scope_mismatch",
                    transient=False,
                )
            resp_ver = data.get("workflow_version")
            if (
                isinstance(resp_ver, bool)
                or not isinstance(resp_ver, int)
                or resp_ver != workflow_version
            ):
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_scope_mismatch",
                    transient=False,
                )
            resp_sched = str(data.get("schedule_task_id") or "").strip()
            if resp_sched != resolved_schedule_task_id:
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_scope_mismatch",
                    transient=False,
                )
            org_required_raw = data.get("org_result_review_required")
            if not isinstance(org_required_raw, bool):
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_verification_failed",
                    transient=True,
                )
            raw_grants = data.get("step_mcp_grants")
            if raw_grants is not None and not isinstance(raw_grants, Mapping):
                return ScheduleFireDecision(
                    allowed=False,
                    deny_code="workflow_schedule_grants_invalid",
                    transient=False,
                )
            return ScheduleFireDecision(
                allowed=True,
                org_result_review_required=org_required_raw,
                target_session_date=str(data.get("target_session_date") or "").strip(),
                step_mcp_grants=dict(raw_grants) if isinstance(raw_grants, Mapping) else None,
            )
        deny_code = str(data.get("deny_code") or "").strip() or "workflow_schedule_denied"
        return ScheduleFireDecision(allowed=False, deny_code=deny_code, transient=False)


def validate_fresh_step_mcp_grants(
    raw_grants: Mapping[str, Any] | None,
    *,
    required_step_ids: set[str] | frozenset[str] = frozenset(),
    workflow_step_ids: set[str] | frozenset[str] = frozenset(),
    now_utc: datetime | None = None,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Validate fresh step_mcp_grants from Control: scope, step IDs, and expiration."""
    current_utc = now_utc or datetime.now(UTC)
    if raw_grants is None:
        if required_step_ids:
            return {}, "workflow_schedule_grants_invalid"
        return {}, None
    if not isinstance(raw_grants, Mapping):
        return {}, "workflow_schedule_grants_invalid"
    validated: dict[str, dict[str, Any]] = {}
    for raw_step_id, raw_entry in raw_grants.items():
        step_id = str(raw_step_id or "").strip()
        if not step_id or not isinstance(raw_entry, Mapping):
            return {}, "workflow_schedule_grants_invalid"
        if workflow_step_ids and step_id not in workflow_step_ids:
            return {}, "workflow_schedule_grants_invalid"
        inner_step_id = str(raw_entry.get("step_id") or "").strip()
        if inner_step_id and inner_step_id != step_id:
            return {}, "workflow_schedule_grants_invalid"
        grant_token = str(raw_entry.get("grant") or "").strip()
        if not grant_token or any(ch.isspace() for ch in grant_token):
            return {}, "workflow_schedule_grants_invalid"
        expires_at_raw = str(raw_entry.get("expires_at") or "").strip()
        if expires_at_raw:
            try:
                exp_dt = datetime.fromisoformat(expires_at_raw.replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=UTC)
            except ValueError:
                return {}, "workflow_schedule_grants_invalid"
            if exp_dt <= current_utc:
                return {}, "workflow_schedule_grants_invalid"
        allowed_tools = raw_entry.get("allowed_tools")
        if allowed_tools is not None and not isinstance(allowed_tools, (list, tuple)):
            return {}, "workflow_schedule_grants_invalid"
        validated[step_id] = dict(raw_entry)
    for req_step in required_step_ids:
        if req_step not in validated:
            return {}, "workflow_schedule_grants_invalid"
    return validated, None


def schedule_binding_from_context(
    ctx: Mapping[str, Any],
    *,
    fallback_runtime_team_id: str = "",
    fallback_run_id: str = "",
) -> tuple[str, dict[str, Any]]:
    """Build (schedule_task_id, binding) for live Control reauthorization from run context."""
    schedule_task_id = str(ctx.get("schedule_task_id") or ctx.get("schedule_id") or "").strip()
    org_id = str(ctx.get("organization_id") or ctx.get("org_id") or "").strip()
    scheduled_for = str(ctx.get("scheduled_at") or ctx.get("scheduled_for") or "").strip()
    run_id = str(fallback_run_id or ctx.get("run_id") or "").strip()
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
        "scheduled_for": scheduled_for,
        "run_id": run_id,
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

    def __init__(
        self,
        platform: Any,
        *,
        schedule_fire_verifier: Any = None,
        completed_cache_max_entries: int = _DEFAULT_COMPLETED_CACHE_MAX_ENTRIES,
        completed_cache_ttl_seconds: float = _DEFAULT_COMPLETED_CACHE_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ):
        self.platform = platform
        self.schedule_fire_verifier = schedule_fire_verifier
        self._default_verifier = ControlWorkflowScheduleVerifier()
        self._lock = threading.Lock()
        self._completed_cache_max_entries = max(1, int(completed_cache_max_entries))
        self._completed_cache_ttl_seconds = max(1.0, float(completed_cache_ttl_seconds))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._in_flight: dict[tuple[str, str], dict[str, Any]] = {}
        self._dispatched: OrderedDict[tuple[str, str], tuple[float, dict[str, Any], bool]] = (
            OrderedDict()
        )
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    def _prune_completed_cache_locked(self, now: float) -> None:
        cutoff = now - self._completed_cache_ttl_seconds
        expired = [k for k, (ts, _ev, _reconciled) in self._dispatched.items() if ts <= cutoff]
        for key in expired:
            self._dispatched.pop(key, None)
        while len(self._dispatched) > self._completed_cache_max_entries:
            self._dispatched.popitem(last=False)

    def _finish_in_flight(
        self,
        dedupe_key: tuple[str, str] | None,
        *,
        cache_event: dict[str, Any] | None = None,
        status_reconciled: bool = True,
    ) -> None:
        if dedupe_key is None:
            return
        now = float(self._clock())
        with self._lock:
            self._in_flight.pop(dedupe_key, None)
            if cache_event is not None:
                self._dispatched[dedupe_key] = (now, cache_event, status_reconciled)
                self._dispatched.move_to_end(dedupe_key)
                self._prune_completed_cache_locked(now)

    async def _authorize_schedule_fire(
        self,
        *,
        schedule_task_id: str,
        validated_binding: Mapping[str, Any],
        scheduled_for: str = "",
        run_id: str = "",
    ) -> ScheduleFireDecision:
        call_binding = dict(validated_binding)
        resolved_sf = str(scheduled_for or call_binding.get("scheduled_for") or "").strip()
        resolved_rid = str(run_id or call_binding.get("run_id") or "").strip()
        if resolved_sf:
            call_binding["scheduled_for"] = resolved_sf
        if resolved_rid:
            call_binding["run_id"] = resolved_rid
        verifier = self.schedule_fire_verifier
        if verifier is not None:
            try:
                target_fn = None
                if hasattr(verifier, "authorize_fire") and callable(verifier.authorize_fire):
                    target_fn = verifier.authorize_fire
                elif callable(verifier):
                    target_fn = verifier
                else:
                    return ScheduleFireDecision(
                        allowed=False,
                        deny_code="workflow_schedule_verification_unavailable",
                        transient=False,
                    )
                call_kwargs: dict[str, Any] = {
                    "schedule_task_id": schedule_task_id,
                    "binding": call_binding,
                }
                try:
                    sig = inspect.signature(target_fn)
                    accepts_varkw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                    if accepts_varkw or "scheduled_for" in sig.parameters:
                        call_kwargs["scheduled_for"] = resolved_sf
                    if accepts_varkw or "run_id" in sig.parameters:
                        call_kwargs["run_id"] = resolved_rid
                except (TypeError, ValueError):
                    pass
                raw = target_fn(**call_kwargs)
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
    ) -> bool:
        if not board or scheduled_epoch is None:
            return True
        try:
            with kanban_connection(board) as conn:
                update_workflow_schedule_occurrence(
                    conn,
                    schedule_task_id,
                    scheduled_epoch,
                    status=status,
                    error_code=error_code,
                )
            return True
        except Exception:
            logger.warning(
                "Unable to update scheduled workflow occurrence status; leaving for reconciliation",
                extra={
                    "event": "scheduled_workflow_occurrence_status_write_failed",
                    "schedule_task_id": schedule_task_id,
                    "target_status": status,
                },
            )
            return False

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
            except (StoreError, sqlite3.Error, OSError) as exc:
                raise _RunLookupUnavailableError("admission_store_unavailable") from exc
        repository = getattr(team_runs, "repository", None)
        if repository is not None and callable(getattr(repository, "get_team_run", None)):
            try:
                return repository.get_team_run(runtime_team_id, run_id)
            except StoreError as exc:
                if getattr(exc, "status", None) == 404 or getattr(exc, "code", "") in {
                    "team_run_not_found",
                    "not_found",
                }:
                    return None
                raise _RunLookupUnavailableError("team_run_store_unavailable") from exc
            except (sqlite3.Error, OSError) as exc:
                raise _RunLookupUnavailableError("team_run_store_unavailable") from exc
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
        event: dict[str, Any] | None = None,
    ) -> None:
        team_runs = self.platform.team_runs
        run_exec_ctx = (
            dict(run_body.get("execution_context"))
            if isinstance(run_body.get("execution_context"), Mapping)
            else None
        )

        async def _start(wait_for_completion: bool = False) -> dict[str, Any] | None:
            should_cache = False
            status_reconciled = True
            try:
                try:
                    existing = self._existing_dispatched_run(runtime_team_id, run_id)
                except _RunLookupUnavailableError:
                    logger.warning(
                        "Scheduled workflow run-existence lookup unavailable; deferring recovery: run_id=%s",
                        run_id,
                    )
                    return None
                if existing is not None:
                    status_ok = self._record_occurrence_status(
                        board,
                        schedule_task_id,
                        scheduled_epoch,
                        status="dispatched",
                    )
                    should_cache = True
                    status_reconciled = status_ok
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
                    status_ok = self._record_occurrence_status(
                        board,
                        schedule_task_id,
                        scheduled_epoch,
                        status="failed",
                        error_code=error_code,
                    )
                    should_cache = True
                    status_reconciled = status_ok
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
                except ServiceError as exc:
                    error_code = str(getattr(exc, "code", "") or "schedule_dispatch_failed")
                    if (
                        getattr(exc, "status", None) == 503
                        or error_code in _TRANSIENT_DISPATCH_ERROR_CODES
                    ):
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
                    status_ok = self._record_occurrence_status(
                        board,
                        schedule_task_id,
                        scheduled_epoch,
                        status="failed",
                        error_code=error_code,
                    )
                    should_cache = True
                    status_reconciled = status_ok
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
                    status_ok = self._record_occurrence_status(
                        board,
                        schedule_task_id,
                        scheduled_epoch,
                        status="failed",
                        error_code="schedule_dispatch_failed",
                    )
                    should_cache = True
                    status_reconciled = status_ok
                    logger.warning(
                        "Scheduled workflow dispatch failed: run_id=%s error=%s",
                        run_id,
                        type(exc).__name__,
                    )
                    return None

                # Run has ALREADY started successfully: never emit run.failed if status write fails!
                status_ok = self._record_occurrence_status(
                    board,
                    schedule_task_id,
                    scheduled_epoch,
                    status="dispatched",
                )
                should_cache = True
                status_reconciled = status_ok
                if wait_for_completion:
                    active = team_runs._active.get(str(record["id"]))
                    if active is not None and active.task is not None:
                        await active.task
                return record
            finally:
                self._finish_in_flight(
                    dedupe_key,
                    cache_event=event if should_cache else None,
                    status_reconciled=status_reconciled,
                )

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        try:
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
                future = asyncio.run_coroutine_threadsafe(
                    _start(wait_for_completion=False), host_loop
                )
                future.result(timeout=30.0)
                return

            asyncio.run(_start(wait_for_completion=True))
        except BaseException:
            self._finish_in_flight(dedupe_key, cache_event=None)
            raise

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
        resolved_run_id = str(run_id or "").strip()
        if not resolved_run_id:
            if scheduled_epoch is not None:
                resolved_run_id = deterministic_schedule_run_id(
                    str(schedule_task_id), scheduled_epoch
                )
            else:
                resolved_run_id = f"wfsched_{occurrence_task_id}"

        now = float(self._clock())
        reconcile_cached_event: dict[str, Any] | None = None
        with self._lock:
            self._prune_completed_cache_locked(now)
            in_flight_ev = self._in_flight.get(dedupe_key)
            if in_flight_ev is not None:
                return in_flight_ev
            cached = self._dispatched.get(dedupe_key)
            if cached is not None:
                self._dispatched.move_to_end(dedupe_key)
                if cached[2]:
                    return cached[1]
                reconcile_cached_event = cached[1]
            else:
                # Atomically reserve in-flight slot before emitting or scheduling dispatch task.
                placeholder_event = {
                    "run_id": resolved_run_id,
                    "event_type": "schedule.fired",
                    "schedule_task_id": str(schedule_task_id),
                    "occurrence_task_id": str(occurrence_task_id),
                }
                self._in_flight[dedupe_key] = placeholder_event

        if reconcile_cached_event is not None:
            # Previously started run whose occurrence status write failed: reconcile status only.
            try:
                existing_run = self._existing_dispatched_run(
                    validated["runtime_team_id"], resolved_run_id
                )
            except _RunLookupUnavailableError:
                return reconcile_cached_event
            if existing_run is not None:
                if self._record_occurrence_status(
                    board,
                    str(schedule_task_id),
                    scheduled_epoch,
                    status="dispatched",
                ):
                    with self._lock:
                        self._dispatched[dedupe_key] = (
                            float(self._clock()),
                            reconcile_cached_event,
                            True,
                        )
            return reconcile_cached_event

        try:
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
                self._in_flight[dedupe_key] = event

            try:
                existing_run = self._existing_dispatched_run(
                    validated["runtime_team_id"], resolved_run_id
                )
            except _RunLookupUnavailableError:
                self._finish_in_flight(dedupe_key, cache_event=None)
                logger.warning(
                    "Scheduled workflow run-existence lookup unavailable; deferring recovery: run_id=%s",
                    resolved_run_id,
                )
                return event

            if existing_run is not None:
                status_ok = self._record_occurrence_status(
                    board,
                    str(schedule_task_id),
                    scheduled_epoch,
                    status="dispatched",
                )
                self._finish_in_flight(dedupe_key, cache_event=event if status_ok else None)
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
                event=event,
            )
            return event
        except BaseException:
            self._finish_in_flight(dedupe_key, cache_event=None)
            raise
