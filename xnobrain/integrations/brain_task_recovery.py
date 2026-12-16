"""Recover a lost worker exit notification without executing the task again."""

import logging

from .brain_task_handoff import BOARD
from .kanban_support import _module, connection
from .project_document_kanban import result_restriction

_log = logging.getLogger(__name__)


def recover_brain_tasks(events):
    try:
        if _module().board_exists(BOARD):
            with connection(BOARD, exclusive=True) as conn:
                reconcile_done_tasks(conn, events)
    except Exception as exc:
        _log.warning("Brain task recovery unavailable (%s)", type(exc).__name__)


def reconcile_done_tasks(conn, events):
    """Run before dispatch, using only the current workspace's durable context."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"tasks", "task_runs", "xnobrain_task_execution_context"} <= tables:
        return
    # Never infer success from a manual move to Done or a previous worker.
    rows = conn.execute("""
        SELECT t.id, c.organization_id, c.attempt, c.attempt_id
        FROM tasks t JOIN xnobrain_task_execution_context c ON c.task_id=t.id
        JOIN task_runs r ON r.id=(SELECT MAX(id) FROM task_runs WHERE task_id=t.id)
        WHERE t.status='done' AND r.status='done' AND r.outcome='completed'
          AND c.execution_kind='brain_task' AND c.organization_id<>'' AND c.attempt_id<>''
          AND t.completed_at IS NOT NULL AND r.ended_at IS NOT NULL
          AND r.started_at >= c.updated_at AND r.task_id=t.id
    """)
    for task_id, org, attempt, attempt_id in rows:
        run_id = f"task_{task_id}"
        state = events.repository.get_run_state(run_id)
        if not state or state.get("status") != "running":
            continue
        if (
            state.get("run_id") != run_id
            or state.get("task_id") != task_id
            or state.get("runtime_task_id") != task_id
            or state.get("organization_id") != org
            or state.get("attempt_id") != attempt_id
            or state.get("attempt_no") != attempt
            or state.get("last_event_type") != "task.running"
            or state.get("approval_id")
            or state.get("pending_actions")
            or result_restriction(conn, task_id)
        ):
            continue
        if (
            "xnobrain_task_project_documents" in tables
            and conn.execute(
                "SELECT 1 FROM xnobrain_task_project_documents WHERE task_id=?", (task_id,)
            ).fetchone()
            and (
                "xnobrain_project_result_checks" not in tables
                or not conn.execute(
                    "SELECT 1 FROM xnobrain_project_result_checks WHERE task_id=? AND verdict='verified'",
                    (task_id,),
                ).fetchone()
            )
        ):
            continue
        history = events.repository.list_events(run_id=run_id, limit=500)
        if not history or len(history) >= 500:
            continue
        last = history[-1]
        if (
            last.get("task_id") != task_id
            or last.get("runtime_task_id") != task_id
            or last.get("attempt_no") != attempt
            or last.get("revision")
            != state.get("revision", 0) + int(last.get("event_type") == "task.awaiting_check")
            or last.get("attempt_id") != attempt_id
            or last.get("organization_id") != org
            or last.get("event_type") not in {"task.running", "task.awaiting_check"}
        ):
            continue
        # emit_event reuses the same event ID after a crash between append and snapshot.
        events.emit_kanban_task_event(
            task_id=task_id,
            runtime_task_id=task_id,
            run_id=run_id,
            org_id=org,
            status="awaiting_check",
            attempt=attempt,
            attempt_id=attempt_id,
            event_id=last["event_id"] if last["event_type"] == "task.awaiting_check" else None,
        )
