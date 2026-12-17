"""Contracts for bounded team test-runs with structured source citations."""

from typing import Any

from pydantic import BaseModel, Field

from .workflow_execution import ExecutionContext


class TeamTestRunRequest(BaseModel):
    prompt: str = Field(default="", max_length=4000)
    department_hint: str | None = Field(default=None, max_length=128)
    execution_context: ExecutionContext | dict[str, Any] | None = None
