"""MCP operation handlers."""

import asyncio
from typing import Any, Callable

from ...trusted_context import from_request

Operation = tuple[Callable[[], Any], str, int]


def operations(handler: Any, request: Any, body: dict[str, Any]) -> dict[str, Operation]:
    path = request.path_params
    service = handler.service.mcp
    context = from_request(request)
    return {
        "mcp_get": (
            lambda: asyncio.to_thread(service.get, path["agent_id"], context),
            "MCP config retrieved successfully",
            200,
        ),
        "mcp_put": (
            lambda: service.update(path["agent_id"], body, context),
            "MCP config updated successfully",
            200,
        ),
        "mcp_patch": (
            lambda: service.mutate(path["agent_id"], body, context),
            "MCP server updated successfully",
            200,
        ),
        "mcp_resolve_package": (
            lambda: asyncio.to_thread(service.resolve_package, path["agent_id"], body, context),
            "MCP package resolved successfully",
            200,
        ),
        "mcp_install_package": (
            lambda: asyncio.to_thread(service.install_package, path["agent_id"], body, context),
            "MCP package installed successfully",
            201,
        ),
        "mcp_approve_imported": (
            lambda: service.approve_imported(path["agent_id"], path["name"], body, context),
            "Imported MCP server approved successfully",
            200,
        ),
        "mcp_dismiss_imported": (
            lambda: service.dismiss_imported(path["agent_id"], path["name"], context),
            "Imported MCP server dismissed successfully",
            200,
        ),
    }
