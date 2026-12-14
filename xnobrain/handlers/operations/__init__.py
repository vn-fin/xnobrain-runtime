"""Composable operation registry assembled from feature modules."""

from typing import Any, Callable

from .agent_blueprints import operations as agent_blueprints_operations
from .agent_projects import operations as agent_projects_operations
from .agents import operations as agents_operations
from .analytics import operations as analytics_operations
from .automation import operations as automation_operations
from .channel_bots import operations as channel_bots_operations
from .channels import operations as channels_operations
from .checkpoints import operations as checkpoints_operations
from .conversations import operations as conversations_operations
from .custom_page import operations as custom_page_operations
from .extensions import operations as extensions_operations
from .hosted import operations as hosted_operations
from .kanban import operations as kanban_operations
from .marketplace import operations as marketplace_operations
from .mcp import operations as mcp_operations
from .organization_artifacts import operations as organization_artifacts_operations
from .organization_connections import operations as organization_connections_operations
from .organization_team_executions import operations as organization_team_executions_operations
from .personal_delegated_executions import operations as personal_delegated_executions_operations
from .personal_resource_definitions import operations as personal_resource_definitions_operations
from .plugin_artifact import operations as plugin_artifact_operations
from .portability import operations as portability_operations
from .providers import operations as providers_operations
from .runtime_updates import operations as runtime_updates_operations
from .sandboxes import operations as sandboxes_operations
from .skill_doctor import operations as skill_doctor_operations
from .skill_optimizations import operations as skill_optimizations_operations
from .source_owner import operations as source_owner_operations
from .system import operations as system_operations
from .task_folders import operations as task_folders_operations
from .team_room_workspace import operations as team_room_workspace_operations
from .team_rooms import operations as team_room_operations
from .teams import operations as teams_operations
from .time_control import operations as time_control_operations
from .ui_composition import operations as ui_composition_operations
from .workspaces import operations as workspaces_operations

Operation = tuple[Callable[[], Any], str, int]
OPERATION_GROUPS = (
    agent_projects_operations,
    custom_page_operations,
    ui_composition_operations,
    agent_blueprints_operations,
    agents_operations,
    analytics_operations,
    automation_operations,
    channel_bots_operations,
    channels_operations,
    checkpoints_operations,
    conversations_operations,
    kanban_operations,
    extensions_operations,
    organization_artifacts_operations,
    organization_connections_operations,
    organization_team_executions_operations,
    personal_resource_definitions_operations,
    personal_delegated_executions_operations,
    plugin_artifact_operations,
    marketplace_operations,
    hosted_operations,
    mcp_operations,
    portability_operations,
    providers_operations,
    runtime_updates_operations,
    sandboxes_operations,
    skill_doctor_operations,
    skill_optimizations_operations,
    source_owner_operations,
    system_operations,
    task_folders_operations,
    team_room_workspace_operations,
    team_room_operations,
    teams_operations,
    time_control_operations,
    workspaces_operations,
)


def resolve(handler: Any, name: str, request: Any, body: dict[str, Any]) -> Operation:
    for factory in OPERATION_GROUPS:
        operation = factory(handler, request, body).get(name)
        if operation is not None:
            return operation
    raise ValueError("unsupported route")
