"""HTTP operation bindings for per-agent extensions."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from pydantic import ValidationError

from ...models.extensions import PluginMcpReconnect
from ...services.base import ServiceError
from ...trusted_context import from_request

Operation = tuple[Callable[[], Any], str, int]


def operations(handler: Any, request: Any, body: dict[str, Any]) -> dict[str, Operation]:
    path, service = request.path_params, handler.service.extensions
    context = lambda: from_request(request)
    entries = {
        "extensions_provider_connection_put": (
            lambda: service.set_provider_connection(
                path["agent_id"], path["plugin_id"], body, context()
            ),
            "provider connection saved",
            200,
        ),
        "extensions_provider_connection_delete": (
            lambda: service.set_provider_connection(
                path["agent_id"], path["plugin_id"], None, context()
            ),
            "provider connection removed",
            200,
        ),
        "extensions_capabilities": (
            service.capabilities,
            "extension capabilities retrieved",
            200,
        ),
        "extensions_marketplaces_list": (
            lambda: service.list_marketplaces(context()),
            "plugin marketplaces retrieved",
            200,
        ),
        "extensions_marketplaces_add": (
            lambda: service.add_marketplace(body.get("source"), context()),
            "plugin marketplace added",
            201,
        ),
        "extensions_marketplaces_refresh": (
            lambda: service.refresh_marketplace(path["marketplace_id"], context()),
            "plugin marketplace refreshed",
            200,
        ),
        "extensions_marketplaces_delete": (
            lambda: service.delete_marketplace(path["marketplace_id"], context()),
            "plugin marketplace deleted",
            200,
        ),
        "extensions_plugins_list": (
            lambda: service.list_plugins(path["agent_id"], context()),
            "extensions retrieved",
            200,
        ),
        "extensions_plugin_mcp_connection_put": (
            lambda: service.set_plugin_mcp_connection(
                path["agent_id"], path["plugin_id"], path["server_name"], body, context()
            ),
            "plugin MCP connection saved",
            200,
        ),
        "extensions_plugin_mcp_connection_delete": (
            lambda: service.delete_plugin_mcp_connection(
                path["agent_id"], path["plugin_id"], path["server_name"], context()
            ),
            "plugin MCP connection removed",
            200,
        ),
        "extensions_plugin_mcp_reconnect": (
            lambda: _reconnect_plugin_mcp(),
            "plugin MCP reconnect requested",
            200,
        ),
        "extensions_catalog_install": (
            lambda: service.install_catalog(path["agent_id"], body, context()),
            "catalog integration configured",
            200,
        ),
        "extensions_plugin_approval": (
            lambda: service.approve_plugin(path["agent_id"], path["plugin_id"], body, context()),
            "plugin approval updated",
            200,
        ),
        "extensions_plugin_enable": (
            lambda: service.set_plugin_enabled(
                path["agent_id"], path["plugin_id"], True, context()
            ),
            "plugin enabled",
            200,
        ),
        "extensions_plugin_disable": (
            lambda: service.set_plugin_enabled(
                path["agent_id"], path["plugin_id"], False, context()
            ),
            "plugin disabled",
            200,
        ),
        "extensions_plugin_visibility": (
            lambda: service.set_plugin_visibility(
                path["agent_id"], path["plugin_id"], body, context()
            ),
            "plugin visibility updated",
            200,
        ),
        "extensions_plugin_probe": (
            lambda: service.create_operation(
                path["agent_id"],
                {"kind": "probe", "plugin_id": path["plugin_id"], **body},
                context(),
            ),
            "extension probe accepted",
            202,
        ),
        "extensions_plugin_disconnect": (
            lambda: service.disconnect_catalog(
                path["agent_id"],
                path["plugin_id"],
                context(),
                remove=str(request.query_params.get("remove", "")).strip().lower()
                in {"1", "true", "yes"},
                kind=str(request.query_params.get("kind", "")).strip().lower() or None,
            ),
            "extension disconnected",
            200,
        ),
        "integrations_operation_apply": (
            lambda: service.apply_integration_operation(path["agent_id"], body, context()),
            "integration operation applied",
            200,
        ),
        "integrations_operation_get": (
            lambda: service.get_integration_operation(path["agent_id"], path["op_id"], context()),
            "integration operation retrieved",
            200,
        ),
        "extensions_operation_create": (
            lambda: service.create_operation(path["agent_id"], body, context()),
            "extension operation accepted",
            202,
        ),
        "extensions_operations_list": (
            lambda: service.list_operations(path["agent_id"], context()),
            "extension operations retrieved",
            200,
        ),
        "extensions_operation_get": (
            lambda: service.get_operation(path["agent_id"], path["operation_id"], context()),
            "extension operation retrieved",
            200,
        ),
        "extensions_operation_cancel": (
            lambda: service.cancel_operation(path["agent_id"], path["operation_id"], context()),
            "extension operation cancellation requested",
            200,
        ),
        "extensions_tools_list": (
            lambda: service.list_toolsets(path["agent_id"], context()),
            "toolsets retrieved",
            200,
        ),
        "extensions_tools_patch": (
            lambda: service.set_toolset(path["agent_id"], path["toolset"], body, context()),
            "toolset updated",
            200,
        ),
        "extensions_hooks_list": (
            lambda: service.list_hooks(path["agent_id"], context()),
            "hooks retrieved",
            200,
        ),
        "extensions_hook_create": (
            lambda: service.create_hook(path["agent_id"], body, context()),
            "hook created pending approval",
            201,
        ),
        "extensions_hook_approval": (
            lambda: service.approve_hook(path["agent_id"], path["hook_id"], body, context()),
            "hook approval updated",
            200,
        ),
        "extensions_hook_enable": (
            lambda: service.set_hook_enabled(path["agent_id"], path["hook_id"], True, context()),
            "hook enabled",
            200,
        ),
        "extensions_hook_disable": (
            lambda: service.set_hook_enabled(path["agent_id"], path["hook_id"], False, context()),
            "hook disabled",
            200,
        ),
        "extensions_hook_delete": (
            lambda: service.delete_hook(path["agent_id"], path["hook_id"], context()),
            "hook deleted",
            200,
        ),
    }

    async def in_worker_thread(operation: Callable[[], Any]) -> Any:
        return await asyncio.to_thread(operation)

    async def _reconnect_plugin_mcp() -> Any:
        params: dict[str, Any] = dict(request.query_params)
        raw = await request.body()
        if raw and raw.strip():
            try:
                parsed = PluginMcpReconnect.model_validate_json(raw)
            except (ValidationError, ValueError) as error:
                raise ServiceError(
                    "Extension input is invalid", status=422, code="invalid_request"
                ) from error
            params.update(parsed.model_dump(exclude_unset=True))
        return await asyncio.to_thread(
            service.reconnect_plugin_mcp,
            path["agent_id"],
            context(),
            params,
        )

    wrapped: dict[str, Operation] = {}
    for name, (operation, message, status) in entries.items():
        if name == "extensions_plugin_mcp_reconnect":
            wrapped[name] = (operation, message, status)
        else:
            wrapped[name] = (
                lambda operation=operation: in_worker_thread(operation),
                message,
                status,
            )
    return wrapped
