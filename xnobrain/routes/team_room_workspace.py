"""Personal Team Room workspace routes."""

from ..models.team_room_workspace import (
    RoomWorkspaceCreate,
    RoomWorkspaceListing,
    RoomWorkspacePath,
    RoomWorkspaceRename,
    RoomWorkspaceWrite,
)
from .definition import route

_PATH = "/teams/{team_id}/room/workspace"
_TAGS = ("Team Rooms",)
_PREFIX = "team_rooms_workspace_"

ROUTES = (
    route("GET", _PATH, _PREFIX + "list", tags=_TAGS, response_data=RoomWorkspaceListing),
    route("POST", _PATH + "/create", _PREFIX + "create", RoomWorkspaceCreate, tags=_TAGS),
    route("POST", _PATH + "/write", _PREFIX + "write", RoomWorkspaceWrite, tags=_TAGS),
    route("POST", _PATH + "/rename", _PREFIX + "rename", RoomWorkspaceRename, tags=_TAGS),
    route("POST", _PATH + "/delete", _PREFIX + "delete", RoomWorkspacePath, tags=_TAGS),
    route("GET", _PATH + "/file", _PREFIX + "file", special="room_workspace_transfer", tags=_TAGS),
    route(
        "GET",
        _PATH + "/preview",
        _PREFIX + "preview",
        special="room_workspace_transfer",
        tags=_TAGS,
    ),
    route(
        "GET",
        _PATH + "/workbook",
        _PREFIX + "workbook",
        special="room_workspace_transfer",
        tags=_TAGS,
    ),
    route(
        "POST",
        _PATH + "/upload/chunk",
        _PREFIX + "upload",
        special="room_workspace_transfer",
        tags=_TAGS,
    ),
)
