"""Public Team Room messages, revisions, and projections."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .teams import TeamRunStatus

RoomKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
RoomVersion = Annotated[str, StringConstraints(min_length=1, max_length=160)]


class RoomArtifactRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: RoomKey
    version: RoomVersion | None = None


class RoomMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_message_id: RoomKey
    text: str = Field(max_length=20_000)
    mention_agent_id: RoomKey | None = None
    reply_to_message_id: RoomKey | None = None
    artifact_ref: RoomArtifactRef | None = None

    @model_validator(mode="after")
    def require_content(self):
        self.text = self.text.strip()
        if not self.text and self.artifact_ref is None:
            raise ValueError("Message text or an artifact reference is required")
        return self


class RoomMember(BaseModel):
    agent_id: str
    display_name: str
    avatar_url: str | None = None


class RoomLastMessage(BaseModel):
    id: str
    text: str
    created_at: str
    has_attachments: bool


class RoomSummary(BaseModel):
    room_id: str
    team_id: str
    name: str
    members: list[RoomMember]
    created_at: str
    last_message: RoomLastMessage | None


class RoomMessage(BaseModel):
    id: RoomKey
    role: Literal["user", "agent", "system"]
    text: str = Field(max_length=100_128)
    created_at: str
    has_attachments: bool = False
    agent_id: RoomKey | None = None
    turn_id: RoomKey | None = None
    reply_to_message_id: RoomKey | None = None
    client_message_id: RoomKey | None = None
    author_display_name: str | None = None
    artifact_ref: RoomArtifactRef | None = None


class RoomTurnError(BaseModel):
    code: str
    message: str


class RoomTurn(BaseModel):
    id: str
    message_id: str
    status: TeamRunStatus
    active_agent_ids: list[str]
    cancel_requested: bool
    agent_id: str | None = None
    run_id: str | None = None
    error: RoomTurnError | None = None


class RoomSnapshot(BaseModel):
    room: RoomSummary
    revision: int
    messages: list[RoomMessage]
    turns: list[RoomTurn]
    pinned_message_ids: list[str]
