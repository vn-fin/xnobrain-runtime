"""Feature-owned operation handlers."""

from collections.abc import Callable
from typing import Any

from ...trusted_context import from_request

Operation = tuple[Callable[[], Any], str, int]


def operations(handler: Any, request: Any, body: dict[str, Any]) -> dict[str, Operation]:
    p, q, s = request.path_params, request.query_params, handler.service
    principal = from_request(request)
    return {
        "teams_list": (
            lambda: s.list_teams(
                folder_id=(q.get("folder_id") or "").strip() or None,
                department_id=(q.get("department_id") or "").strip() or None,
            ),
            "teams retrieved successfully",
            200,
        ),
        "teams_create": (lambda: s.create_team(body), "team created successfully", 201),
        "teams_get": (lambda: s.get_team(p["team_id"]), "team retrieved successfully", 200),
        "teams_update": (
            lambda: s.update_team(p["team_id"], body),
            "team updated successfully",
            200,
        ),
        "teams_delete": (lambda: s.delete_team(p["team_id"]), "team deleted successfully", 200),
        "teams_assist": (
            lambda: s.assist_team(p["team_id"], body),
            "team change proposed successfully",
            200,
        ),
        "teams_run": (
            lambda: s.run_team(p["team_id"], body, trusted_context=principal),
            "team run completed successfully",
            200,
        ),
        "teams_test_run": (
            lambda: s.test_run_team(p["team_id"], body, trusted_context=principal),
            "team test run completed successfully",
            200,
        ),
        "team_test_runs_start": (
            lambda: s.team_runs.start_test_run(
                p["team_id"],
                body,
                trusted_context=principal,
                mcp_grant=getattr(principal, "mcp_grant", ""),
            ),
            "team test run started",
            202,
        ),
        "team_test_runs_get": (
            lambda: s.team_runs.get_test_run(p["team_id"], p["test_run_id"]),
            "team test run retrieved successfully",
            200,
        ),
        "team_test_runs_cancel": (
            lambda: s.team_runs.cancel_test_run(p["team_id"], p["test_run_id"]),
            "team test run cancelled",
            200,
        ),
        "team_runs_start": (
            lambda: s.team_runs.start_run(
                p["team_id"],
                body,
                trusted_context=principal,
                mcp_grant=getattr(principal, "mcp_grant", ""),
            ),
            "team run started",
            202,
        ),
        "team_runs_list": (
            lambda: s.team_runs.list_runs(p["team_id"], q.get("limit")),
            "team runs retrieved successfully",
            200,
        ),
        "team_runs_get": (
            lambda: s.team_runs.get_run(p["team_id"], p["run_id"]),
            "team run retrieved successfully",
            200,
        ),
        "team_runs_session_get": (
            lambda: s.team_runs.get_run_session(
                p["team_id"], p["run_id"], p["session_id"], principal
            ),
            "team run session retrieved successfully",
            200,
        ),
        "team_runs_delete": (
            lambda: s.team_runs.delete_run(p["team_id"], p["run_id"]),
            "team run deleted",
            200,
        ),
        "team_runs_cancel": (
            lambda: s.team_runs.cancel_run(p["team_id"], p["run_id"]),
            "team run cancelled",
            200,
        ),
        "team_runs_execution_get": (
            lambda: s.team_runs.get_execution_summary(
                p["team_id"], p["run_id"], trusted_context=principal
            ),
            "workflow execution summary retrieved successfully",
            200,
        ),
        "team_runs_retry": (
            lambda: s.team_runs.retry_run(
                p["team_id"], p["run_id"], body, trusted_context=principal
            ),
            "team run retry started",
            202,
        ),
        "team_runs_delivery_execute": (
            lambda: s.team_runs.execute_approved_delivery(
                p["team_id"], p["run_id"], body, trusted_context=principal
            ),
            "workflow delivery processed",
            200,
        ),
        "team_runs_delivery_reconcile": (
            lambda: s.team_runs.reconcile_delivery(
                p["team_id"], p["run_id"], body, trusted_context=principal
            ),
            "workflow delivery reconciled",
            200,
        ),
        "workflow_execution_events_list": (
            lambda: s.team_runs.list_execution_events(
                after_sequence=int(q.get("after_sequence") or 0),
                limit=int(q.get("limit") or 100),
                org_id=q.get("organization_id") or q.get("org_id") or None,
                team_id=q.get("team_id") or None,
                workflow_id=q.get("workflow_id") or None,
                run_id=q.get("run_id") or None,
                task_id=q.get("task_id") or None,
                include_test=str(q.get("include_test") or "").strip().casefold()
                in {"1", "true", "yes"},
                trusted_context=principal,
            ),
            "workflow execution events retrieved successfully",
            200,
        ),
        "workflow_execution_capabilities": (
            lambda: s.team_runs.capabilities(),
            "workflow execution capabilities retrieved successfully",
            200,
        ),
    }
