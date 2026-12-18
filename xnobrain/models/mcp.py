"""Model Context Protocol server contracts."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator


class MCPConfig(BaseModel):
    servers: dict[str, dict[str, Any]] = Field(default_factory=dict)


class MCPImportApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    digest: str = Field(min_length=1, max_length=128)


class MCPServerConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    xnobrain_connection_id: str = Field(default="", min_length=1)


class MCPPackageInstall(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: str = Field(min_length=1, max_length=512)
    name: str = Field(default="", max_length=64)
    args: list[str] = Field(default_factory=list, max_length=16)
    env: dict[str, str] = Field(default_factory=dict)


class MCPPackageResolve(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: str = Field(min_length=1, max_length=512)
    name: str = Field(default="", max_length=64)
    args: list[str] = Field(default_factory=list, max_length=16)


class MCPServerMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    action: Literal["create", "set_enabled", "remove"]
    server: MCPServerConnection | None = None
    enabled: StrictBool | None = None

    @model_validator(mode="after")
    def check_action_fields(self) -> "MCPServerMutation":
        if not self.name.strip():
            raise ValueError("MCP server name is required")
        if (self.server is not None) != (self.action == "create"):
            raise ValueError("Only create requires a server")
        if (self.enabled is not None) != (self.action == "set_enabled"):
            raise ValueError("Only set_enabled requires enabled")
        return self
