"""Team definition and team-run contracts."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from .agents import AgentAssistRequest
from .personal_resource_definitions import ExternalAgentReference
from .workflow_execution import ExecutionContext, ResultReviewPolicy

StageModel = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class TeamWorkflowStep(BaseModel):
    model: StageModel | None = None
    id: str = Field(min_length=1, max_length=128)
    task: str = Field(min_length=1, max_length=20_000)
    agent_id: str | None = None
    role: str | None = None
    needs: list[str] = Field(default_factory=list)
    allowed_tools: list[str] | None = None
    skills: list[str] | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=1800)
    branch_key: str | None = Field(default=None, max_length=64)


class TeamAssistRequest(AgentAssistRequest):
    """One chat message that asks for an edit of a personal workflow."""

    # Agents a step may use. Control sends the ones the caller can see.
    agent_ids: list[str] | None = Field(default=None, max_length=500)


class TeamRun(BaseModel):
    task: str = Field(default="", max_length=20_000)
    workflow: list[TeamWorkflowStep] = Field(default_factory=list, max_length=64)
    synthesis: str | None = Field(default=None, max_length=20_000)
    execution_context: ExecutionContext | dict[str, Any] | None = None


TeamRunStatus = Literal["pending", "running", "completed", "failed", "cancelled"]


class TeamRunStepRecord(BaseModel):
    model: StageModel | None = None
    id: str = Field(min_length=1, max_length=128)
    agent_id: str
    role: str
    task: str = Field(default="", max_length=20_000)
    needs: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    branch_key: str | None = None
    status: TeamRunStatus = "pending"
    summary: str = ""
    summary_chars: int = 0
    error: str | None = None
    conversation_id: str | None = None
    started_at: str | None = None
    ended_at: str | None = None


class TeamRunRecord(BaseModel):
    id: str
    team_id: str
    status: TeamRunStatus = "pending"
    error: str | None = None
    mode: Literal["async", "sync"] = "async"
    task: str = ""
    synthesis_instruction: str = ""
    orchestrator_id: str = ""
    orchestrator_summary: str = ""
    created_at: str
    started_at: str | None = None
    ended_at: str | None = None
    updated_at: str
    revision: int = 0
    steps: list[TeamRunStepRecord] = Field(default_factory=list)


class TeamMember(BaseModel):
    agent_id: str
    external_agent: ExternalAgentReference | None = None
    role: str
    allowed_tools: list[str] = Field(default_factory=list)
    enabled: bool = True


class TeamCreate(BaseModel):
    coordinator_model: StageModel | None = None
    synthesis_model: StageModel | None = None
    name: str
    description: str | None = Field(default=None, max_length=2000)
    orchestrator_id: str
    coordinator_prompt: str | None = Field(default=None, max_length=20_000)
    coordinator_allowed_tools: list[str] | None = None
    coordinator_skills: list[str] | None = None
    synthesis_agent_id: str | None = None
    synthesis_allowed_tools: list[str] | None = None
    synthesis_skills: list[str] | None = None
    members: list[TeamMember] = Field(default_factory=list)
    workflow: list[TeamWorkflowStep] = Field(default_factory=list, max_length=64)
    shared_workspace: bool = False
    communication_level: Literal[0, 1, 2, 3] = 1
    synthesis_instruction: str | None = Field(default=None, max_length=20_000)
    max_parallel: int = Field(default=1, gt=0)
    max_depth: int = Field(default=1, gt=0)
    enabled: bool = True
    result_review: ResultReviewPolicy | None = None
    folder_id: str | None = Field(default=None, max_length=128)
    department_id: str | None = Field(default=None, max_length=128)

    @field_validator("folder_id", "department_id")
    @classmethod
    def clean_optional_identifier(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in cleaned):
            raise ValueError("identifier must contain visible text")
        return cleaned
