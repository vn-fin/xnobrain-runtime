"""Private Control-to-Runtime execution request."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from .team_rooms import RoomArtifactRef, RoomAttachmentRef, RoomKey, RoomMessage
from .teams import StageModel, TeamCreate, TeamRun


class OrganizationExecutionAuthority(BaseModel):
    team: TeamCreate
    capability: str = Field(min_length=64, max_length=64)
    coordinator_tokens: dict[str, str] = Field(default_factory=dict, max_length=2, repr=False)


class OrganizationRoomExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: RoomKey
    conversation_id: RoomKey | None = None
    mode: Literal["direct", "team"]
    target_agent_id: RoomKey | None = None
    input: TeamRun
    messages: list[RoomMessage]
    pinned_message_ids: list[RoomKey]
    workspace: StrictBool = False
    reply_to_message_id: RoomKey | None = None
    artifact_ref: RoomArtifactRef | None = None
    attachments: list[RoomAttachmentRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_context(self):
        if self.mode == "direct":
            if not self.target_agent_id or self.input.workflow or self.input.synthesis:
                raise ValueError("Direct room execution requires exactly one agent")
        elif self.target_agent_id is not None:
            raise ValueError("Team execution resolves agents from the workflow")
        if sum(len(row.text.encode("utf-8")) for row in self.messages) > 20_000:
            raise ValueError("Room history exceeds its UTF-8 budget")
        allowed = {row.id: row for row in self.messages}
        if len(allowed) != len(self.messages) or not set(self.pinned_message_ids) <= allowed.keys():
            raise ValueError("Room history does not contain the approved pins")
        source = allowed.get(self.reply_to_message_id)
        if self.reply_to_message_id and source is None:
            raise ValueError("Room history does not contain the selected reply")
        if self.artifact_ref is not None:
            if source is None or source.artifact_ref is None:
                raise ValueError("Room history does not contain the selected result")
            if source.artifact_ref.id != self.artifact_ref.id or (
                self.artifact_ref.version is not None
                and source.artifact_ref.version != self.artifact_ref.version
            ):
                raise ValueError("Room artifact version is outside the approved history")
        return self


class OrganizationTeamExecutionStart(OrganizationExecutionAuthority):
    # Native coordination, synthesis, 64 workflow pins, and the ordinary member default.
    coordinator_tokens: dict[str, str] = Field(default_factory=dict, max_length=67, repr=False)
    native_default_model: StageModel | None = None
    input: TeamRun | None = None
    room: OrganizationRoomExecution | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_room_fields(cls, body):
        # Older signed requests used the standard permissive Team Run envelope.
        if isinstance(body, dict) and (
            "room_context" in body or ("room" in body and body.keys() - cls.model_fields.keys())
        ):
            raise ValueError("Unrecognized room execution fields")
        return body

    @model_validator(mode="after")
    def validate_shape(self):
        if len(self.model_fields_set & {"input", "room"}) != 1 or (
            self.input is None and self.room is None
        ):
            raise ValueError("Supply exactly one of input or room")
        return self
