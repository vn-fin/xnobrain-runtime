"""Kanban task scheduling."""

from .kanban_support import (
    Any,
    _log,
    _module,
    asyncio,
    connection,
    inspect,
    json,
    time,
)
from .kanban_tasks import create_task, task_dependencies


def ensure_schedule_schema(conn: Any) -> None:
    """Install XNOBrain scheduling metadata beside native Kanban tasks.

    Native task, event, and run tables remain untouched. This extension table
    is deliberately small and keyed by the native task ID so it can be removed
    without migrating the upstream schema.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS xnobrain_task_schedules (
            task_id TEXT PRIMARY KEY,
            recurrence TEXT NOT NULL CHECK (recurrence IN ('once', 'interval')),
            next_run_at INTEGER,
            interval_seconds INTEGER,
            timezone TEXT NOT NULL DEFAULT 'Etc/UTC',
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
            occurrence_count INTEGER NOT NULL DEFAULT 0,
            last_run_at INTEGER,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_xnobrain_schedules_due "
        "ON xnobrain_task_schedules(enabled, next_run_at)"
    )


def task_schedule(conn: Any, task_id: str) -> dict[str, Any] | None:
    ensure_schedule_schema(conn)
    row = conn.execute(
        "SELECT task_id, recurrence, next_run_at, interval_seconds, timezone, "
        "enabled, occurrence_count, last_run_at, created_at, updated_at "
        "FROM xnobrain_task_schedules WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def put_task_schedule(
    conn: Any,
    task_id: str,
    *,
    recurrence: str,
    next_run_at: int,
    interval_seconds: int | None,
    timezone_name: str,
    allow_elapsed: bool = False,
) -> dict[str, Any]:
    if recurrence not in {"once", "interval"}:
        raise ValueError("schedule recurrence is invalid")
    if not allow_elapsed and int(next_run_at) <= int(time.time()):
        raise ValueError("scheduled time must be in the future")
    if recurrence == "interval" and (interval_seconds is None or int(interval_seconds) < 60):
        raise ValueError("repeat interval must be at least one minute")
    now = int(time.time())
    ensure_schedule_schema(conn)
    with _module().write_txn(conn):
        task = _module().get_task(conn, task_id)
        if task is None:
            raise ValueError("task not found")
        conn.execute(
            """
            INSERT INTO xnobrain_task_schedules
                (task_id, recurrence, next_run_at, interval_seconds, timezone,
                 enabled, occurrence_count, last_run_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, 0, NULL, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                recurrence = excluded.recurrence,
                next_run_at = excluded.next_run_at,
                interval_seconds = excluded.interval_seconds,
                timezone = excluded.timezone,
                enabled = 1,
                updated_at = excluded.updated_at
            """,
            (
                task_id,
                recurrence,
                int(next_run_at),
                int(interval_seconds) if interval_seconds is not None else None,
                timezone_name,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) "
            "VALUES (?, 'schedule_set', ?, unixepoch())",
            (
                task_id,
                json.dumps(
                    {
                        "recurrence": recurrence,
                        "next_run_at": int(next_run_at),
                        "timezone": timezone_name,
                    }
                ),
            ),
        )
    schedule = task_schedule(conn, task_id)
    assert schedule is not None
    return schedule


def set_task_schedule_enabled(conn: Any, task_id: str, enabled: bool) -> dict[str, Any]:
    ensure_schedule_schema(conn)
    now = int(time.time())
    with _module().write_txn(conn):
        changed = conn.execute(
            "UPDATE xnobrain_task_schedules SET enabled = ?, updated_at = ? WHERE task_id = ?",
            (1 if enabled else 0, now, task_id),
        )
        if changed.rowcount != 1:
            raise ValueError("task schedule not found")
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) "
            "VALUES (?, ?, NULL, unixepoch())",
            (task_id, "schedule_resumed" if enabled else "schedule_paused"),
        )
    schedule = task_schedule(conn, task_id)
    assert schedule is not None
    return schedule


def run_task_schedule_now(
    conn: Any, task_id: str, *, board: str, on_schedule_fired=None
) -> list[str]:
    ensure_schedule_schema(conn)
    schedule = task_schedule(conn, task_id)
    if schedule is None:
        raise ValueError("task schedule not found")
    task = _module().get_task(conn, task_id)
    if task is None:
        raise ValueError("task not found")
    if str(task.status) == "archived":
        raise ValueError("archived schedules cannot run")
    if str(schedule["recurrence"]) == "once" and str(task.status) != "scheduled":
        raise ValueError("one-time schedule has already run")
    now = int(time.time())
    with _module().write_txn(conn):
        changed = conn.execute(
            "UPDATE xnobrain_task_schedules "
            "SET enabled = 1, next_run_at = ?, updated_at = ? WHERE task_id = ?",
            (now, now, task_id),
        )
        if changed.rowcount != 1:
            raise ValueError("task schedule not found")
    return release_due_schedules(conn, board=board, now=now, on_schedule_fired=on_schedule_fired)


def _append_schedule_event(
    conn: Any,
    task_id: str,
    *,
    occurrence_id: str,
    scheduled_for: int,
    run_id: str | None = None,
) -> None:
    payload: dict[str, Any] = {
        "occurrence_task_id": occurrence_id,
        "scheduled_for": scheduled_for,
    }
    if run_id:
        payload["run_id"] = run_id
    with _module().write_txn(conn):
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) "
            "VALUES (?, 'schedule_fired', ?, unixepoch())",
            (
                task_id,
                json.dumps(payload),
            ),
        )


def _append_schedule_failed_event(
    conn: Any,
    task_id: str,
    *,
    scheduled_for: int,
    error_code: str,
) -> None:
    with _module().write_txn(conn):
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) "
            "VALUES (?, 'schedule_failed', ?, unixepoch())",
            (
                task_id,
                json.dumps(
                    {
                        "error_code": error_code,
                        "scheduled_for": scheduled_for,
                    }
                ),
            ),
        )


def _invoke_schedule_fired_callback(callback: Any, **kwargs: Any) -> Any:
    if not callable(callback):
        return None
    try:
        sig = inspect.signature(callback)
        accepts_varkw = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
        )
        if accepts_varkw:
            return callback(**kwargs)
        filtered = {key: value for key, value in kwargs.items() if key in sig.parameters}
        return callback(**filtered)
    except (TypeError, ValueError):
        return callback(
            schedule_task_id=kwargs["schedule_task_id"],
            occurrence_task_id=kwargs["occurrence_task_id"],
            recurrence=kwargs["recurrence"],
            scheduled_for=kwargs["scheduled_for"],
        )


def _release_workflow_schedule_row(
    conn: Any,
    kb: Any,
    *,
    board: str,
    task_id: str,
    task: Any,
    recurrence: str,
    scheduled_for: int,
    interval_seconds: Any,
    current: int,
    on_schedule_fired: Any,
) -> str | None:
    """Release a due workflow schedule through the frozen workflow engine (fail-closed)."""
    from .kanban_workflow_schedules import (
        claim_workflow_schedule_occurrence,
        deterministic_schedule_occurrence_id,
        deterministic_schedule_run_id,
        get_workflow_schedule_binding,
        validate_workflow_schedule_binding,
    )
    from .project_document_kanban import get_task_project_documents

    if recurrence == "interval":
        interval = int(interval_seconds or 0)
        if interval < 60 or str(task.status) != "scheduled":
            return None
        next_run = scheduled_for + interval
        while next_run <= current:
            next_run += interval
    else:
        next_run = None

    raw_binding = get_workflow_schedule_binding(conn, task_id)
    project_doc = get_task_project_documents(conn, task_id)
    error_code: str | None = None
    validated_binding: dict[str, Any] | None = None
    try:
        validated_binding = validate_workflow_schedule_binding(
            raw_binding, project_doc_binding=project_doc
        )
    except ValueError as exc:
        error_code = str(exc) or "workflow_schedule_binding_invalid"

    if error_code is None and not callable(on_schedule_fired):
        error_code = "workflow_schedule_executor_unavailable"

    if error_code is not None:
        with kb.write_txn(conn):
            if recurrence == "once":
                changed = conn.execute(
                    "UPDATE xnobrain_task_schedules "
                    "SET enabled = 0, next_run_at = NULL, updated_at = ? "
                    "WHERE task_id = ? AND next_run_at = ?",
                    (current, task_id, scheduled_for),
                )
            else:
                changed = conn.execute(
                    "UPDATE xnobrain_task_schedules "
                    "SET next_run_at = ?, updated_at = ? "
                    "WHERE task_id = ? AND next_run_at = ?",
                    (next_run, current, task_id, scheduled_for),
                )
        if changed.rowcount == 1:
            _append_schedule_failed_event(
                conn,
                task_id,
                scheduled_for=scheduled_for,
                error_code=error_code,
            )
            _log.warning(
                "Scheduled workflow failed closed: task_id=%s code=%s",
                task_id,
                error_code,
            )
        return None

    occurrence_id = deterministic_schedule_occurrence_id(task_id, scheduled_for)
    run_id = deterministic_schedule_run_id(task_id, scheduled_for)
    with kb.write_txn(conn):
        if recurrence == "once":
            changed = conn.execute(
                "UPDATE xnobrain_task_schedules "
                "SET enabled = 0, next_run_at = NULL, last_run_at = ?, "
                "occurrence_count = occurrence_count + 1, updated_at = ? "
                "WHERE task_id = ? AND next_run_at = ? "
                "AND EXISTS (SELECT 1 FROM tasks WHERE id = ? AND status <> 'archived')",
                (current, current, task_id, scheduled_for, task_id),
            )
        else:
            changed = conn.execute(
                "UPDATE xnobrain_task_schedules "
                "SET next_run_at = ?, last_run_at = ?, "
                "occurrence_count = occurrence_count + 1, updated_at = ? "
                "WHERE task_id = ? AND next_run_at = ? "
                "AND EXISTS (SELECT 1 FROM tasks WHERE id = ? AND status <> 'archived')",
                (next_run, current, current, task_id, scheduled_for, task_id),
            )
        if changed.rowcount != 1:
            return None
        claimed = claim_workflow_schedule_occurrence(
            conn,
            task_id,
            scheduled_for,
            occurrence_id=occurrence_id,
            run_id=run_id,
        )
        if not claimed:
            return None

    _append_schedule_event(
        conn,
        task_id,
        occurrence_id=occurrence_id,
        scheduled_for=scheduled_for,
        run_id=run_id,
    )
    _invoke_schedule_fired_callback(
        on_schedule_fired,
        schedule_task_id=task_id,
        occurrence_task_id=occurrence_id,
        recurrence=recurrence,
        scheduled_for=scheduled_for,
        board=board,
        run_id=run_id,
        workflow_binding=validated_binding,
        task_title=str(task.title),
        task_body=str(task.body or ""),
    )
    return occurrence_id


def _has_schedule_fired_event(
    conn: Any,
    task_id: str,
    *,
    occurrence_id: str,
) -> bool:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'schedule_fired'",
        (task_id,),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if str(payload.get("occurrence_task_id") or "") == str(occurrence_id):
            return True
    return False


def recover_claimed_workflow_schedules(
    conn: Any,
    *,
    board: str,
    on_schedule_fired: Any = None,
    limit: int = 100,
) -> list[str]:
    """Resume workflow occurrences claimed and advanced before enqueue completed."""
    from .kanban_workflow_schedules import (
        get_workflow_schedule_binding,
        get_workflow_schedule_occurrence,
        list_pending_workflow_schedule_occurrences,
        touch_claimed_workflow_schedule_occurrence,
        update_workflow_schedule_occurrence,
        validate_workflow_schedule_binding,
    )
    from .project_document_kanban import get_task_project_documents

    kb = _module()
    ensure_schedule_schema(conn)
    pending = list_pending_workflow_schedule_occurrences(conn, limit=limit)
    if not pending:
        return []

    recovered: list[str] = []
    for occ in pending:
        task_id = str(occ["schedule_task_id"])
        scheduled_for = int(occ["scheduled_for"])
        occurrence_id = str(occ["occurrence_id"])
        run_id = str(occ["run_id"])
        observed_updated_at = int(occ["updated_at"])

        task = kb.get_task(conn, task_id)
        if task is None or str(task.status) == "archived":
            error_code = (
                "workflow_schedule_task_missing" if task is None else "workflow_schedule_archived"
            )
            update_workflow_schedule_occurrence(
                conn,
                task_id,
                scheduled_for,
                status="cancelled",
                error_code=error_code,
            )
            if task is not None and task_schedule(conn, task_id) is not None:
                with kb.write_txn(conn):
                    conn.execute(
                        "UPDATE xnobrain_task_schedules "
                        "SET enabled = 0, next_run_at = NULL, updated_at = ? "
                        "WHERE task_id = ?",
                        (int(time.time()), task_id),
                    )
            _log.info(
                "Skipped claimed workflow schedule recovery for inactive task: task_id=%s code=%s",
                task_id,
                error_code,
            )
            continue
        schedule = task_schedule(conn, task_id)
        recurrence = str((schedule or {}).get("recurrence") or "interval")
        raw_binding = get_workflow_schedule_binding(conn, task_id)
        project_doc = get_task_project_documents(conn, task_id)
        try:
            validated_binding = validate_workflow_schedule_binding(
                raw_binding, project_doc_binding=project_doc
            )
        except ValueError as exc:
            error_code = str(exc) or "workflow_schedule_binding_invalid"
            update_workflow_schedule_occurrence(
                conn,
                task_id,
                scheduled_for,
                status="failed",
                error_code=error_code,
            )
            _append_schedule_failed_event(
                conn,
                task_id,
                scheduled_for=scheduled_for,
                error_code=error_code,
            )
            _log.warning(
                "Claimed workflow schedule recovery failed closed: task_id=%s code=%s",
                task_id,
                error_code,
            )
            continue

        if not callable(on_schedule_fired):
            continue

        # Conditional CAS under short write_txn: advances updated_at for round-robin fairness
        # and prevents resurrecting occurrences cancelled or claimed concurrently.
        if not touch_claimed_workflow_schedule_occurrence(
            conn,
            task_id,
            scheduled_for,
            expected_updated_at=observed_updated_at,
        ):
            continue

        latest_occ = get_workflow_schedule_occurrence(conn, task_id, scheduled_for)
        if latest_occ is None or str(latest_occ.get("status") or "") != "claimed":
            continue

        if not _has_schedule_fired_event(conn, task_id, occurrence_id=occurrence_id):
            _append_schedule_event(
                conn,
                task_id,
                occurrence_id=occurrence_id,
                scheduled_for=scheduled_for,
                run_id=run_id,
            )

        _invoke_schedule_fired_callback(
            on_schedule_fired,
            schedule_task_id=task_id,
            occurrence_task_id=occurrence_id,
            recurrence=recurrence,
            scheduled_for=scheduled_for,
            board=board,
            run_id=run_id,
            workflow_binding=validated_binding,
            task_title=str(
                getattr(task, "title", "") or validated_binding.get("workflow_name") or ""
            ),
            task_body=str(getattr(task, "body", "") or ""),
        )
        recovered.append(occurrence_id)
    return recovered


def release_due_schedules(
    conn: Any,
    *,
    board: str,
    now: int | None = None,
    activity_root=None,
    on_schedule_fired=None,
) -> list[str]:
    """Release one-shot tasks and materialize recurring task occurrences."""
    from .kanban_workflow_schedules import list_pending_workflow_schedule_occurrences

    kb = _module()
    current = int(time.time()) if now is None else int(now)
    ensure_schedule_schema(conn)
    pending_claimed = list_pending_workflow_schedule_occurrences(conn)
    due = conn.execute(
        "SELECT task_id, recurrence, next_run_at, interval_seconds "
        "FROM xnobrain_task_schedules "
        "WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ? "
        "ORDER BY next_run_at, task_id LIMIT 100",
        (current,),
    ).fetchall()
    if (due or pending_claimed) and activity_root is not None:
        from ..repositories.runtime_update_gate import WorkspaceActivity
        from ..services.base import ServiceError
        from ..services.storage_budget import require_storage_growth

        try:
            require_storage_growth()
        except ServiceError:
            return []
        with WorkspaceActivity(activity_root, independent=True):
            return release_due_schedules(
                conn, board=board, now=current, on_schedule_fired=on_schedule_fired
            )
    released: list[str] = recover_claimed_workflow_schedules(
        conn,
        board=board,
        on_schedule_fired=on_schedule_fired,
    )
    for row in due:
        task_id = str(row["task_id"])
        from .kanban_delegation import binding, copy_binding

        delegation = binding(conn, task_id)
        if delegation is not None and not delegation["creation_complete"]:
            continue
        scheduled_for = int(row["next_run_at"])
        task = kb.get_task(conn, task_id)
        if task is None or str(task.status) == "archived":
            with kb.write_txn(conn):
                conn.execute(
                    "UPDATE xnobrain_task_schedules "
                    "SET enabled = 0, next_run_at = NULL, updated_at = ? "
                    "WHERE task_id = ? AND next_run_at = ?",
                    (current, task_id, scheduled_for),
                )
            continue

        from .kanban_workflow_schedules import is_workflow_schedule_task

        if is_workflow_schedule_task(conn, task_id, board=board, task=task):
            wf_occurrence_id = _release_workflow_schedule_row(
                conn,
                kb,
                board=board,
                task_id=task_id,
                task=task,
                recurrence=str(row["recurrence"]),
                scheduled_for=scheduled_for,
                interval_seconds=row["interval_seconds"],
                current=current,
                on_schedule_fired=on_schedule_fired,
            )
            if wf_occurrence_id is not None:
                released.append(wf_occurrence_id)
            continue

        if str(row["recurrence"]) == "once":
            if str(task.status) == "scheduled" and not kb.unblock_task(conn, task_id):
                continue
            with kb.write_txn(conn):
                changed = conn.execute(
                    "UPDATE xnobrain_task_schedules "
                    "SET enabled = 0, next_run_at = NULL, last_run_at = ?, "
                    "occurrence_count = occurrence_count + 1, updated_at = ? "
                    "WHERE task_id = ? AND next_run_at = ?",
                    (current, current, task_id, scheduled_for),
                )
            if changed.rowcount == 1:
                _append_schedule_event(
                    conn,
                    task_id,
                    occurrence_id=task_id,
                    scheduled_for=scheduled_for,
                )
                if callable(on_schedule_fired):
                    on_schedule_fired(
                        schedule_task_id=task_id,
                        occurrence_task_id=task_id,
                        recurrence="once",
                        scheduled_for=scheduled_for,
                    )
                released.append(task_id)
            continue

        interval = int(row["interval_seconds"] or 0)
        if interval < 60 or str(task.status) != "scheduled":
            continue
        delegated = delegation is not None
        from .project_document_kanban import (
            copy_task_project_documents,
            get_task_project_documents,
        )

        has_project_docs = get_task_project_documents(conn, task_id) is not None
        occurrence_id = create_task(
            conn,
            title=str(task.title),
            body=str(task.body or ""),
            assignee=getattr(task, "assignee", None),
            created_by="xnobrain-schedule",
            priority=int(getattr(task, "priority", 0) or 0),
            parents=task_dependencies(conn, task_id),
            idempotency_key=f"schedule:{task_id}:{scheduled_for}",
            workspace_kind=str(getattr(task, "workspace_kind", "scratch")),
            workspace_path=getattr(task, "workspace_path", None),
            skills=list(getattr(task, "skills", None) or []),
            model_override=getattr(task, "model_override", None),
            provider_override=getattr(task, "provider_override", None),
            goal_mode=bool(getattr(task, "goal_mode", False)),
            initial_status="running",
            triage=delegated or has_project_docs,
            board=board,
        )
        copy_binding(conn, task_id, occurrence_id)
        if has_project_docs:
            copy_task_project_documents(
                conn,
                task_id,
                occurrence_id,
                execution_kind="workflow_run_schedule",
            )
        if (delegated or has_project_docs) and str(
            kb.get_task(conn, occurrence_id).status
        ) == "triage":
            kb.specify_triage_task(conn, occurrence_id, author="xnobrain-schedule")
            kb.promote_task(conn, occurrence_id, actor="xnobrain-schedule")
        next_run = scheduled_for + interval
        while next_run <= current:
            next_run += interval
        with kb.write_txn(conn):
            changed = conn.execute(
                "UPDATE xnobrain_task_schedules "
                "SET next_run_at = ?, last_run_at = ?, "
                "occurrence_count = occurrence_count + 1, updated_at = ? "
                "WHERE task_id = ? AND next_run_at = ?",
                (next_run, current, current, task_id, scheduled_for),
            )
        if changed.rowcount == 1:
            _append_schedule_event(
                conn,
                task_id,
                occurrence_id=occurrence_id,
                scheduled_for=scheduled_for,
            )
            if callable(on_schedule_fired):
                on_schedule_fired(
                    schedule_task_id=task_id,
                    occurrence_task_id=occurrence_id,
                    recurrence="interval",
                    scheduled_for=scheduled_for,
                )
            released.append(occurrence_id)
    return released


async def dispatcher_loop(
    *,
    interval_seconds: float = 15.0,
    on_tick=None,
    on_schedule_fired=None,
    dispatch_allowed=None,
    spawn_fn=None,
    activity_root=None,
) -> None:
    """Run Hermes' supported dispatcher tick inside the host FastAPI process.

    The worker spawning, claiming, recovery, and board lock all remain in
    Hermes ``dispatch_once``. XNOBrain only supplies the host lifecycle; this
    is intentionally not a second worker process or cron scheduler.
    """
    while True:
        try:
            if dispatch_allowed is not None and not dispatch_allowed():
                await asyncio.sleep(max(1.0, float(interval_seconds)))
                continue

            def tick():
                from contextlib import nullcontext

                from ..repositories.runtime_update_gate import WorkspaceActivity

                with (
                    WorkspaceActivity(activity_root, passive=True)
                    if activity_root
                    else nullcontext()
                ):
                    kb = _module()
                    for board in kb.list_boards(include_archived=False):
                        slug = str(board.get("slug") or "default")
                        with connection(slug) as conn:
                            release_due_schedules(
                                conn,
                                board=slug,
                                activity_root=activity_root,
                                on_schedule_fired=on_schedule_fired,
                            )
                            from .kanban_admission import dispatch_scope

                            with dispatch_scope(kb, activity_root, slug):
                                kb.dispatch_once(conn, board=slug, spawn_fn=spawn_fn)

            from contextlib import nullcontext

            from ..repositories.runtime_update_gate import WorkspaceActivity

            # The thread also owns its lease: cancellation of this coroutine
            # must not report idle while dispatch_once is still executing.
            with WorkspaceActivity(activity_root, passive=True) if activity_root else nullcontext():
                await asyncio.to_thread(tick)
                if on_tick is not None:
                    result = on_tick()
                    if inspect.isawaitable(result):
                        await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # keep local manual Kanban usable if worker runtime is degraded
            _log.warning("Kanban dispatcher tick failed: %s", type(exc).__name__)
        await asyncio.sleep(max(1.0, float(interval_seconds)))
