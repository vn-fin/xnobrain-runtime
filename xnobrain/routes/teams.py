"""Teams API route declarations."""

from ..models import TeamAssistRequest, TeamCreate, TeamRun, TeamTestRunRequest
from ..models.workflow_execution import (
    DeliveryApprovalCommand,
    DeliveryReconciliationRequest,
    TeamRunRetryRequest,
)
from .definition import route

ROUTES = (
    route("GET", "/teams", "teams_list", tags=("Teams",)),
    route("GET", "/teams/", "teams_list", tags=("Teams",)),
    route("POST", "/teams", "teams_create", TeamCreate, tags=("Teams",)),
    route("POST", "/teams/", "teams_create", TeamCreate, tags=("Teams",)),
    route("GET", "/teams/{team_id}", "teams_get", tags=("Teams",)),
    route("PUT", "/teams/{team_id}", "teams_update", TeamCreate, tags=("Teams",)),
    route("DELETE", "/teams/{team_id}", "teams_delete", tags=("Teams",)),
    route(
        "POST",
        "/teams/{team_id}/assist",
        "teams_assist",
        TeamAssistRequest,
        tags=("Teams",),
    ),
    route("POST", "/teams/{team_id}/run", "teams_run", TeamRun, tags=("Teams",)),
    route(
        "POST",
        "/teams/{team_id}/test-run",
        "teams_test_run",
        TeamTestRunRequest,
        tags=("Teams",),
    ),
    route(
        "POST",
        "/teams/{team_id}/test-runs",
        "team_test_runs_start",
        TeamTestRunRequest,
        tags=("Teams",),
    ),
    route(
        "GET",
        "/teams/{team_id}/test-runs/{test_run_id}",
        "team_test_runs_get",
        tags=("Teams",),
    ),
    route(
        "POST",
        "/teams/{team_id}/test-runs/{test_run_id}/cancel",
        "team_test_runs_cancel",
        tags=("Teams",),
    ),
    route(
        "GET",
        "/teams/{team_id}/test-runs/{test_run_id}/events",
        "team_test_run_event_stream",
        special="team_test_run_stream",
        tags=("Teams",),
    ),
    route("POST", "/teams/{team_id}/runs", "team_runs_start", TeamRun, tags=("Teams",)),
    route("GET", "/teams/{team_id}/runs", "team_runs_list", tags=("Teams",)),
    route("GET", "/teams/{team_id}/runs/{run_id}", "team_runs_get", tags=("Teams",)),
    route(
        "GET",
        "/teams/{team_id}/runs/{run_id}/sessions/{session_id}",
        "team_runs_session_get",
        tags=("Teams",),
    ),
    route("DELETE", "/teams/{team_id}/runs/{run_id}", "team_runs_delete", tags=("Teams",)),
    route("POST", "/teams/{team_id}/runs/{run_id}/cancel", "team_runs_cancel", tags=("Teams",)),
    route(
        "GET",
        "/teams/{team_id}/runs/{run_id}/events",
        "team_run_event_stream",
        special="team_run_stream",
        tags=("Teams",),
    ),
    route(
        "GET",
        "/teams/{team_id}/runs/{run_id}/execution",
        "team_runs_execution_get",
        tags=("Teams",),
    ),
    route(
        "POST",
        "/teams/{team_id}/runs/{run_id}/retry",
        "team_runs_retry",
        TeamRunRetryRequest,
        tags=("Teams",),
    ),
    route(
        "POST",
        "/teams/{team_id}/runs/{run_id}/deliveries/execute",
        "team_runs_delivery_execute",
        DeliveryApprovalCommand,
        tags=("Teams",),
    ),
    route(
        "POST",
        "/teams/{team_id}/runs/{run_id}/deliveries/reconcile",
        "team_runs_delivery_reconcile",
        DeliveryReconciliationRequest,
        tags=("Teams",),
    ),
    route(
        "GET",
        "/workflow-executions/events",
        "workflow_execution_events_list",
        tags=("Teams",),
    ),
    route(
        "GET",
        "/workflow-executions/capabilities",
        "workflow_execution_capabilities",
        tags=("Teams",),
    ),
)
