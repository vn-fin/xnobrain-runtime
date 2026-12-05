"""Inputs for Brain workspace agent-edit and task/folder management tools."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class BrainAgentInspect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional agent ID to inspect in full (including SOUL.md and AGENTS.md). Omit to list all agents and available models.",
    )


class BrainAgentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=128)
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Exact model ID from brain_agent_inspect model_catalog.data (with provider prefix) or 'auto'.",
    )
    provider: str | None = Field(default=None, max_length=128)
    reasoning_effort: Literal["", "low", "medium", "high", "xhigh"] | None = None
    soul: str | None = Field(
        default=None,
        max_length=100_000,
        description="Full replacement contents for the agent's SOUL.md.",
    )
    agents_instructions: str | None = Field(
        default=None,
        max_length=100_000,
        description="Full replacement contents for the agent's workspace/AGENTS.md.",
    )
    enable_skills: list[str] | None = Field(default=None, max_length=64)
    disable_skills: list[str] | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_update_fields(self) -> "BrainAgentUpdate":
        mutable = (
            self.display_name,
            self.description,
            self.model,
            self.provider,
            self.reasoning_effort,
            self.soul,
            self.agents_instructions,
            self.enable_skills,
            self.disable_skills,
        )
        if all(value is None for value in mutable):
            raise ValueError("at least one update field is required")
        enabled = {item.strip() for item in (self.enable_skills or []) if item.strip()}
        disabled = {item.strip() for item in (self.disable_skills or []) if item.strip()}
        if enabled & disabled:
            raise ValueError("enable_skills and disable_skills cannot overlap")
        return self


class BrainTaskList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder_id: str | None = Field(default=None, max_length=128)
    department_id: str | None = Field(default=None, max_length=128)


class BrainTaskMember(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=128)
    role: str = Field(min_length=1, max_length=120)
    allowed_tools: list[str] = Field(default_factory=list, max_length=32)
    enabled: bool = True


class BrainTaskWorkflowStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    task: str = Field(min_length=1, max_length=10_000)
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    role: str | None = Field(default=None, min_length=1, max_length=120)
    needs: list[str] = Field(default_factory=list, max_length=32)
    allowed_tools: list[str] | None = Field(default=None, max_length=32)
    skills: list[str] | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=200)


class BrainTaskSave(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Omit to create a new Task (Team). Provide an existing task_id to update it.",
    )
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    folder_id: str | None = Field(
        default=None,
        max_length=128,
        description=(
            "Required when creating a Task. Task folder ID from brain_task_list or "
            "brain_task_folder_save. Every Task (team agent) must belong to a Task folder."
        ),
    )
    department_id: str | None = Field(default=None, max_length=128)
    orchestrator_id: str | None = Field(default=None, min_length=1, max_length=128)
    synthesis_agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    coordinator_prompt: str | None = Field(default=None, max_length=20_000)
    synthesis_instruction: str | None = Field(default=None, max_length=20_000)
    members: list[BrainTaskMember] | None = Field(default=None, max_length=32)
    workflow: list[BrainTaskWorkflowStep] | None = Field(default=None, max_length=64)
    shared_workspace: bool | None = None
    communication_level: int | None = Field(default=None, ge=0, le=3)
    max_parallel: int | None = Field(default=None, ge=1, le=16)
    max_depth: int | None = Field(default=None, ge=1, le=8)
    enabled: bool | None = None

    @model_validator(mode="after")
    def validate_save(self) -> "BrainTaskSave":
        if self.task_id is None and not (self.name and self.name.strip()):
            raise ValueError("name is required when creating a task")
        if self.task_id is None and not (self.folder_id and self.folder_id.strip()):
            raise ValueError(
                "folder_id is required when creating a task; create or select a Task folder first with brain_task_folder_save"
            )
        if (
            self.task_id is not None
            and "folder_id" in self.model_fields_set
            and not (self.folder_id and self.folder_id.strip())
        ):
            raise ValueError("folder_id cannot be empty; every task must belong to a Task folder")
        return self


class BrainTaskDelete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)


class BrainTaskRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(
        min_length=1,
        max_length=128,
        description="Existing Task/Team ID from brain_task_list.",
    )
    prompt: str = Field(
        min_length=1,
        max_length=20_000,
        description="Request or objective for the Team to execute.",
    )
    synthesis_instruction: str | None = Field(
        default=None,
        max_length=10_000,
        description="Optional guidance for combining parallel team stage outputs.",
    )


class BrainTaskFolderSave(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Omit to create a new Task folder. Provide folder_id to rename or reorder.",
    )
    name: str | None = Field(default=None, min_length=1, max_length=120)
    sort_order: int | None = None

    @model_validator(mode="after")
    def validate_folder_save(self) -> "BrainTaskFolderSave":
        if self.folder_id is None and not (self.name and self.name.strip()):
            raise ValueError("name is required when creating a task folder")
        if self.folder_id is not None and self.name is None and self.sort_order is None:
            raise ValueError("name or sort_order is required when updating a task folder")
        return self


class BrainTaskFolderDelete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder_id: str = Field(min_length=1, max_length=128)
