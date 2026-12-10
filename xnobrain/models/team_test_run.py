"""Contracts for bounded team test-runs with structured source citations."""

from pydantic import BaseModel, Field


class TeamTestRunRequest(BaseModel):
    prompt: str = Field(default="", max_length=4000)
    department_hint: str | None = Field(default=None, max_length=128)
