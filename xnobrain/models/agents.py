"""Agent, profile, skill, memory, and configuration contracts."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentCreate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)


class AgentMetadataPatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    expected_revision: int | None = Field(default=None, ge=1)
    revision: int | None = Field(default=None, ge=1)
    instructions: str | None = Field(default=None, max_length=200_000)
    soul: str | None = Field(default=None, max_length=200_000)
    config: dict[str, object] | None = None


class AgentTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["draft", "mine"] | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    revision: int | None = Field(default=None, ge=1)
    input: str | None = Field(default=None, min_length=1, max_length=20_000)
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=256, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$"
    )
    allowed_tools: list[str] | None = Field(default=None, max_length=64)
    timeout_seconds: int = Field(default=60, ge=5, le=300)
    max_turns: int = Field(default=4, ge=1, le=12)


class AgentAssistMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8_000)


class AgentAssistRequest(BaseModel):
    """One chat message that asks for an edit of a personal agent."""

    model_config = ConfigDict(extra="forbid")
    input: str = Field(min_length=1, max_length=8_000)
    history: list[AgentAssistMessage] = Field(default_factory=list, max_length=20)


class ConfigPatch(BaseModel):
    model_config = ConfigDict(extra="allow")
    provider: str | None = None
    model: str | None = None
    assignment_id: str | None = Field(
        default=None, max_length=256, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$"
    )
    reasoning_effort: str | None = None
    approval_mode: str | None = None
    skills_write_approval: bool | None = None
    memory_write_approval: bool | None = None
    checkpoints_enabled: bool | None = None
    goal_max_turns: int | None = Field(default=None, ge=10, le=30)
    system_prompt: str | None = None


class SkillInstall(BaseModel):
    model_config = ConfigDict(extra="allow")
    skill_id: str | None = None
    name: str | None = None
    content: str | None = None
    source: str | None = Field(default=None, max_length=512)


class SkillSyncRequest(BaseModel):
    agent_ids: list[str] = Field(min_length=1, max_length=100)
    expected_source_revision: str | None = Field(default=None, max_length=128)


class SkillPatch(BaseModel):
    enabled: bool | None = None
    description: str | None = Field(default=None, min_length=1, max_length=1000)


class MemoryPatch(BaseModel):
    memory: str
