"""Signed personal execution input, populated only by Control."""

from pydantic import Field

from .organization_team_executions import OrganizationExecutionAuthority
from .teams import TeamRun


class PersonalDelegatedExecutionStart(OrganizationExecutionAuthority):
    input: TeamRun
    source_revision: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    source_kind: str = Field(pattern=r"^(agent_team|task)$")
