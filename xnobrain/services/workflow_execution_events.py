"""Unified execution event emitter and state projection for Brain Board & Workflows (R2)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from ..models.workflow_execution import (
    RUN_EVENT_SCHEMA_VERSION,
    WORKFLOW_EXECUTION_CONTRACT_VERSION,
    ExecutionContext,
)
from ..repositories.workflow_execution import WorkflowExecutionRepository
from .base import iso

_CURRENT_KANBAN_ATTEMPT_ID: ContextVar[str | None] = ContextVar(
    "xnobrain_current_kanban_attempt_id", default=None
)


@contextmanager
def kanban_attempt_id_scope(attempt_id: str | None) -> Iterator[None]:
    """Bind Control's actual Kanban task attempt_id for synchronous event callbacks."""
    cleaned = str(attempt_id or "").strip() or None
    token = _CURRENT_KANBAN_ATTEMPT_ID.set(cleaned)
    try:
        yield
    finally:
        _CURRENT_KANBAN_ATTEMPT_ID.reset(token)


def current_kanban_attempt_id() -> str | None:
    """Return the active Control Kanban task attempt_id, if bound in this context."""
    return _CURRENT_KANBAN_ATTEMPT_ID.get()


_SAFE_ACCOUNTING_KEYS = frozenset(
    {
        "connection_owner_id",
        "connection_owner_type",
        "connection_id",
        "billing_scope",
        "org_id",
        "organization_id",
        "team_id",
        "project_team_id",
        "workflow_team_id",
        "user_id",
        "actor_kind",
        "delegator_user_id",
        "agent_id",
        "task_id",
        "project_id",
        "project_task_id",
        "context_id",
        "run_id",
        "parent_run_id",
        "workflow_id",
        "logical_request_id",
        "provider",
        "model",
        "tier",
        "capability_version",
    }
)

_SAFE_ERROR_MESSAGES: dict[str, str] = {
    "cancelled": "Execution was canceled",
    "canceled": "Execution was canceled",
    "worker_failed": "Workflow step execution failed",
    "synthesis_failed": "Workflow synthesis failed",
    "dependency_failed": "Skipped because an upstream step failed",
    "interrupted_by_restart": "Execution was interrupted by a service restart",
    "upstream_timeout": "Execution timed out while waiting for an upstream service",
    "internal_error": "Execution failed due to an internal error",
    "document_access_denied": "Document access was denied under the current read policy",
    "document_access_revoked": "Document access was revoked before delivery",
    "document_access_verification_failed": "Document access verification failed",
    "permission_revoked": "Caller permissions were revoked before delivery",
    "permission_verification_unavailable": "Live permission verification is unavailable",
    "destination_unconfirmed": "External destination did not confirm receipt",
    "delivery_failed": "External delivery failed",
    "reconciled_not_delivered": "Reconciliation confirmed the action was not delivered",
    "approval_rejected": "Delivery was blocked because the approval was rejected",
    "approval_revision_requested": "Delivery was blocked pending requested revisions",
    "review_policy_missing": "Review policy could not be verified during recovery",
    "review_intent_missing": "Review intent could not be verified after restart recovery",
    "reauthorization_required": "Fresh authorization is required before resuming this execution",
    "workflow_schedule_grants_invalid": "Scheduled workflow grants failed verification",
    "test_run_failed": "Workflow test run failed",
    "test_run_timeout": "Workflow test run timed out",
}


def canonical_run_kind(raw: Any, *, trigger: str | None = None) -> str:
    """Normalize run_kind to the Contract 02 §2.2 enum: manual | schedule | test | retry."""
    value = str(raw or "").strip().casefold()
    if value == "test":
        return "test"
    if value == "retry":
        return "retry"
    if value in {"schedule", "scheduled"}:
        return "schedule"
    if value in {"manual", "real"}:
        if str(trigger or "").strip().casefold() == "schedule":
            return "schedule"
        if str(trigger or "").strip().casefold() == "retry":
            return "retry"
        if str(trigger or "").strip().casefold() == "test":
            return "test"
        return "manual"
    trig = str(trigger or "").strip().casefold()
    if trig in {"schedule", "test", "retry"}:
        return trig
    return "manual"


def canonical_status(raw: Any) -> str:
    """Normalize execution status for run_event.v1 while preserving canonical spellings."""
    value = str(raw or "").strip().casefold()
    if value == "cancelled":
        return "canceled"
    if value == "pending":
        return "queued"
    if value == "unconfirmed":
        return "uncertain"
    return value or "queued"


def canonical_delivery_status(raw: Any, *, is_test_run: bool = False) -> str:
    """Map internal delivery states to Contract 02 §4.2 enum."""
    value = str(raw or "").strip().casefold()
    if value in {"", "not_required", "not_applicable", "none"}:
        return "not_applicable"
    if value == "unconfirmed":
        return "uncertain"
    if value == "dry_run":
        return "blocked" if is_test_run else "not_applicable"
    if value in {"blocked", "pending", "delivered", "failed", "uncertain"}:
        return value
    return "blocked"


def normalize_digest(value: str | None) -> str | None:
    """Ensure sha256 digests carry the canonical 'sha256:' prefix in run_event.v1."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("sha256:"):
        return text
    return f"sha256:{text}"


def safe_error_object(
    error_code: str | None, error_message: str | None = None
) -> dict[str, str] | None:
    """Build a user-safe run_event.v1 error object with zero secrets or stack traces."""
    code = str(error_code or "").strip()
    if not code:
        return None
    message = _SAFE_ERROR_MESSAGES.get(code)
    if not message:
        cleaned = str(error_message or "").strip()
        if cleaned and len(cleaned) <= 240 and "\n" not in cleaned and "Traceback" not in cleaned:
            message = cleaned
        else:
            message = "Execution failed"
    return {"code": code, "message": message}


def sanitize_accounting_context(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Keep only whitelisted F1 billing/correlation metadata; never secrets or prompts."""
    if not isinstance(raw, Mapping):
        return None
    cleaned = {
        str(key): value
        for key, value in raw.items()
        if str(key) in _SAFE_ACCOUNTING_KEYS and value is not None
    }
    return cleaned or None


def normalize_execution_context(
    raw: ExecutionContext | Mapping[str, Any] | None,
    *,
    default_team_id: str | None = None,
    default_run_kind: str = "manual",
    default_trigger: str = "manual",
) -> dict[str, Any]:
    """Normalize an optional execution context dict/model into a plain dictionary."""
    if isinstance(raw, ExecutionContext):
        ctx = raw.model_dump()
    elif isinstance(raw, Mapping):
        ctx = ExecutionContext.model_validate(raw).model_dump()
    else:
        ctx = ExecutionContext(run_kind=default_run_kind, trigger=default_trigger).model_dump()
    if not ctx.get("team_id") and default_team_id:
        ctx["team_id"] = str(default_team_id)
    if not ctx.get("attempt_id"):
        ctx["attempt_id"] = f"att_{uuid.uuid4().hex}"
    ctx["run_kind"] = canonical_run_kind(ctx.get("run_kind"), trigger=ctx.get("trigger"))
    is_scheduled = (
        ctx["run_kind"] == "schedule" or ctx.get("execution_kind") == "workflow_run_schedule"
    )
    if is_scheduled and ctx.get("actor_kind") is None:
        ctx["actor_kind"] = "schedule" if not ctx.get("actor_id") else "user"
    elif ctx.get("actor_kind") is None:
        ctx["actor_kind"] = "user"
    if not is_scheduled and not ctx.get("delegator_user_id") and ctx.get("actor_id"):
        ctx["delegator_user_id"] = ctx["actor_id"]
    if ctx.get("binding_id") and not ctx.get("delegation_id"):
        ctx["delegation_id"] = ctx["binding_id"]
    elif ctx.get("delegation_id") and not ctx.get("binding_id"):
        ctx["binding_id"] = ctx["delegation_id"]
    ctx["accounting_context"] = sanitize_accounting_context(ctx.get("accounting_context"))
    return ctx


def _normalize_tools_used(tools_used: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in tools_used or []:
        if not isinstance(item, Mapping):
            continue
        entry = dict(item)
        mcp_conn = entry.get("mcp_connection_id")
        if mcp_conn is None and entry.get("mcp_server") is not None:
            mcp_conn = entry.get("mcp_server")
        entry["mcp_connection_id"] = mcp_conn
        entry.setdefault("skill_id", None)
        entry.setdefault("step_id", None)
        normalized.append(entry)
    return normalized


def _build_actor(state: Mapping[str, Any]) -> dict[str, str | None]:
    run_kind = canonical_run_kind(state.get("run_kind"), trigger=state.get("trigger"))
    is_scheduled = run_kind == "schedule" or state.get("execution_kind") == "workflow_run_schedule"
    user_id = state.get("actor_id") or state.get("actor_user_id")
    delegator_id = (
        state.get("delegator_user_id")
        if is_scheduled
        else (state.get("delegator_user_id") or user_id)
    )
    kind = str(state.get("actor_kind") or "").strip().casefold()
    if kind not in {"user", "schedule"}:
        kind = "schedule" if is_scheduled and not user_id else "user"
    if kind == "schedule":
        return {
            "kind": "schedule",
            "user_id": None,
            "delegator_user_id": str(delegator_id) if delegator_id else None,
        }
    return {
        "kind": "user",
        "user_id": str(user_id) if user_id else None,
        "delegator_user_id": str(delegator_id) if delegator_id else None,
    }


def _build_delivery_gate(
    state: Mapping[str, Any],
    *,
    delivery_status: str | None,
    content_digest: str | None,
    target_digest: str | None = None,
    file_digests: list[str] | None = None,
) -> dict[str, Any] | None:
    is_test = canonical_run_kind(state.get("run_kind"), trigger=state.get("trigger")) == "test"
    raw_status = delivery_status or state.get("delivery_status")
    pending_actions = list(state.get("pending_actions") or [])
    required = bool(
        state.get("result_review") == "required"
        or state.get("org_result_review_required")
        or pending_actions
        or str(raw_status or "")
        in {"blocked", "pending", "delivered", "failed", "uncertain", "unconfirmed", "dry_run"}
    )
    if not required and not state.get("workflow_id"):
        return None
    canon_status = canonical_delivery_status(raw_status, is_test_run=is_test)
    resolved_content = normalize_digest(content_digest or state.get("content_digest"))
    resolved_target = target_digest
    if resolved_target is None and pending_actions:
        resolved_target = pending_actions[0].get("destination_digest")
    resolved_target = normalize_digest(resolved_target)
    raw_files = (
        file_digests
        if file_digests is not None
        else (state.get("artifact_digests") or state.get("file_digests") or [])
    )
    resolved_files = [
        digest for item in raw_files if (digest := normalize_digest(str(item))) is not None
    ]
    return {
        "required": required,
        "status": canon_status,
        "content_digest": resolved_content,
        "target_digest": resolved_target,
        "file_digests": resolved_files,
    }


class WorkflowExecutionEventService:
    """Single source-of-truth execution event stream and run-state store for R2."""

    def __init__(self, repository: WorkflowExecutionRepository):
        self.repository = repository

    def register_run(
        self,
        *,
        run_id: str,
        team_id: str,
        context: Mapping[str, Any],
        workflow_steps: list[Mapping[str, Any]],
        status: str = "pending",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Initialize durable R2 run state for a team/workflow run."""
        now = created_at or iso()
        attempt = int(context.get("attempt") or 1)
        attempt_id = str(context.get("attempt_id") or f"att_{uuid.uuid4().hex}")
        parent_run_id = context.get("parent_run_id")
        previous_attempts: list[dict[str, Any]] = []
        parent_state: dict[str, Any] | None = None
        if parent_run_id:
            root_id = str(parent_run_id).strip()
            parent_state = self.repository.get_run_state(root_id)
            lineage = self.repository.get_lineage(root_id)
            raw_prev = (
                list(lineage.get("attempts") or [])
                if lineage is not None and lineage.get("attempts")
                else list((parent_state or {}).get("attempts") or [])
            )
            seen_prev_ids: set[str] = set()
            for item in raw_prev:
                if not isinstance(item, Mapping):
                    continue
                item_run_id = str(item.get("run_id") or "").strip()
                if item_run_id and (item_run_id == run_id or item_run_id in seen_prev_ids):
                    continue
                if item_run_id:
                    seen_prev_ids.add(item_run_id)
                previous_attempts.append(dict(item))
        org_id = context.get("organization_id") or context.get("org_id")
        actor_id = context.get("actor_user_id") or context.get("actor_id")
        run_kind = canonical_run_kind(context.get("run_kind"), trigger=context.get("trigger"))
        is_scheduled = (
            run_kind == "schedule" or context.get("execution_kind") == "workflow_run_schedule"
        )
        delegator_user_id = (
            context.get("delegator_user_id")
            if is_scheduled
            else (context.get("delegator_user_id") or actor_id)
        )
        attempt_entry = {
            "attempt": attempt,
            "attempt_no": attempt,
            "attempt_id": attempt_id,
            "run_id": run_id,
            "runtime_task_id": context.get("runtime_task_id"),
            "status": status,
            "started_at": None,
            "ended_at": None,
            "error_code": None,
        }
        state = {
            "schema_version": RUN_EVENT_SCHEMA_VERSION,
            "contract_version": WORKFLOW_EXECUTION_CONTRACT_VERSION,
            "run_id": run_id,
            "parent_run_id": parent_run_id,
            "organization_id": org_id,
            "org_id": org_id,
            "team_id": context.get("team_id") or team_id,
            "runtime_team_id": team_id,
            "actor_id": actor_id,
            "actor_user_id": actor_id,
            "actor_kind": context.get("actor_kind")
            or ("schedule" if run_kind == "schedule" and not actor_id else "user"),
            "delegator_user_id": delegator_user_id,
            "project_id": context.get("project_id"),
            "project_task_id": context.get("project_task_id"),
            "delegation_id": context.get("delegation_id") or context.get("binding_id"),
            "binding_id": context.get("binding_id") or context.get("delegation_id"),
            "execution_kind": context.get("execution_kind"),
            "workflow_id": context.get("workflow_id") or team_id,
            "workflow_version": context.get("workflow_version"),
            "market_briefing_required": bool(context.get("market_briefing_required")),
            "target_session_date": context.get("target_session_date"),
            "workflow_version_id": context.get("workflow_version_id"),
            "workflow_name": context.get("workflow_name"),
            "task_id": context.get("task_id"),
            "runtime_task_id": context.get("runtime_task_id"),
            "schedule_id": context.get("schedule_id"),
            "scheduled_at": context.get("scheduled_at"),
            "run_kind": run_kind,
            "trigger": context.get("trigger") or "manual",
            "attempt": attempt,
            "attempt_no": attempt,
            "attempt_id": attempt_id,
            "attempts": [*previous_attempts, attempt_entry],
            "status": status,
            "revision": 0,
            "result_review": context.get("result_review") or "inherit",
            "org_result_review_required": bool(context.get("org_result_review_required", False)),
            "auto_complete_allowed": bool(context.get("auto_complete_allowed", False)),
            "agent_snapshot_id": context.get("agent_snapshot_id"),
            "approved_digest": context.get("approved_digest"),
            "delivery_status": "not_required",
            "approval_id": None,
            "content_digest": None,
            "artifact_digests": list(context.get("file_digests") or []),
            "document_references": list(context.get("document_references") or []),
            "verified_citations": [],
            "pending_actions": [],
            "steps": {
                str(step["id"]): {
                    "id": str(step["id"]),
                    "agent_id": str(step.get("agent_id") or ""),
                    "role": str(step.get("role") or ""),
                    "status": "pending",
                    "tools_used": [],
                    "verified_citations": [],
                    "started_at": None,
                    "ended_at": None,
                    "error_code": None,
                }
                for step in workflow_steps
            },
            "timestamps": {
                "created_at": now,
                "scheduled_at": context.get("scheduled_at"),
                "started_at": None,
                "failed_at": None,
                "result_ready_at": None,
                "completed_at": None,
                "canceled_at": None,
            },
            "accounting_context": sanitize_accounting_context(context.get("accounting_context")),
            "document_access_context": context.get("document_access_context"),
            "created_at": now,
            "updated_at": now,
        }
        saved = self.repository.put_run_state(run_id, state)
        if parent_run_id:
            root_id = str(parent_run_id).strip()
            lineage_doc = self.repository.record_lineage_attempt(root_id, attempt_entry)
            if parent_state is not None:
                updated_parent = dict(parent_state)
                updated_parent["attempts"] = list(lineage_doc.get("attempts") or [])
                self.repository.put_run_state(root_id, updated_parent)
        return saved

    def emit_event(
        self,
        *,
        run_id: str,
        source: str,
        event_type: str,
        status: str,
        revision: int | None = None,
        attempt_no: int | None = None,
        step_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        tools_used: list[dict[str, Any]] | None = None,
        delivery_status: str | None = None,
        approval_id: str | None = None,
        content_digest: str | None = None,
        target_digest: str | None = None,
        file_digests: list[str] | None = None,
        timestamps: Mapping[str, str | None] | None = None,
        context: Mapping[str, Any] | None = None,
        event_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Emit an idempotent, (attempt_no, source_revision)-guarded run_event.v1."""
        now = iso()
        state = self.repository.get_run_state(run_id)
        if state is None:
            ctx = dict(context or {})
            org_id = ctx.get("organization_id") or ctx.get("org_id")
            actor_id = ctx.get("actor_user_id") or ctx.get("actor_id")
            run_kind = canonical_run_kind(ctx.get("run_kind"), trigger=ctx.get("trigger"))
            is_scheduled = (
                run_kind == "schedule" or ctx.get("execution_kind") == "workflow_run_schedule"
            )
            delegator_user_id = (
                ctx.get("delegator_user_id")
                if is_scheduled
                else (ctx.get("delegator_user_id") or actor_id)
            )
            init_attempt = int(attempt_no or ctx.get("attempt_no") or ctx.get("attempt") or 1)
            state = {
                "schema_version": RUN_EVENT_SCHEMA_VERSION,
                "contract_version": WORKFLOW_EXECUTION_CONTRACT_VERSION,
                "run_id": run_id,
                "parent_run_id": ctx.get("parent_run_id"),
                "organization_id": org_id,
                "org_id": org_id,
                "team_id": ctx.get("team_id"),
                "runtime_team_id": ctx.get("runtime_team_id"),
                "actor_id": actor_id,
                "actor_user_id": actor_id,
                "actor_kind": ctx.get("actor_kind")
                or ("schedule" if run_kind == "schedule" and not actor_id else "user"),
                "delegator_user_id": delegator_user_id,
                "project_id": ctx.get("project_id"),
                "project_task_id": ctx.get("project_task_id"),
                "workflow_id": ctx.get("workflow_id"),
                "workflow_version": ctx.get("workflow_version"),
                "workflow_version_id": ctx.get("workflow_version_id"),
                "workflow_name": ctx.get("workflow_name"),
                "task_id": ctx.get("task_id"),
                "runtime_task_id": ctx.get("runtime_task_id"),
                "run_kind": run_kind,
                "trigger": ctx.get("trigger") or "manual",
                "attempt": init_attempt,
                "attempt_no": init_attempt,
                "attempt_id": str(ctx.get("attempt_id") or f"att_{uuid.uuid4().hex}"),
                "attempts": [],
                "status": status,
                "revision": 0,
                "result_review": ctx.get("result_review") or "inherit",
                "org_result_review_required": bool(ctx.get("org_result_review_required", False)),
                "auto_complete_allowed": bool(ctx.get("auto_complete_allowed", False)),
                "delivery_status": delivery_status or "not_required",
                "approval_id": approval_id,
                "content_digest": content_digest,
                "artifact_digests": list(file_digests or ctx.get("file_digests") or []),
                "pending_actions": [],
                "steps": {},
                "timestamps": {
                    "created_at": now,
                    "scheduled_at": ctx.get("scheduled_at"),
                    "started_at": None,
                    "failed_at": None,
                    "result_ready_at": None,
                    "completed_at": None,
                    "canceled_at": None,
                },
                "accounting_context": sanitize_accounting_context(ctx.get("accounting_context")),
                "created_at": now,
                "updated_at": now,
            }

        current_attempt = int(state.get("attempt_no") or state.get("attempt") or 1)
        event_attempt = int(attempt_no) if attempt_no is not None else current_attempt
        current_rev = int(state.get("revision") or 0)
        next_rev = int(revision) if revision is not None else current_rev + 1
        # Guard against out-of-order/stale updates using (attempt_no, source_revision).
        is_stale = (event_attempt, next_rev) < (current_attempt, current_rev)

        merged_timestamps = dict(state.get("timestamps") or {})
        if timestamps:
            for key, value in timestamps.items():
                if value is not None:
                    merged_timestamps[key] = value
        canon_status = canonical_status(status)
        if canon_status in {"running", "retrying"} and not merged_timestamps.get("started_at"):
            merged_timestamps["started_at"] = now
        elif canon_status == "failed" and not merged_timestamps.get("failed_at"):
            merged_timestamps["failed_at"] = now
        elif canon_status in {"awaiting_review", "awaiting_check"} and not merged_timestamps.get(
            "result_ready_at"
        ):
            merged_timestamps["result_ready_at"] = now
        elif canon_status == "completed" and not merged_timestamps.get("completed_at"):
            merged_timestamps["completed_at"] = now
        elif canon_status == "canceled" and not merged_timestamps.get("canceled_at"):
            merged_timestamps["canceled_at"] = now

        ended_at = (
            merged_timestamps.get("completed_at")
            or merged_timestamps.get("failed_at")
            or merged_timestamps.get("canceled_at")
            if canon_status in {"completed", "failed", "canceled", "awaiting_check"}
            else None
        )
        if canon_status == "awaiting_check" and ended_at is None:
            ended_at = merged_timestamps.get("result_ready_at") or now

        status_at = (
            merged_timestamps.get("scheduled_at")
            if canon_status == "scheduled"
            else merged_timestamps.get("started_at")
            if canon_status in {"running", "retrying"}
            else merged_timestamps.get("failed_at")
            if canon_status == "failed"
            else merged_timestamps.get("result_ready_at")
            if canon_status in {"awaiting_review", "awaiting_check"}
            else merged_timestamps.get("completed_at")
            if canon_status == "completed"
            else merged_timestamps.get("canceled_at")
            if canon_status == "canceled"
            else merged_timestamps.get("created_at")
        ) or now

        normalized_tools = _normalize_tools_used(tools_used)
        organization_id = state.get("organization_id") or state.get("org_id")
        actor = _build_actor(state)
        canon_run_kind = canonical_run_kind(state.get("run_kind"), trigger=state.get("trigger"))
        trigger_kind = str(state.get("trigger") or "manual")
        delivery_gate = _build_delivery_gate(
            state,
            delivery_status=delivery_status,
            content_digest=content_digest,
            target_digest=target_digest,
            file_digests=file_digests,
        )
        error_obj = safe_error_object(error_code, error_message)

        resolved_attempt_id = str(
            (context or {}).get("attempt_id") or state.get("attempt_id") or ""
        ).strip()
        resolved_event_id = event_id or (
            f"evt:{run_id}:{event_attempt}:{next_rev}:{event_type}"
            + (f":{step_id}" if step_id else "")
        )
        event_payload = {
            # Canonical run_event.v1 envelope (Contract 02 §2.1)
            "schema_version": RUN_EVENT_SCHEMA_VERSION,
            "event_id": resolved_event_id,
            "source": "runtime",
            "source_revision": next_rev,
            "emitted_at": now,
            "organization_id": organization_id,
            "team_id": state.get("team_id"),
            "runtime_team_id": state.get("runtime_team_id"),
            "project_id": state.get("project_id"),
            "project_task_id": state.get("project_task_id"),
            "actor": actor,
            "actor_kind": actor["kind"],
            "delegator_user_id": actor["delegator_user_id"],
            "run_kind": canon_run_kind,
            "workflow_id": state.get("workflow_id"),
            "workflow_version": state.get("workflow_version"),
            "workflow_name": state.get("workflow_name"),
            "task_id": state.get("task_id"),
            "runtime_task_id": state.get("runtime_task_id"),
            "run_id": run_id,
            "step_id": step_id,
            "attempt_id": resolved_attempt_id,
            "attempt_no": event_attempt,
            "status": canon_status,
            "status_at": status_at,
            "scheduled_at": merged_timestamps.get("scheduled_at"),
            "started_at": merged_timestamps.get("started_at"),
            "ended_at": ended_at,
            "tools_used": normalized_tools,
            "delivery_gate": delivery_gate,
            "error": error_obj,
            # K2 / K5 / F1 / legacy R2 compatibility fields
            "contract_version": WORKFLOW_EXECUTION_CONTRACT_VERSION,
            "event_source": source,
            "event_type": event_type,
            "org_id": organization_id,
            "actor_id": actor["user_id"],
            "actor_user_id": actor["user_id"],
            "workflow_version_id": state.get("workflow_version_id"),
            "version": state.get("workflow_version"),
            "parent_run_id": state.get("parent_run_id"),
            "attempt": event_attempt,
            "revision": next_rev,
            "trigger": trigger_kind,
            "trigger_kind": trigger_kind,
            "occurred_at": now,
            "finished_at": ended_at,
            "timestamps": merged_timestamps,
            "error_code": error_code,
            "delivery_status": delivery_status or state.get("delivery_status"),
            "approval_id": approval_id or state.get("approval_id"),
            "content_digest": normalize_digest(content_digest or state.get("content_digest")),
            "auto_complete_allowed": bool(state.get("auto_complete_allowed", False)),
            "accounting_context": state.get("accounting_context"),
            "root_run_id": str(state.get("parent_run_id") or run_id),
        }
        meta = dict(metadata or {})
        for opt_key in (
            "root_run_id",
            "agent_snapshot_id",
            "actual_model",
            "evidence_refs",
            "artifact_refs",
            "session_date",
            "parent_attempt_id",
            "outcome",
            "briefing_validation",
        ):
            val = meta.get(opt_key)
            if val is None and opt_key in state:
                val = state.get(opt_key)
            if val is not None:
                event_payload[opt_key] = val
        persisted, inserted = self.repository.append_event(event_payload)
        if not is_stale:
            if event_attempt > current_attempt:
                state["attempt"] = event_attempt
                state["attempt_no"] = event_attempt
                if resolved_attempt_id:
                    state["attempt_id"] = resolved_attempt_id
                state["revision"] = next_rev
            else:
                state["revision"] = max(current_rev, next_rev)
                if resolved_attempt_id and not state.get("attempt_id"):
                    state["attempt_id"] = resolved_attempt_id
            state["timestamps"] = merged_timestamps
            state["updated_at"] = now
            if step_id:
                steps_map = dict(state.get("steps") or {})
                step_entry = dict(steps_map.get(step_id) or {"id": step_id, "tools_used": []})
                step_entry["status"] = canon_status
                if canon_status == "running" and not step_entry.get("started_at"):
                    step_entry["started_at"] = now
                if canon_status in {"completed", "failed", "canceled"}:
                    step_entry["ended_at"] = now
                if error_code is not None:
                    step_entry["error_code"] = error_code
                if normalized_tools:
                    existing_ids = {
                        str(item.get("id")) for item in step_entry.get("tools_used") or []
                    }
                    merged_tools = list(step_entry.get("tools_used") or [])
                    for item in normalized_tools:
                        if str(item.get("id")) not in existing_ids:
                            merged_tools.append(item)
                            existing_ids.add(str(item.get("id")))
                    step_entry["tools_used"] = merged_tools
                steps_map[step_id] = step_entry
                state["steps"] = steps_map
            else:
                state["status"] = status
                state["last_event_type"] = event_type
                if error_code is not None:
                    state["error_code"] = error_code
                if delivery_status is not None:
                    state["delivery_status"] = delivery_status
                if approval_id is not None:
                    state["approval_id"] = approval_id
                if content_digest is not None:
                    state["content_digest"] = content_digest
                self._sync_latest_attempt(state, status=status, error_code=error_code, now=now)
            self.repository.put_run_state(run_id, state)
            if not step_id and state.get("parent_run_id"):
                root_id = str(state["parent_run_id"]).strip()
                if root_id and root_id != run_id:
                    lineage_doc = self.repository.update_lineage_attempt(
                        root_id,
                        run_id,
                        status=status,
                        started_at=merged_timestamps.get("started_at"),
                        ended_at=ended_at,
                        error_code=error_code,
                    )
                    root_state = self.repository.get_run_state(root_id)
                    if root_state is not None and lineage_doc is not None:
                        updated_root = dict(root_state)
                        updated_root["attempts"] = list(lineage_doc.get("attempts") or [])
                        self.repository.put_run_state(root_id, updated_root)
        return persisted, inserted

    @staticmethod
    def _sync_latest_attempt(
        state: dict[str, Any], *, status: str, error_code: str | None, now: str
    ) -> None:
        attempts = list(state.get("attempts") or [])
        if not attempts:
            return
        latest = dict(attempts[-1])
        latest["status"] = status
        if status == "running" and not latest.get("started_at"):
            latest["started_at"] = now
        if status in {
            "completed",
            "failed",
            "cancelled",
            "canceled",
            "awaiting_review",
            "awaiting_check",
        }:
            latest["ended_at"] = now
        if error_code is not None:
            latest["error_code"] = error_code
        attempts[-1] = latest
        state["attempts"] = attempts

    def emit_delivery_event(
        self,
        *,
        run_state: Mapping[str, Any],
        event_type: str,
        status: str,
        delivery_status: str,
        approval_id: str | None,
        error_code: str | None,
    ) -> tuple[dict[str, Any], bool]:
        """Emit a delivery gate event linked to a run."""
        return self.emit_event(
            run_id=str(run_state["run_id"]),
            source="delivery_gate",
            event_type=event_type,
            status=status,
            delivery_status=delivery_status,
            approval_id=approval_id,
            content_digest=run_state.get("content_digest"),
            error_code=error_code,
        )

    def emit_schedule_event(
        self,
        *,
        schedule_task_id: str,
        occurrence_task_id: str,
        recurrence: str,
        scheduled_for: str,
        org_id: str | None = None,
        team_id: str | None = None,
        workflow_id: str | None = None,
        workflow_version: int | None = None,
        workflow_name: str | None = None,
        actor_id: str | None = None,
        delegator_user_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Emit a canonical run_event.v1 schedule firing event (B2.1/BB-02)."""
        run_id = f"sched_{occurrence_task_id}"
        event_id = f"evt:schedule:{schedule_task_id}:{occurrence_task_id}:{scheduled_for}"
        return self.emit_event(
            run_id=run_id,
            source="schedule",
            event_type="schedule.fired",
            status="queued" if recurrence == "interval" else "scheduled",
            event_id=event_id,
            timestamps={"scheduled_at": scheduled_for},
            context={
                "organization_id": org_id,
                "org_id": org_id,
                "team_id": team_id,
                "actor_id": actor_id,
                "actor_kind": "schedule" if not actor_id else "user",
                "delegator_user_id": delegator_user_id or actor_id,
                "workflow_id": workflow_id,
                "workflow_version": workflow_version,
                "workflow_name": workflow_name,
                "task_id": occurrence_task_id,
                "runtime_task_id": occurrence_task_id,
                "schedule_id": schedule_task_id,
                "scheduled_at": scheduled_for,
                "run_kind": "schedule",
                "trigger": "schedule",
                "attempt": 1,
                "attempt_id": f"att_{occurrence_task_id}_1",
            },
        )

    def emit_kanban_task_event(
        self,
        *,
        task_id: str,
        runtime_task_id: str | None = None,
        status: str,
        event_type: str | None = None,
        run_id: str | None = None,
        attempt: int = 1,
        attempt_id: str | None = None,
        org_id: str | None = None,
        team_id: str | None = None,
        actor_id: str | None = None,
        delegator_user_id: str | None = None,
        workflow_id: str | None = None,
        workflow_version: int | None = None,
        workflow_name: str | None = None,
        run_kind: str = "manual",
        trigger: str = "manual",
        error_code: str | None = None,
        scheduled_at: str | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        event_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Emit a canonical run_event.v1 for real Kanban task execution via dispatcher."""
        resolved_run_id = run_id or f"task_{task_id}"
        resolved_runtime_task_id = runtime_task_id or task_id
        canon_status = canonical_status(status)
        resolved_event_type = event_type or f"task.{canon_status}"
        resolved_attempt = max(1, int(attempt or 1))
        resolved_attempt_id = (
            str(attempt_id or "").strip()
            or current_kanban_attempt_id()
            or f"att_{task_id}_{resolved_attempt}"
        )
        timestamps: dict[str, str | None] = {}
        if scheduled_at:
            timestamps["scheduled_at"] = scheduled_at
        if started_at:
            timestamps["started_at"] = started_at
        if ended_at:
            if canon_status == "failed":
                timestamps["failed_at"] = ended_at
            elif canon_status == "canceled":
                timestamps["canceled_at"] = ended_at
            elif canon_status in {"awaiting_check", "awaiting_review"}:
                timestamps["result_ready_at"] = ended_at
            elif canon_status == "completed":
                timestamps["completed_at"] = ended_at
        return self.emit_event(
            run_id=resolved_run_id,
            source="kanban_task",
            event_type=resolved_event_type,
            status=canon_status,
            attempt_no=resolved_attempt,
            error_code=error_code,
            timestamps=timestamps or None,
            event_id=event_id,
            context={
                "organization_id": org_id,
                "org_id": org_id,
                "team_id": team_id,
                "actor_id": actor_id,
                "actor_kind": "schedule"
                if canonical_run_kind(run_kind, trigger=trigger) == "schedule" and not actor_id
                else "user",
                "delegator_user_id": delegator_user_id or actor_id,
                "workflow_id": workflow_id,
                "workflow_version": workflow_version,
                "workflow_name": workflow_name,
                "task_id": task_id,
                "runtime_task_id": resolved_runtime_task_id,
                "run_kind": canonical_run_kind(run_kind, trigger=trigger),
                "trigger": trigger,
                "attempt": resolved_attempt,
                "attempt_id": resolved_attempt_id,
                "scheduled_at": scheduled_at,
            },
        )

    def emit_task_retry_event(
        self,
        *,
        task_id: str,
        previous_runtime_task_id: str,
        new_runtime_task_id: str,
        attempt: int,
        attempt_id: str | None = None,
        org_id: str | None = None,
        team_id: str | None = None,
        actor_id: str | None = None,
        delegator_user_id: str | None = None,
        workflow_id: str | None = None,
        workflow_version: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Emit retry lineage event when a Brain task retries with a new runtime_task_id (BB-02)."""
        run_id = f"task_{task_id}"
        resolved_attempt_id = str(attempt_id or "").strip() or f"att_{task_id}_{attempt}"
        state = self.repository.get_run_state(run_id)
        if state is not None:
            state["runtime_task_id"] = new_runtime_task_id
            state["attempt"] = int(attempt)
            state["attempt_no"] = int(attempt)
            state["attempt_id"] = resolved_attempt_id
            state["run_kind"] = "retry"
            state["trigger"] = "retry"
            attempts = list(state.get("attempts") or [])
            attempts.append(
                {
                    "attempt": int(attempt),
                    "attempt_no": int(attempt),
                    "attempt_id": resolved_attempt_id,
                    "run_id": run_id,
                    "previous_runtime_task_id": previous_runtime_task_id,
                    "runtime_task_id": new_runtime_task_id,
                    "status": "retrying",
                    "started_at": iso(),
                    "ended_at": None,
                    "error_code": None,
                }
            )
            state["attempts"] = attempts
            self.repository.put_run_state(run_id, state)
        return self.emit_event(
            run_id=run_id,
            source="kanban_task",
            event_type="run.retry_started",
            status="retrying",
            attempt_no=int(attempt),
            event_id=f"evt:retry:{task_id}:{attempt}:{new_runtime_task_id}",
            context={
                "organization_id": org_id,
                "org_id": org_id,
                "team_id": team_id,
                "actor_id": actor_id,
                "delegator_user_id": delegator_user_id or actor_id,
                "workflow_id": workflow_id,
                "workflow_version": workflow_version,
                "task_id": task_id,
                "runtime_task_id": new_runtime_task_id,
                "run_kind": "retry",
                "trigger": "retry",
                "attempt": int(attempt),
                "attempt_id": resolved_attempt_id,
            },
        )

    def list_events(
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
    ) -> dict[str, Any]:
        """Recovery/reconciliation read endpoint payload."""
        events = self.repository.list_events(
            after_sequence=after_sequence,
            limit=limit,
            org_id=org_id,
            team_id=team_id,
            workflow_id=workflow_id,
            run_id=run_id,
            task_id=task_id,
            include_test=include_test,
        )
        next_sequence = int(events[-1]["sequence"]) if events else max(0, int(after_sequence or 0))
        return {
            "schema_version": RUN_EVENT_SCHEMA_VERSION,
            "contract_version": WORKFLOW_EXECUTION_CONTRACT_VERSION,
            "events": events,
            "next_sequence": next_sequence,
            "latest_sequence": self.repository.last_sequence(),
            "has_more": len(events) >= max(1, min(500, int(limit or 100))),
        }

    def get_run_state(self, run_id: str) -> dict[str, Any] | None:
        return self.repository.get_run_state(run_id)

    def get_lineage(self, root_run_id: str) -> dict[str, Any] | None:
        return self.repository.get_lineage(root_run_id)

    def list_lineage_run_states(self, root_run_id: str) -> list[dict[str, Any]]:
        return self.repository.list_lineage_run_states(root_run_id)
