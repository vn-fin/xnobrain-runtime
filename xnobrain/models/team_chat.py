"""Inputs for direct team-chat workflow and teammate delegation tools."""

from pydantic import BaseModel, ConfigDict, Field


class TeamRunWorkflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: str = Field(
        min_length=1,
        max_length=20_000,
        description="User objective or request for the Team workflow to execute.",
    )
    synthesis_instruction: str | None = Field(
        default=None,
        max_length=10_000,
        description="Optional guidance when combining multiple parallel stage outputs.",
    )


class TeamCallMember(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(
        min_length=1,
        max_length=128,
        description="Member agent_id from this Team to consult or run.",
    )
    task: str = Field(
        min_length=1,
        max_length=20_000,
        description="Focused task or question for that teammate.",
    )
    context: str | None = Field(
        default=None,
        max_length=20_000,
        description="Optional upstream findings or conversation context for the teammate.",
    )
