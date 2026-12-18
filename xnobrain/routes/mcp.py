"""Model Context Protocol server route declarations."""

from ..models import (
    MCPConfig,
    MCPImportApproval,
    MCPPackageInstall,
    MCPPackageResolve,
    MCPServerMutation,
)
from .definition import route

ROUTES = (
    route("GET", "/agents-mcp/{agent_id}", "mcp_get", tags=("MCP",)),
    route("PUT", "/agents-mcp/{agent_id}", "mcp_put", MCPConfig, tags=("MCP",)),
    route("PATCH", "/agents-mcp/{agent_id}", "mcp_patch", MCPServerMutation, tags=("MCP",)),
    route(
        "POST",
        "/agents-mcp/{agent_id}/packages/resolve",
        "mcp_resolve_package",
        MCPPackageResolve,
        tags=("MCP",),
    ),
    route(
        "POST",
        "/agents-mcp/{agent_id}/packages",
        "mcp_install_package",
        MCPPackageInstall,
        tags=("MCP",),
    ),
    route(
        "POST",
        "/agents-mcp/{agent_id}/imported/{name}/approve",
        "mcp_approve_imported",
        MCPImportApproval,
        tags=("MCP",),
    ),
    route(
        "POST",
        "/agents-mcp/{agent_id}/imported/{name}/dismiss",
        "mcp_dismiss_imported",
        tags=("MCP",),
    ),
)
