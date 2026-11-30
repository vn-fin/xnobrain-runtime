"""JSON operations for the Personal Room workspace."""

from ...trusted_context import from_request


def operations(handler, request, body):
    if not request.scope["route"].name.startswith("team_rooms_workspace_"):
        return {}
    workspace = handler.service.team_room_workspace
    team_id = request.path_params["team_id"]
    principal = from_request(request)
    return {
        "team_rooms_workspace_list": (
            lambda: workspace.list(team_id, principal, request.query_params.get("path")),
            "Workspace listed",
            200,
        ),
        "team_rooms_workspace_create": (
            lambda: workspace.create(team_id, principal, body),
            "Workspace entry created",
            201,
        ),
        "team_rooms_workspace_write": (
            lambda: workspace.write(team_id, principal, body),
            "Workspace file saved",
            200,
        ),
        "team_rooms_workspace_rename": (
            lambda: workspace.rename(team_id, principal, body),
            "Workspace entry renamed",
            200,
        ),
        "team_rooms_workspace_delete": (
            lambda: workspace.delete(team_id, principal, body),
            "Workspace entry deleted",
            200,
        ),
    }
