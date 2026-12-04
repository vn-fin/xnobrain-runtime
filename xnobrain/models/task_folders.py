"""Workspace-local task folder contracts for grouping personal tasks."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _clean_folder_name(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in cleaned):
        raise ValueError("folder name must contain visible text")
    return cleaned


class TaskFolderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    sort_order: int | None = Field(default=None, ge=0, le=10_000)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        return _clean_folder_name(value)


class TaskFolderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    sort_order: int | None = Field(default=None, ge=0, le=10_000)

    @field_validator("name")
    @classmethod
    def clean_optional_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _clean_folder_name(value)

    @model_validator(mode="after")
    def require_field(self) -> TaskFolderUpdate:
        if self.name is None and self.sort_order is None:
            raise ValueError("at least one field is required")
        return self


class TaskFolder(BaseModel):
    id: str
    name: str
    sort_order: int = 0
    task_count: int = 0
    created_at: str
    updated_at: str


class TaskFoldersResponse(BaseModel):
    folders: list[TaskFolder]


class TaskFolderItemResponse(BaseModel):
    folder: TaskFolder


class TaskFolderDeleteResponse(BaseModel):
    deleted: bool
    id: str
