"""Durable R3 project document bindings beside native Kanban tasks."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from ..models.project_documents import (
    DocumentReference,
    ExecutionTrigger,
    ProjectDocumentContext,
)
from .kanban_support import _module


def ensure_schema(conn: Any) -> None:
    """Install XNOBrain project document and task execution metadata beside native Kanban tasks."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS xnobrain_task_project_documents (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
            organization_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            team_id TEXT NOT NULL DEFAULT '',
            project_task_id TEXT NOT NULL DEFAULT '',
            actor_user_id TEXT,
            delegator_user_id TEXT,
            delegation_id TEXT NOT NULL DEFAULT '',
            schedule_task_id TEXT NOT NULL DEFAULT '',
            execution_kind TEXT NOT NULL,
            document_references TEXT NOT NULL DEFAULT '[]',
            attempt INTEGER NOT NULL DEFAULT 1,
            attempt_id TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(xnobrain_task_project_documents)").fetchall()
    }
    if "schedule_task_id" not in cols:
        conn.execute(
            "ALTER TABLE xnobrain_task_project_documents "
            "ADD COLUMN schedule_task_id TEXT NOT NULL DEFAULT ''"
        )
    if "attempt_id" not in cols:
        conn.execute(
            "ALTER TABLE xnobrain_task_project_documents "
            "ADD COLUMN attempt_id TEXT NOT NULL DEFAULT ''"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS xnobrain_task_execution_context (
            task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
            organization_id TEXT NOT NULL DEFAULT '',
            team_id TEXT NOT NULL DEFAULT '',
            actor_user_id TEXT,
            delegator_user_id TEXT,
            execution_kind TEXT NOT NULL DEFAULT 'brain_task',
            run_kind TEXT NOT NULL DEFAULT 'manual',
            trigger TEXT NOT NULL DEFAULT 'manual',
            attempt INTEGER NOT NULL DEFAULT 1,
            attempt_id TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )


def _extract_references(raw_refs: Any) -> list[DocumentReference]:
    if not isinstance(raw_refs, Sequence) or isinstance(raw_refs, (str, bytes)):
        return []
    refs: list[DocumentReference] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_refs:
        if isinstance(item, DocumentReference):
            ref = item
        elif isinstance(item, Mapping):
            file_id = str(item.get("file_id") or item.get("document_id") or "").strip()
            version_id = str(item.get("version_id") or "").strip()
            if not file_id or not version_id:
                continue
            try:
                ref = DocumentReference(file_id=file_id, version_id=version_id)
            except ValidationError:
                continue
        else:
            continue
        if ref.dedupe_key in seen:
            continue
        seen.add(ref.dedupe_key)
        refs.append(ref)
    return refs


def _normalize_references(raw_refs: Sequence[Any] | None) -> list[dict[str, str]]:
    refs = _extract_references(raw_refs or ())
    return [{"file_id": ref.file_id, "version_id": ref.version_id} for ref in refs]


def validate_binding_payload(
    *,
    organization_id: str,
    project_id: str,
    team_id: str = "",
    project_task_id: str = "",
    actor_user_id: str | None = None,
    delegator_user_id: str | None = None,
    delegation_id: str = "",
    binding_id: str = "",
    schedule_task_id: str = "",
    execution_kind: str = ExecutionTrigger.BRAIN_TASK.value,
    document_references: Sequence[Any] | None = None,
    agent_id: str = "brain",
    run_id: str = "task-preview",
    attempt: int = 1,
) -> tuple[ProjectDocumentContext, list[dict[str, str]]]:
    """Validate project document binding fields fail-closed before persistence or spawn.

    Never falls back ``delegator_user_id`` to ``actor_user_id`` for scheduled runs.
    """
    normalized_kind = str(execution_kind or ExecutionTrigger.BRAIN_TASK.value).strip().lower()
    if normalized_kind not in {kind.value for kind in ExecutionTrigger}:
        raise ValueError("invalid execution_kind for project document binding")
    trigger = ExecutionTrigger(normalized_kind)
    cleaned_actor = str(actor_user_id or "").strip() or None
    if trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
        cleaned_delegator = str(delegator_user_id or "").strip() or None
    else:
        cleaned_delegator = str(delegator_user_id or cleaned_actor or "").strip() or None
    resolved_binding_id = str(binding_id or delegation_id or "").strip()
    refs = _normalize_references(document_references)
    context = ProjectDocumentContext.model_validate(
        {
            "organization_id": str(organization_id or "").strip(),
            "project_id": str(project_id or "").strip(),
            "team_id": str(team_id or "").strip(),
            "project_task_id": str(project_task_id or "").strip(),
            "actor_user_id": cleaned_actor,
            "delegator_user_id": cleaned_delegator,
            "delegation_id": resolved_binding_id,
            "binding_id": resolved_binding_id,
            "schedule_task_id": str(schedule_task_id or "").strip(),
            "agent_id": str(agent_id or "brain").strip() or "brain",
            "trigger": trigger,
            "run_id": str(run_id or "task-preview").strip() or "task-preview",
            "step_id": "task-1",
            "attempt": max(1, int(attempt or 1)),
            "session_id": f"kanban:{run_id}:att-{max(1, int(attempt or 1))}",
        }
    )
    return context, refs


def put_task_execution_context(
    conn: Any,
    task_id: str,
    *,
    organization_id: str = "",
    team_id: str = "",
    actor_user_id: str | None = None,
    delegator_user_id: str | None = None,
    execution_kind: str = ExecutionTrigger.BRAIN_TASK.value,
    run_kind: str = "manual",
    trigger: str = "manual",
    attempt: int = 1,
    attempt_id: str = "",
) -> dict[str, Any]:
    """Persist Control's verified task attempt ID, attempt number, and execution context."""
    resolved_attempt = max(1, int(attempt or 1))
    resolved_attempt_id = str(attempt_id or "").strip()
    cleaned_actor = str(actor_user_id or "").strip() or None
    cleaned_delegator = str(delegator_user_id or "").strip() or None
    now = int(time.time())
    ensure_schema(conn)
    with _module().write_txn(conn, allow_nested=True):
        conn.execute(
            """
            INSERT INTO xnobrain_task_execution_context (
                task_id, organization_id, team_id, actor_user_id, delegator_user_id,
                execution_kind, run_kind, trigger, attempt, attempt_id,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                organization_id = excluded.organization_id,
                team_id = excluded.team_id,
                actor_user_id = excluded.actor_user_id,
                delegator_user_id = excluded.delegator_user_id,
                execution_kind = excluded.execution_kind,
                run_kind = excluded.run_kind,
                trigger = excluded.trigger,
                attempt = excluded.attempt,
                attempt_id = excluded.attempt_id,
                updated_at = excluded.updated_at
            """,
            (
                str(task_id),
                str(organization_id or "").strip(),
                str(team_id or "").strip(),
                cleaned_actor,
                cleaned_delegator,
                str(execution_kind or ExecutionTrigger.BRAIN_TASK.value).strip().lower(),
                str(run_kind or "manual").strip().lower(),
                str(trigger or "manual").strip().lower(),
                resolved_attempt,
                resolved_attempt_id,
                now,
                now,
            ),
        )
    stored = get_task_execution_context(conn, task_id)
    assert stored is not None
    return stored


def get_task_execution_context(conn: Any, task_id: str) -> dict[str, Any] | None:
    """Read persisted Control execution context (attempt & attempt_id) for a Kanban task."""
    ensure_schema(conn)
    row = conn.execute(
        """
        SELECT task_id, organization_id, team_id, actor_user_id, delegator_user_id,
               execution_kind, run_kind, trigger, attempt, attempt_id,
               created_at, updated_at
        FROM xnobrain_task_execution_context
        WHERE task_id = ?
        """,
        (str(task_id),),
    ).fetchone()
    if row is None:
        return None
    record = dict(row)
    record["attempt"] = max(1, int(record.get("attempt") or 1))
    record["attempt_id"] = str(record.get("attempt_id") or "").strip()
    return record


def put_task_project_documents(
    conn: Any,
    task_id: str,
    *,
    organization_id: str,
    project_id: str,
    team_id: str = "",
    project_task_id: str = "",
    actor_user_id: str | None = None,
    delegator_user_id: str | None = None,
    delegation_id: str = "",
    binding_id: str = "",
    schedule_task_id: str = "",
    execution_kind: str = ExecutionTrigger.BRAIN_TASK.value,
    document_references: Sequence[Any] | None = None,
    attempt: int = 1,
    attempt_id: str = "",
    agent_id: str = "brain",
) -> dict[str, Any]:
    """Validate and persist a task's verified project document binding (no secrets)."""
    context, refs = validate_binding_payload(
        organization_id=organization_id,
        project_id=project_id,
        team_id=team_id,
        project_task_id=project_task_id,
        actor_user_id=actor_user_id,
        delegator_user_id=delegator_user_id,
        delegation_id=delegation_id,
        binding_id=binding_id,
        schedule_task_id=schedule_task_id,
        execution_kind=execution_kind,
        document_references=document_references,
        agent_id=agent_id,
        run_id=str(task_id),
        attempt=attempt,
    )
    resolved_attempt_id = str(attempt_id or "").strip()
    now = int(time.time())
    ensure_schema(conn)
    with _module().write_txn(conn, allow_nested=True):
        conn.execute(
            """
            INSERT INTO xnobrain_task_project_documents (
                task_id, organization_id, project_id, team_id, project_task_id,
                actor_user_id, delegator_user_id, delegation_id, schedule_task_id,
                execution_kind, document_references, attempt, attempt_id,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                organization_id = excluded.organization_id,
                project_id = excluded.project_id,
                team_id = excluded.team_id,
                project_task_id = excluded.project_task_id,
                actor_user_id = excluded.actor_user_id,
                delegator_user_id = excluded.delegator_user_id,
                delegation_id = excluded.delegation_id,
                schedule_task_id = excluded.schedule_task_id,
                execution_kind = excluded.execution_kind,
                document_references = excluded.document_references,
                attempt = excluded.attempt,
                attempt_id = excluded.attempt_id,
                updated_at = excluded.updated_at
            """,
            (
                str(task_id),
                context.organization_id,
                context.project_id,
                context.team_id,
                context.project_task_id,
                context.actor_user_id,
                context.delegator_user_id,
                context.binding_id or context.delegation_id,
                context.schedule_task_id,
                context.trigger.value,
                json.dumps(refs, ensure_ascii=False),
                context.attempt,
                resolved_attempt_id,
                now,
                now,
            ),
        )
    stored = get_task_project_documents(conn, task_id)
    assert stored is not None
    return stored


def get_task_project_documents(conn: Any, task_id: str) -> dict[str, Any] | None:
    """Read a persisted task project document binding, or None if not project-scoped."""
    ensure_schema(conn)
    row = conn.execute(
        """
        SELECT task_id, organization_id, project_id, team_id, project_task_id,
               actor_user_id, delegator_user_id, delegation_id, schedule_task_id,
               execution_kind, document_references, attempt, attempt_id,
               created_at, updated_at
        FROM xnobrain_task_project_documents
        WHERE task_id = ?
        """,
        (str(task_id),),
    ).fetchone()
    if row is None:
        return None
    record = dict(row)
    record["binding_id"] = str(record.get("delegation_id") or "").strip()
    record["attempt_id"] = str(record.get("attempt_id") or "").strip()
    try:
        parsed_refs = json.loads(record.get("document_references") or "[]")
    except (TypeError, json.JSONDecodeError):
        parsed_refs = []
    record["document_references"] = _normalize_references(parsed_refs)
    return record


def copy_task_project_documents(
    conn: Any,
    source_task_id: str,
    target_task_id: str,
    *,
    execution_kind: str = ExecutionTrigger.WORKFLOW_RUN_SCHEDULE.value,
) -> dict[str, Any] | None:
    """Copy a persisted project document binding to a materialized schedule occurrence.

    Forces ``actor_user_id=None`` for scheduled occurrences so execution relies strictly
    on the verified ``delegator_user_id`` (never a scheduler account).
    """
    existing = get_task_project_documents(conn, source_task_id)
    if existing is None:
        return None
    normalized_kind = str(execution_kind or ExecutionTrigger.WORKFLOW_RUN_SCHEDULE.value)
    actor = (
        None
        if normalized_kind == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE.value
        else existing.get("actor_user_id")
    )
    parent_schedule_id = (
        str(existing.get("schedule_task_id") or source_task_id).strip()
        if normalized_kind == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE.value
        else str(existing.get("schedule_task_id") or "").strip()
    )
    return put_task_project_documents(
        conn,
        target_task_id,
        organization_id=str(existing["organization_id"]),
        project_id=str(existing["project_id"]),
        team_id=str(existing.get("team_id") or ""),
        project_task_id=str(existing.get("project_task_id") or ""),
        actor_user_id=actor,
        delegator_user_id=existing.get("delegator_user_id"),
        delegation_id=str(existing.get("delegation_id") or ""),
        binding_id=str(existing.get("binding_id") or existing.get("delegation_id") or ""),
        schedule_task_id=parent_schedule_id,
        execution_kind=normalized_kind,
        document_references=existing.get("document_references") or (),
        attempt=1,
    )


def advance_task_attempt(conn: Any, task_id: str) -> dict[str, Any] | None:
    """Increment the persisted attempt counter when a project-scoped task is retried."""
    existing = get_task_project_documents(conn, task_id)
    if existing is None:
        return None
    next_attempt = max(1, int(existing.get("attempt") or 1)) + 1
    now = int(time.time())
    with _module().write_txn(conn, allow_nested=True):
        conn.execute(
            "UPDATE xnobrain_task_project_documents SET attempt = ?, updated_at = ? "
            "WHERE task_id = ?",
            (next_attempt, now, str(task_id)),
        )
    return get_task_project_documents(conn, task_id)


def build_worker_context(
    binding: Mapping[str, Any],
    *,
    task_id: str,
    agent_id: str,
    board: str = "default",
    attempt: int | None = None,
) -> tuple[ProjectDocumentContext, list[DocumentReference]]:
    """Construct a validated ProjectDocumentContext and exact references for worker spawn."""
    resolved_attempt = max(
        1,
        int(attempt or 1),
        int(binding.get("attempt") or 1),
    )
    refs = _extract_references(binding.get("document_references") or ())
    execution_kind = str(binding.get("execution_kind") or ExecutionTrigger.BRAIN_TASK.value)
    try:
        context, _ = validate_binding_payload(
            organization_id=str(binding.get("organization_id") or ""),
            project_id=str(binding.get("project_id") or ""),
            team_id=str(binding.get("team_id") or ""),
            project_task_id=str(binding.get("project_task_id") or ""),
            actor_user_id=binding.get("actor_user_id"),
            delegator_user_id=binding.get("delegator_user_id"),
            delegation_id=str(binding.get("delegation_id") or ""),
            binding_id=str(binding.get("binding_id") or binding.get("delegation_id") or ""),
            schedule_task_id=str(binding.get("schedule_task_id") or ""),
            execution_kind=execution_kind,
            document_references=refs,
            agent_id=agent_id,
            run_id=str(task_id),
            attempt=resolved_attempt,
        )
    except (ValidationError, ValueError) as error:
        raise ValueError("Invalid persisted project document context for kanban task") from error
    session_id = f"kanban:{board or 'default'}:{task_id}:att-{resolved_attempt}"
    return context.model_copy(update={"session_id": session_id}), refs


# Native completion can precede worker exit and IPC validation. Keep project
# results private until the exact spawning worker passes that final check.
_BOOT = uuid.uuid4().hex


def begin_result_check(conn, task_id):
    token = _BOOT + "." + uuid.uuid4().hex
    with _module().write_txn(conn, allow_nested=True):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS xnobrain_project_result_checks (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                token TEXT NOT NULL, verdict TEXT NOT NULL
            )
        """)
        conn.execute(
            """
            INSERT INTO xnobrain_project_result_checks VALUES (?, ?, 'pending')
            ON CONFLICT(task_id) DO UPDATE SET token=excluded.token, verdict='pending'
        """,
            (task_id, token),
        )
    return token


def finish_result_check(conn, task_id, token, allowed):
    with _module().write_txn(conn, allow_nested=True):
        return (
            conn.execute(
                """
            UPDATE xnobrain_project_result_checks SET verdict=?
            WHERE task_id=? AND token=? AND verdict='pending'
        """,
                ("verified" if allowed else "blocked", task_id, token),
            ).rowcount
            == 1
        )


def _has_result_checks(conn):
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='xnobrain_project_result_checks'"
        ).fetchone()
        is not None
    )


def result_restrictions(conn):
    if not _has_result_checks(conn):
        return {}
    return {
        task_id: _restriction(token, verdict)
        for task_id, token, verdict in conn.execute(
            "SELECT task_id, token, verdict FROM xnobrain_project_result_checks WHERE verdict <> 'verified'"
        )
    }


def result_restriction(conn, task_id):
    if not _has_result_checks(conn):
        return None
    row = conn.execute(
        "SELECT token, verdict FROM xnobrain_project_result_checks WHERE task_id=?", (task_id,)
    ).fetchone()
    return _restriction(*row) if row else None


def _restriction(token, verdict):
    if verdict == "verified":
        return None
    if verdict == "pending" and token.startswith(_BOOT + "."):
        return "pending"
    return "blocked"
