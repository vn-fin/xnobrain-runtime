"""Personal Team Room workspace API contracts."""

from typing import Literal

from pydantic import BaseModel, Field

from ..repositories.team_room_workspace import ROOM_TEXT_BYTES


class RoomWorkspacePath(BaseModel):
    path: str


class RoomWorkspaceCreate(RoomWorkspacePath):
    type: Literal["file", "directory"]
    content: str | None = Field(default=None, max_length=ROOM_TEXT_BYTES)


class RoomWorkspaceWrite(RoomWorkspacePath):
    content: str = Field(max_length=ROOM_TEXT_BYTES)


class RoomWorkspaceRename(RoomWorkspacePath):
    new_name: str


class RoomWorkspaceEntry(RoomWorkspacePath):
    name: str
    type: Literal["file", "directory"]
    size_bytes: int
    can_write: bool


class RoomWorkspaceListing(RoomWorkspacePath):
    team_id: str
    can_write: bool
    entries: list[RoomWorkspaceEntry]
