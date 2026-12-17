"""Durable frozen workflow schedule bindings and occurrence deduplication for Kanban."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from typing import Any

from .kanban_support import _module

WORKFLOW_KANBAN_BOARD_SLUG = "workflows"
_WORKFLOW_TEAM_MARKER_RE = re.compile(r"\[team:([^\]]+)\]")
_FORBIDDEN_DELEGATORS = frozenset({"", "xnobrain-schedule", "schedule", "system", "anonymous"})


def ensure_workflow_schedule_schema(conn: Any) -> None:
    """Install workflow schedule binding and occurrence tables beside Kanban schedules."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS xnobrain_workflow_schedule_bindings (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
            organization_id TEXT NOT NULL,
            team_id TEXT NOT NULL DEFAULT '',
            workflow_id TEXT NOT NULL,
            workflow_version INTEGER NOT NULL,
            workflow_version_id TEXT NOT NULL DEFAULT '',
            workflow_name TEXT NOT NULL DEFAULT '',
            runtime_team_id TEXT NOT NULL,
            delegator_user_id TEXT NOT NULL,
            result_review TEXT NOT NULL DEFAULT 'inherit',
            org_result_review_required INTEGER NOT NULL DEFAULT 0 CHECK (org_result_review_required IN (0, 1)),
            auto_complete_allowed INTEGER NOT NULL DEFAULT 0 CHECK (auto_complete_allowed IN (0, 1)),
            approved_digest TEXT NOT NULL DEFAULT '',
            project_id TEXT NOT NULL DEFAULT '',
            project_task_id TEXT NOT NULL DEFAULT '',
            delegation_id TEXT NOT NULL DEFAULT '',
            binding_id TEXT NOT NULL DEFAULT '',
            trusted_control_org TEXT NOT NULL,
            trusted_subject TEXT NOT NULL DEFAULT '',
            execution_context_json TEXT NOT NULL DEFAULT '{}',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS xnobrain_workflow_schedule_occurrences (
            schedule_task_id TEXT NOT NULL,
            scheduled_for INTEGER NOT NULL,
            occurrence_id TEXT NOT NULL UNIQUE,
            run_id TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'claimed',
            error_code TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (schedule_task_id, scheduled_for)
        )
        """
    )


def deterministic_schedule_occurrence_id(schedule_task_id: str, scheduled_for: int) -> str:
    """Return a deterministic occurrence identifier for one (schedule, scheduled_for) firing."""
    digest = hashlib.sha256(f"wfocc:{schedule_task_id}:{int(scheduled_for)}".encode()).hexdigest()[
        :24
    ]
    return f"wfocc_{digest}"


def deterministic_schedule_run_id(schedule_task_id: str, scheduled_for: int) -> str:
    """Return a deterministic root run_id for one (schedule, scheduled_for) firing."""
    digest = hashlib.sha256(
        f"wfsched:{schedule_task_id}:{int(scheduled_for)}".encode()
    ).hexdigest()[:24]
    return f"wfsched_{digest}"


def has_workflow_team_marker(body: Any) -> bool:
    """Return True when a task description carries the legacy workflow [team:...] marker."""
    return bool(_WORKFLOW_TEAM_MARKER_RE.search(str(body or "")))


def get_workflow_schedule_binding(conn: Any, task_id: str) -> dict[str, Any] | None:
    """Read a persisted frozen workflow schedule binding, or None if absent."""
    ensure_workflow_schedule_schema(conn)
    row = conn.execute(
        """
        SELECT task_id, organization_id, team_id, workflow_id, workflow_version,
               workflow_version_id, workflow_name, runtime_team_id, delegator_user_id,
               result_review, org_result_review_required, auto_complete_allowed,
               approved_digest, project_id, project_task_id, delegation_id, binding_id,
               trusted_control_org, trusted_subject, execution_context_json,
               created_at, updated_at
        FROM xnobrain_workflow_schedule_bindings
        WHERE task_id = ?
        """,
        (str(task_id),),
    ).fetchone()
    if row is None:
        return None
    record = dict(row)
    record["org_result_review_required"] = bool(record.get("org_result_review_required"))
    record["auto_complete_allowed"] = bool(record.get("auto_complete_allowed"))
    raw_json = record.pop("execution_context_json", "{}")
    try:
        parsed_ctx = json.loads(raw_json or "{}")
    except (TypeError, json.JSONDecodeError):
        parsed_ctx = {}
    record["execution_context"] = parsed_ctx if isinstance(parsed_ctx, dict) else {}
    return record


def is_workflow_schedule_task(
    conn: Any,
    task_id: str,
    *,
    board: str,
    task: Any = None,
) -> bool:
    """Identify whether a scheduled Kanban task belongs to a managed workflow schedule."""
    if str(board or "").strip().casefold() == WORKFLOW_KANBAN_BOARD_SLUG:
        return True
    if get_workflow_schedule_binding(conn, task_id) is not None:
        return True
    if task is not None and has_workflow_team_marker(getattr(task, "body", "")):
        return True
    return False


def validate_workflow_schedule_binding(
    binding: Mapping[str, Any] | None,
    *,
    project_doc_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate frozen workflow schedule binding fields fail-closed.

    Raises ``ValueError`` with a safe machine-readable code on missing or
    inconsistent trusted identity, frozen runtime team, or review context.
    """
    if not isinstance(binding, Mapping) or not binding:
        raise ValueError("workflow_schedule_binding_missing")

    raw_ctx = binding.get("execution_context")
    exec_ctx = dict(raw_ctx) if isinstance(raw_ctx, Mapping) else {}

    org_id = str(
        binding.get("organization_id")
        or binding.get("org_id")
        or exec_ctx.get("organization_id")
        or exec_ctx.get("org_id")
        or ""
    ).strip()
    trusted_org = str(binding.get("trusted_control_org") or "").strip()
    if not org_id or not trusted_org or org_id != trusted_org:
        raise ValueError("workflow_schedule_org_invalid")

    delegator = str(
        binding.get("delegator_user_id")
        or exec_ctx.get("delegator_user_id")
        or exec_ctx.get("delegated_by_user_id")
        or ""
    ).strip()
    if delegator.casefold() in _FORBIDDEN_DELEGATORS:
        raise ValueError("workflow_schedule_delegator_missing")

    workflow_id = str(binding.get("workflow_id") or exec_ctx.get("workflow_id") or "").strip()
    if not workflow_id:
        raise ValueError("workflow_schedule_workflow_missing")

    raw_version = binding.get("workflow_version")
    if raw_version is None:
        raw_version = exec_ctx.get("workflow_version")
    try:
        workflow_version = int(raw_version)
    except (TypeError, ValueError) as exc:
        raise ValueError("workflow_schedule_version_invalid") from exc
    if workflow_version < 1:
        raise ValueError("workflow_schedule_version_invalid")

    runtime_team_id = str(
        binding.get("runtime_team_id")
        or binding.get("frozen_runtime_team_id")
        or exec_ctx.get("runtime_team_id")
        or exec_ctx.get("frozen_runtime_team_id")
        or ""
    ).strip()
    if not runtime_team_id:
        raise ValueError("workflow_schedule_runtime_team_missing")

    result_review = str(
        binding.get("result_review") or exec_ctx.get("result_review") or "inherit"
    ).strip()
    if result_review not in {"required", "inherit"}:
        raise ValueError("workflow_schedule_review_policy_invalid")

    org_review_required = bool(
        binding.get("org_result_review_required")
        if "org_result_review_required" in binding
        else exec_ctx.get("org_result_review_required", False)
    )
    auto_complete_allowed = bool(
        binding.get("auto_complete_allowed")
        if "auto_complete_allowed" in binding
        else exec_ctx.get("auto_complete_allowed", False)
    )
    workflow_version_id = str(
        binding.get("workflow_version_id") or exec_ctx.get("workflow_version_id") or ""
    ).strip()
    workflow_name = str(binding.get("workflow_name") or exec_ctx.get("workflow_name") or "").strip()
    team_id = str(binding.get("team_id") or exec_ctx.get("team_id") or "").strip()
    approved_digest = str(
        binding.get("approved_digest") or exec_ctx.get("approved_digest") or ""
    ).strip()
    project_id = str(binding.get("project_id") or exec_ctx.get("project_id") or "").strip()
    project_task_id = str(
        binding.get("project_task_id")
        or exec_ctx.get("project_task_id")
        or exec_ctx.get("task_id")
        or ""
    ).strip()
    binding_id = str(
        binding.get("binding_id")
        or binding.get("delegation_id")
        or exec_ctx.get("binding_id")
        or exec_ctx.get("delegation_id")
        or ""
    ).strip()
    trusted_subject = str(binding.get("trusted_subject") or "").strip()

    document_references: list[dict[str, str]] = []
    if isinstance(project_doc_binding, Mapping):
        doc_org = str(project_doc_binding.get("organization_id") or "").strip()
        doc_project = str(project_doc_binding.get("project_id") or "").strip()
        doc_delegator = str(project_doc_binding.get("delegator_user_id") or "").strip()
        doc_binding_id = str(
            project_doc_binding.get("binding_id") or project_doc_binding.get("delegation_id") or ""
        ).strip()
        if doc_org and doc_org != org_id:
            raise ValueError("workflow_schedule_project_org_mismatch")
        if doc_delegator and doc_delegator != delegator:
            raise ValueError("workflow_schedule_project_delegator_mismatch")
        if project_id and doc_project and doc_project != project_id:
            raise ValueError("workflow_schedule_project_mismatch")
        if not project_id and doc_project:
            project_id = doc_project
        if not binding_id and doc_binding_id:
            binding_id = doc_binding_id
        for item in project_doc_binding.get("document_references") or ():
            if isinstance(item, Mapping):
                fid = str(item.get("file_id") or "").strip()
                vid = str(item.get("version_id") or "").strip()
                if fid and vid:
                    document_references.append({"file_id": fid, "version_id": vid})

    if not document_references:
        for item in exec_ctx.get("document_references") or ():
            if isinstance(item, Mapping):
                fid = str(item.get("file_id") or "").strip()
                vid = str(item.get("version_id") or "").strip()
                if fid and vid:
                    document_references.append({"file_id": fid, "version_id": vid})

    doc_access_ctx = exec_ctx.get("document_access_context")
    normalized_doc_access = dict(doc_access_ctx) if isinstance(doc_access_ctx, Mapping) else None
    if project_id:
        if normalized_doc_access is None:
            normalized_doc_access = {}
        normalized_doc_access["execution_kind"] = "workflow_run_schedule"
        normalized_doc_access["organization_id"] = org_id
        normalized_doc_access["project_id"] = project_id
        normalized_doc_access["delegator_user_id"] = delegator
        normalized_doc_access.pop("actor_user_id", None)
        normalized_doc_access.pop("actor_id", None)
        if binding_id:
            normalized_doc_access["binding_id"] = binding_id
            normalized_doc_access["delegation_id"] = binding_id

    accounting_ctx = exec_ctx.get("accounting_context")
    normalized_accounting = dict(accounting_ctx) if isinstance(accounting_ctx, Mapping) else None

    normalized_exec_ctx: dict[str, Any] = {
        "org_id": org_id,
        "team_id": team_id or None,
        "actor_id": None,
        "actor_kind": "schedule",
        "delegator_user_id": delegator,
        "workflow_id": workflow_id,
        "workflow_version": workflow_version,
        "workflow_version_id": workflow_version_id or None,
        "workflow_name": workflow_name or None,
        "project_id": project_id or None,
        "project_task_id": project_task_id or None,
        "delegation_id": binding_id or None,
        "trigger": "schedule",
        "run_kind": "schedule",
        "result_review": result_review,
        "org_result_review_required": org_review_required,
        "auto_complete_allowed": auto_complete_allowed,
        "approved_digest": approved_digest or None,
        "external_actions": list(exec_ctx.get("external_actions") or []),
        "file_digests": list(exec_ctx.get("file_digests") or []),
        "document_references": document_references,
        "accounting_context": normalized_accounting,
        "document_access_context": normalized_doc_access,
    }
    if exec_ctx.get("agent_snapshot_id"):
        normalized_exec_ctx["agent_snapshot_id"] = str(exec_ctx["agent_snapshot_id"]).strip()

    return {
        "organization_id": org_id,
        "org_id": org_id,
        "team_id": team_id,
        "workflow_id": workflow_id,
        "workflow_version": workflow_version,
        "workflow_version_id": workflow_version_id,
        "workflow_name": workflow_name,
        "runtime_team_id": runtime_team_id,
        "delegator_user_id": delegator,
        "result_review": result_review,
        "org_result_review_required": org_review_required,
        "auto_complete_allowed": auto_complete_allowed,
        "approved_digest": approved_digest,
        "project_id": project_id,
        "project_task_id": project_task_id,
        "delegation_id": binding_id,
        "binding_id": binding_id,
        "trusted_control_org": trusted_org,
        "trusted_subject": trusted_subject,
        "execution_context": normalized_exec_ctx,
    }


def put_workflow_schedule_binding(
    conn: Any,
    task_id: str,
    binding: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and durably persist a frozen workflow schedule binding."""
    validated = validate_workflow_schedule_binding(binding)
    now = int(time.time())
    ensure_workflow_schedule_schema(conn)
    with _module().write_txn(conn, allow_nested=True):
        conn.execute(
            """
            INSERT INTO xnobrain_workflow_schedule_bindings (
                task_id, organization_id, team_id, workflow_id, workflow_version,
                workflow_version_id, workflow_name, runtime_team_id, delegator_user_id,
                result_review, org_result_review_required, auto_complete_allowed,
                approved_digest, project_id, project_task_id, delegation_id, binding_id,
                trusted_control_org, trusted_subject, execution_context_json,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                organization_id = excluded.organization_id,
                team_id = excluded.team_id,
                workflow_id = excluded.workflow_id,
                workflow_version = excluded.workflow_version,
                workflow_version_id = excluded.workflow_version_id,
                workflow_name = excluded.workflow_name,
                runtime_team_id = excluded.runtime_team_id,
                delegator_user_id = excluded.delegator_user_id,
                result_review = excluded.result_review,
                org_result_review_required = excluded.org_result_review_required,
                auto_complete_allowed = excluded.auto_complete_allowed,
                approved_digest = excluded.approved_digest,
                project_id = excluded.project_id,
                project_task_id = excluded.project_task_id,
                delegation_id = excluded.delegation_id,
                binding_id = excluded.binding_id,
                trusted_control_org = excluded.trusted_control_org,
                trusted_subject = excluded.trusted_subject,
                execution_context_json = excluded.execution_context_json,
                updated_at = excluded.updated_at
            """,
            (
                str(task_id),
                validated["organization_id"],
                validated["team_id"],
                validated["workflow_id"],
                int(validated["workflow_version"]),
                validated["workflow_version_id"],
                validated["workflow_name"],
                validated["runtime_team_id"],
                validated["delegator_user_id"],
                validated["result_review"],
                1 if validated["org_result_review_required"] else 0,
                1 if validated["auto_complete_allowed"] else 0,
                validated["approved_digest"],
                validated["project_id"],
                validated["project_task_id"],
                validated["delegation_id"],
                validated["binding_id"],
                validated["trusted_control_org"],
                validated["trusted_subject"],
                json.dumps(validated["execution_context"], ensure_ascii=False, sort_keys=True),
                now,
                now,
            ),
        )
    stored = get_workflow_schedule_binding(conn, task_id)
    assert stored is not None
    return stored


def claim_workflow_schedule_occurrence(
    conn: Any,
    schedule_task_id: str,
    scheduled_for: int,
    *,
    occurrence_id: str,
    run_id: str,
) -> bool:
    """Atomically claim a (schedule_task_id, scheduled_for) firing exactly once."""
    ensure_workflow_schedule_schema(conn)
    now = int(time.time())
    with _module().write_txn(conn, allow_nested=True):
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO xnobrain_workflow_schedule_occurrences (
                schedule_task_id, scheduled_for, occurrence_id, run_id,
                status, error_code, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 'claimed', NULL, ?, ?)
            """,
            (
                str(schedule_task_id),
                int(scheduled_for),
                str(occurrence_id),
                str(run_id),
                now,
                now,
            ),
        )
    return cursor.rowcount == 1


def update_workflow_schedule_occurrence(
    conn: Any,
    schedule_task_id: str,
    scheduled_for: int,
    *,
    status: str,
    error_code: str | None = None,
) -> bool:
    """Update status/error_code for a claimed scheduled workflow occurrence.

    Never overwrites a ``cancelled`` occurrence with a late non-cancel callback.
    """
    ensure_workflow_schedule_schema(conn)
    now = int(time.time())
    target_status = str(status)
    with _module().write_txn(conn, allow_nested=True):
        if target_status == "cancelled":
            cursor = conn.execute(
                """
                UPDATE xnobrain_workflow_schedule_occurrences
                SET status = ?, error_code = ?, updated_at = MAX(updated_at + 1, ?)
                WHERE schedule_task_id = ? AND scheduled_for = ?
                """,
                (
                    target_status,
                    str(error_code) if error_code else None,
                    now,
                    str(schedule_task_id),
                    int(scheduled_for),
                ),
            )
        else:
            cursor = conn.execute(
                """
                UPDATE xnobrain_workflow_schedule_occurrences
                SET status = ?, error_code = ?, updated_at = MAX(updated_at + 1, ?)
                WHERE schedule_task_id = ? AND scheduled_for = ?
                  AND status <> 'cancelled'
                """,
                (
                    target_status,
                    str(error_code) if error_code else None,
                    now,
                    str(schedule_task_id),
                    int(scheduled_for),
                ),
            )
    return cursor.rowcount == 1


def touch_claimed_workflow_schedule_occurrence(
    conn: Any,
    schedule_task_id: str,
    scheduled_for: int,
    *,
    expected_updated_at: int,
    now: int | None = None,
) -> bool:
    """Conditionally advance updated_at for one claimed occurrence before recovery dispatch."""
    ensure_workflow_schedule_schema(conn)
    current = int(time.time()) if now is None else int(now)
    with _module().write_txn(conn, allow_nested=True):
        cursor = conn.execute(
            """
            UPDATE xnobrain_workflow_schedule_occurrences
            SET updated_at = MAX(updated_at + 1, ?)
            WHERE schedule_task_id = ? AND scheduled_for = ?
              AND status = 'claimed' AND updated_at = ?
            """,
            (
                current,
                str(schedule_task_id),
                int(scheduled_for),
                int(expected_updated_at),
            ),
        )
    return cursor.rowcount == 1


def invalidate_claimed_workflow_schedule_occurrences(
    conn: Any,
    schedule_task_id: str,
    *,
    error_code: str = "workflow_schedule_archived",
) -> int:
    """Invalidate any outstanding claimed workflow occurrences for an archived schedule."""
    ensure_workflow_schedule_schema(conn)
    now = int(time.time())
    with _module().write_txn(conn, allow_nested=True):
        cursor = conn.execute(
            """
            UPDATE xnobrain_workflow_schedule_occurrences
            SET status = 'cancelled', error_code = ?, updated_at = ?
            WHERE schedule_task_id = ? AND status = 'claimed'
            """,
            (
                str(error_code) if error_code else "workflow_schedule_archived",
                now,
                str(schedule_task_id),
            ),
        )
    return int(cursor.rowcount or 0)


def get_workflow_schedule_occurrence(
    conn: Any,
    schedule_task_id: str,
    scheduled_for: int,
) -> dict[str, Any] | None:
    """Read a claimed scheduled workflow occurrence record, or None."""
    ensure_workflow_schedule_schema(conn)
    row = conn.execute(
        """
        SELECT schedule_task_id, scheduled_for, occurrence_id, run_id,
               status, error_code, created_at, updated_at
        FROM xnobrain_workflow_schedule_occurrences
        WHERE schedule_task_id = ? AND scheduled_for = ?
        """,
        (str(schedule_task_id), int(scheduled_for)),
    ).fetchone()
    return dict(row) if row is not None else None


def list_pending_workflow_schedule_occurrences(
    conn: Any,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return claimed workflow schedule occurrences ordered fairly by oldest last attempt."""
    ensure_workflow_schedule_schema(conn)
    rows = conn.execute(
        """
        SELECT schedule_task_id, scheduled_for, occurrence_id, run_id,
               status, error_code, created_at, updated_at
        FROM xnobrain_workflow_schedule_occurrences
        WHERE status = 'claimed'
        ORDER BY updated_at ASC, scheduled_for ASC, schedule_task_id ASC
        LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    return [dict(row) for row in rows]
