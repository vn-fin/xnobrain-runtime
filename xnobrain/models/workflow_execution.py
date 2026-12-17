"""Versioned contracts for unified workflow execution events and delivery gating (R2)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, Field

WORKFLOW_EXECUTION_CONTRACT_VERSION = "r2-workflow-execution-v1"
RUN_EVENT_SCHEMA_VERSION = "run_event.v1"
RUNTIME_DELIVERY_GATE_CAPABILITY = "workflow_result_delivery_gate"

CanonicalRunKind = Literal["manual", "schedule", "test", "retry"]
RunKind = Literal["manual", "schedule", "test", "retry", "real", "scheduled"]
RunTrigger = Literal["manual", "schedule", "retry", "test"]
EventSource = Literal["runtime", "team_run", "kanban_task", "schedule", "delivery_gate"]
ActorKind = Literal["user", "schedule"]
ToolCategory = Literal["fetch", "process", "external_send"]
ToolInvocationStatus = Literal["succeeded", "failed", "blocked", "dry_run"]
ResultReviewPolicy = Literal["required", "inherit"]
CanonicalDeliveryStatus = Literal[
    "not_applicable",
    "blocked",
    "pending",
    "delivered",
    "failed",
    "uncertain",
]
DeliveryStatus = Literal[
    "not_required",
    "not_applicable",
    "blocked",
    "pending",
    "dry_run",
    "delivered",
    "unconfirmed",
    "uncertain",
    "failed",
]
ApprovalType = Literal["workflow_result", "workflow_version", "task_result"]
ApprovalDecision = Literal["approved", "rejected", "revision_requested"]


class RunEventActor(BaseModel):
    """Canonical actor block in run_event.v1 (Contract 02 §2.1)."""

    kind: ActorKind = "user"
    user_id: str | None = Field(default=None, max_length=128)
    delegator_user_id: str | None = Field(default=None, max_length=128)


class RunEventError(BaseModel):
    """User-safe error object in run_event.v1; never secrets, prompts, or stack traces."""

    code: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=512)


class RunEventDeliveryGate(BaseModel):
    """Canonical delivery_gate block in run_event.v1 (Contract 02 §2.1)."""

    required: bool = False
    status: CanonicalDeliveryStatus = "not_applicable"
    content_digest: str | None = Field(default=None, max_length=160)
    target_digest: str | None = Field(default=None, max_length=160)
    file_digests: list[str] = Field(default_factory=list, max_length=64)


class ExternalActionTarget(BaseModel):
    """Metadata-only description of a gated external action target."""

    action_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=128)
    destination_digest: str = Field(
        min_length=1,
        max_length=160,
        validation_alias=AliasChoices("destination_digest", "target_digest"),
    )
    destination_summary: str = Field(default="", max_length=256)
    step_id: str | None = Field(default=None, max_length=128)
    artifact_digests: list[str] = Field(
        default_factory=list,
        max_length=64,
        validation_alias=AliasChoices("artifact_digests", "file_digests"),
    )


class ExecutionContext(BaseModel):
    """Cross-service execution context supplied by trusted Control/Scheduler/R1/R3/F1."""

    org_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("org_id", "organization_id"),
    )
    team_id: str | None = Field(default=None, max_length=128)
    actor_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("actor_id", "actor_user_id"),
    )
    actor_kind: ActorKind | None = None
    delegator_user_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("delegator_user_id", "delegated_by_user_id"),
    )
    project_id: str | None = Field(default=None, max_length=128)
    project_task_id: str | None = Field(default=None, max_length=128)
    delegation_id: str | None = Field(default=None, max_length=128)
    binding_id: str | None = Field(default=None, max_length=128)
    execution_kind: Literal["brain_task", "workflow_run_manual", "workflow_run_schedule"] | None = (
        None
    )
    read_grant: str | None = Field(default=None, max_length=4096, repr=False)
    workflow_id: str | None = Field(default=None, max_length=128)
    workflow_version: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("workflow_version", "version"),
    )
    workflow_version_id: str | None = Field(
        default=None,
        max_length=128,
        validation_alias=AliasChoices("workflow_version_id", "version_id"),
    )
    workflow_name: str | None = Field(default=None, max_length=256)
    task_id: str | None = Field(default=None, max_length=128)
    runtime_task_id: str | None = Field(default=None, max_length=128)
    parent_run_id: str | None = Field(default=None, max_length=128)
    schedule_id: str | None = Field(default=None, max_length=128)
    scheduled_at: str | None = Field(default=None, max_length=64)
    trigger: RunTrigger = "manual"
    run_kind: RunKind = "manual"
    attempt: int = Field(
        default=1,
        ge=1,
        validation_alias=AliasChoices("attempt", "attempt_no"),
    )
    attempt_id: str | None = Field(default=None, max_length=128)
    result_review: ResultReviewPolicy = "inherit"
    org_result_review_required: bool = False
    auto_complete_allowed: bool = False
    agent_snapshot_id: str | None = Field(default=None, max_length=128)
    approved_digest: str | None = Field(default=None, max_length=160)
    target_session_date: str | None = Field(default=None, max_length=32)
    step_mcp_grants: dict[str, dict[str, Any]] | None = Field(default=None, repr=False)
    external_actions: list[ExternalActionTarget] = Field(default_factory=list, max_length=32)
    file_digests: list[str] = Field(
        default_factory=list,
        max_length=64,
        validation_alias=AliasChoices("file_digests", "artifact_digests"),
    )
    document_references: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    accounting_context: dict[str, Any] | None = None
    document_access_context: dict[str, Any] | None = None


class ToolInvocationRecord(BaseModel):
    """Actually invoked tool metadata for a step (never copied from allowed_tools)."""

    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    category: ToolCategory = "process"
    step_id: str | None = Field(default=None, max_length=128)
    skill_id: str | None = Field(default=None, max_length=128)
    mcp_connection_id: str | None = Field(default=None, max_length=128)
    mcp_server: str | None = Field(default=None, max_length=128)
    status: ToolInvocationStatus = "succeeded"
    occurred_at: str = Field(min_length=1, max_length=64)


class ExecutionTimestamps(BaseModel):
    """Business UTC RFC3339 timestamps owned by Runtime."""

    created_at: str | None = None
    scheduled_at: str | None = None
    started_at: str | None = None
    failed_at: str | None = None
    result_ready_at: str | None = None
    completed_at: str | None = None
    canceled_at: str | None = None


class WorkflowExecutionEvent(BaseModel):
    """Canonical run_event.v1 envelope with K2/K5/F1 and legacy R2 compatibility."""

    schema_version: Literal["run_event.v1"] = RUN_EVENT_SCHEMA_VERSION
    contract_version: str = WORKFLOW_EXECUTION_CONTRACT_VERSION
    event_id: str = Field(min_length=1, max_length=160)
    sequence: int = Field(default=0, ge=0)
    source: Literal["runtime"] = "runtime"
    event_source: EventSource = "team_run"
    source_revision: int = Field(default=0, ge=0)
    emitted_at: str = Field(min_length=1, max_length=64)
    event_type: str = Field(min_length=1, max_length=128)
    organization_id: str | None = None
    org_id: str | None = None
    team_id: str | None = None
    runtime_team_id: str | None = None
    project_id: str | None = None
    project_task_id: str | None = None
    actor: RunEventActor = Field(default_factory=RunEventActor)
    actor_id: str | None = None
    actor_user_id: str | None = None
    actor_kind: ActorKind | None = None
    delegator_user_id: str | None = None
    run_kind: CanonicalRunKind = "manual"
    trigger: RunTrigger = "manual"
    trigger_kind: RunTrigger = "manual"
    workflow_id: str | None = None
    workflow_version: int | None = None
    workflow_version_id: str | None = None
    version: int | None = None
    workflow_name: str | None = None
    task_id: str | None = None
    runtime_task_id: str | None = None
    run_id: str = Field(min_length=1, max_length=128)
    parent_run_id: str | None = None
    step_id: str | None = None
    attempt_id: str = Field(min_length=1, max_length=128)
    attempt_no: int = Field(default=1, ge=1)
    attempt: int = Field(default=1, ge=1)
    revision: int = Field(default=0, ge=0)
    status: str = Field(min_length=1, max_length=64)
    status_at: str = Field(min_length=1, max_length=64)
    scheduled_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    finished_at: str | None = None
    occurred_at: str = Field(min_length=1, max_length=64)
    timestamps: ExecutionTimestamps = Field(default_factory=ExecutionTimestamps)
    tools_used: list[ToolInvocationRecord] = Field(default_factory=list)
    delivery_gate: RunEventDeliveryGate | None = None
    delivery_status: DeliveryStatus | None = None
    approval_id: str | None = None
    content_digest: str | None = None
    error: RunEventError | None = None
    error_code: str | None = None
    auto_complete_allowed: bool = False
    accounting_context: dict[str, Any] | None = None
    root_run_id: str | None = None
    agent_snapshot_id: str | None = None
    actual_model: str | None = None
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)
    artifact_refs: list[dict[str, Any]] = Field(default_factory=list)
    session_date: str | None = None
    parent_attempt_id: str | None = None
    outcome: str | None = None
    briefing_validation: dict[str, Any] | None = None


class TeamRunRetryRequest(BaseModel):
    """Request to retry a failed or revision-requested workflow run."""

    task: str | None = Field(default=None, max_length=20_000)
    reason: str | None = Field(default=None, max_length=1000)
    runtime_task_id: str | None = Field(default=None, max_length=128)
    step_ids: list[str] | None = Field(default=None, max_length=64)
    preserve_valid_siblings: bool = True
    execution_context: ExecutionContext | None = None


class DeliveryApprovalCommand(BaseModel):
    """K6 -> R2 post-approval delivery execution command."""

    command_id: str | None = Field(default=None, max_length=128)
    delivery_attempt: int | None = Field(default=None, ge=1)
    approval_id: str = Field(min_length=1, max_length=128)
    approval_type: ApprovalType
    decision: ApprovalDecision
    run_id: str = Field(min_length=1, max_length=128)
    workflow_id: str | None = Field(default=None, max_length=128)
    workflow_version: int | None = Field(default=None, ge=1)
    content_digest: str = Field(min_length=1, max_length=160)
    payload_digest: str = Field(min_length=1, max_length=160)
    artifact_digests: list[str] = Field(
        default_factory=list,
        max_length=64,
        validation_alias=AliasChoices("artifact_digests", "file_digests"),
    )
    destination_digest: str = Field(
        min_length=1,
        max_length=160,
        validation_alias=AliasChoices("destination_digest", "target_digest"),
    )
    action_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=160)
    decided_by: str | None = Field(default=None, max_length=128)
    decided_at: str | None = Field(default=None, max_length=64)
    permissions_verified: bool | None = None
    document_access_context: dict[str, Any] | None = None
    document_references: list[dict[str, Any]] = Field(default_factory=list, max_length=64)


class DeliveryReconciliationRequest(BaseModel):
    """Reconcile an unconfirmed external delivery before allowing any retry."""

    command_id: str | None = Field(default=None, max_length=128)
    delivery_attempt: int | None = Field(default=None, ge=1)
    action_id: str = Field(min_length=1, max_length=128)
    confirmed_delivered: bool
    receipt_id: str | None = Field(default=None, max_length=128)
    reconciled_by: str | None = Field(default=None, max_length=128)
    note: str | None = Field(default=None, max_length=500)
