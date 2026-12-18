"""Read-only Brain tool that reports live integration state."""

import copy
import json
import re
import threading
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import feature_flags
from ..services.base import ServiceError
from . import control_mcp
from .channel_platforms import get_platform
from .integration_connect_tools import (
    _catalog_installable,
    _ConnectError,
    bind_run,
    current_binding,
    resolve_target,
)

_LOCK = threading.RLock()
_SCHEMAS = {}

TOOL_NAME = "xnobrain_integration_status"
TOOLSET = "xnobrain_integration_status"
SECTIONS = ("channels", "mcp", "plugins", "toolsets", "catalog", "actions")
CONNECT_KINDS = (
    "catalog_mcp",
    "plugin_mcp",
    "custom_mcp",
    "manage_mcp",
    "channel",
    "toolset",
    "library_plugin",
)
MAX_CATALOG_MATCHES = 5
MAX_QUERY_CHARS = 80
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,80}$")
INSTRUCTION = (
    "Report this live state to the user. Do not invent channels, apps, plugins, "
    "or toolsets; call this tool again after the user finishes a card."
)


class IntegrationStatusArguments(BaseModel):
    """Arguments accepted by the status tool; read-only and secret-free."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str | None = None
    sections: list[Literal["channels", "mcp", "plugins", "toolsets", "catalog", "actions"]] | None = (
        None
    )
    catalog_query: str | None = Field(default=None, max_length=MAX_QUERY_CHARS)


def _error(code: str) -> str:
    return json.dumps({"success": False, "error": {"code": code}})


def _error_code(error: Exception, fallback: str) -> str:
    code = getattr(error, "code", "") or ""
    return str(code) if isinstance(code, str) and _ERROR_CODE_RE.fullmatch(code) else fallback


def _requested_sections(sections: list[str] | None) -> tuple[str, ...]:
    if sections is None:
        return SECTIONS
    selected = []
    for section in sections:
        if section in SECTIONS and section not in selected:
            selected.append(section)
    return tuple(selected)


def call(name, args, **kwargs):
    session = str(kwargs.get("session_id") or "")
    binding = current_binding(session)
    if binding is None:
        return _error("integration_connect_authority_required")
    service, channels_service, trusted, _host_authority, mcp_grant, mcp_service = binding
    try:
        request = IntegrationStatusArguments.model_validate(args or {})
        target, organization_id = resolve_target(trusted, request.agent_id)
        can_manage = _authorize_read(service, target, trusted)
        payload = _status_payload(
            service,
            channels_service,
            mcp_service,
            trusted,
            target,
            organization_id,
            mcp_grant,
            request,
            can_manage,
        )
    except ValidationError:
        return _error("invalid_integration_status_request")
    except _ConnectError as error:
        return _error(error.code)
    except ServiceError as error:
        return _error(error.code or "integration_status_failed")
    except Exception:
        # Never expose exception text or argument values through the tool result.
        return _error("integration_status_failed")
    return json.dumps(
        {"success": True, "status": payload, "instruction": INSTRUCTION},
        ensure_ascii=False,
    )


def _authorize_read(service, target: str, trusted) -> bool:
    """Authorize the target once before any section reads state.

    Channel state has no owner check of its own, so this must run first. A
    missing extensions service fails the whole tool instead of exposing
    channels; a profile ownership failure returns that error unchanged.
    """
    authorize = getattr(service, "authorize_read", None)
    if not callable(authorize):
        raise ServiceError(
            "Integration status authorization is unavailable",
            status=503,
            code="integration_status_authority_unavailable",
        )
    result = authorize(target, trusted)
    if not result:
        raise _ConnectError("integration_connect_authority_required")
    return True


def _status_payload(
    service,
    channels_service,
    mcp_service,
    trusted,
    target: str,
    organization_id: str,
    mcp_grant: str,
    request: IntegrationStatusArguments,
    can_manage: bool,
) -> dict:
    payload = {
        "authority": {
            "kind": "organization" if organization_id else "personal",
            "agent_id": target,
            "can_manage": bool(can_manage),
        }
    }
    sections = _requested_sections(request.sections)
    if "channels" in sections:
        payload["channels"] = _section(
            lambda: _channels_section(channels_service, target),
            "channels_unavailable",
            feature_flags.FEATURE_AGENT_CHANNELS,
        )
    if "mcp" in sections:
        payload["mcp"] = _section(
            lambda: _mcp_section(service, mcp_service, target, trusted),
            "mcp_unavailable",
            feature_flags.FEATURE_AGENT_EXTENSIONS,
        )
    if "plugins" in sections:
        payload["plugins"] = _section(
            lambda: _plugins_section(service, target, trusted),
            "plugins_unavailable",
            feature_flags.FEATURE_AGENT_EXTENSIONS,
        )
    if "toolsets" in sections:
        payload["toolsets"] = _section(
            lambda: _toolsets_section(service, target, trusted),
            "toolsets_unavailable",
            feature_flags.FEATURE_AGENT_EXTENSIONS,
        )
    if "catalog" in sections:
        payload["catalog"] = _section(
            lambda: _catalog_section(service, mcp_grant, request.catalog_query),
            "catalog_failed",
            feature_flags.FEATURE_AGENT_EXTENSIONS,
        )
    if "actions" in sections:
        payload["actions"] = _actions_section()
    return payload


def _section(read, fallback: str, feature: str) -> dict:
    if not feature_flags.enabled(feature):
        return {"status": "disabled"}
    try:
        return read()
    except Exception as error:  # noqa: BLE001 - one section must not hide the rest
        return {"error": _error_code(error, fallback)}


def _unavailable(code: str) -> ServiceError:
    return ServiceError("Integration status is unavailable", status=503, code=code)


def _channels_section(channels_service, target: str) -> dict:
    if channels_service is None:
        raise _unavailable("channels_unavailable")
    payload = channels_service.list_channels(target)
    states = payload.get("channels") if isinstance(payload, dict) else None
    items = []
    for state in states if isinstance(states, list) else []:
        if not isinstance(state, dict):
            continue
        platform = str(state.get("platform") or "").strip()
        if not platform:
            continue
        entry = get_platform(platform)
        status = str(state.get("status") or "unknown").strip()[:40]
        items.append(
            {
                "platform": platform[:64],
                "name": entry.label if entry is not None else platform[:64],
                "enabled": bool(state.get("enabled")),
                "connected": status == "connected",
                "state": status,
            }
        )
    return {
        "social_tools": bool(payload.get("social_tools")) if isinstance(payload, dict) else False,
        "items": items,
    }


def _plugins_inventory(service, target: str, trusted) -> dict:
    if service is None:
        raise _unavailable("plugins_unavailable")
    inventory = service.list_plugins(
        target,
        trusted,
        recover_publication=False,
        read_only=True,
    )
    return inventory if isinstance(inventory, dict) else {}


def _plugins_section(service, target: str, trusted) -> dict:
    inventory = _plugins_inventory(service, target, trusted)
    plugins = inventory.get("plugins")
    rows = []
    for plugin in plugins if isinstance(plugins, list) else []:
        if not isinstance(plugin, dict):
            continue
        approval = plugin.get("approval") if isinstance(plugin.get("approval"), dict) else {}
        servers = []
        for server in plugin.get("mcp_servers") or []:
            if not isinstance(server, dict) or not server.get("name"):
                continue
            chat_status = str(server.get("chat_status") or "unknown").strip()[:40]
            servers.append(
                {
                    "name": str(server.get("name"))[:200],
                    "auth_kind": str(server.get("auth_kind") or "none")[:20],
                    "chat_status": chat_status,
                    "connected": chat_status == "connected",
                }
            )
        rows.append(
            {
                "id": str(plugin.get("id") or "")[:200],
                "name": str(plugin.get("name") or plugin.get("id") or "")[:200],
                "version": str(plugin.get("version") or "")[:80],
                "enabled": bool(plugin.get("enabled")),
                "approval": {
                    "required": bool(approval.get("required")),
                    "approved": bool(approval.get("approved")),
                },
                "mcp_servers": servers,
            }
        )
    return {"items": rows}


def _mcp_section(service, mcp_service, target: str, trusted) -> dict:
    inventory = _plugins_inventory(service, target, trusted)
    managed = []
    for row in inventory.get("mcp_servers") or []:
        if not isinstance(row, dict) or not row.get("server_name"):
            continue
        chat_status = str(row.get("status") or "configured").strip()[:40]
        managed.append(
            {
                "catalog_id": str(row.get("catalog_id") or "")[:200],
                "server_name": str(row.get("server_name"))[:200],
                "enabled": bool(row.get("enabled")),
                "connected": bool(row.get("connected")),
                "chat_status": chat_status,
                "auth_configured": bool(row.get("auth_configured")),
            }
        )
    return {
        "managed": managed,
        "unmanaged": _unmanaged_servers(mcp_service, target, trusted),
    }


def _unmanaged_servers(mcp_service, target: str, trusted) -> list[dict]:
    if mcp_service is None:
        return []
    payload = mcp_service.get(target, trusted)
    servers = payload.get("servers") if isinstance(payload, dict) else None
    chat = payload.get("chat_status") if isinstance(payload, dict) else None
    chat = chat if isinstance(chat, dict) else {}
    missing = payload.get("missing_env") if isinstance(payload, dict) else None
    missing = missing if isinstance(missing, dict) else {}
    # Servers Brain installed through xnobrain_capability: it may remove or update
    # them itself, so they must not read as "unmanaged" (that sends it to the card).
    try:
        installed = getattr(mcp_service, "brain_package_info", lambda *_: {})(target, trusted)
    except Exception:  # noqa: BLE001 - provenance is advisory; never fail the status read
        installed = {}
    installed = installed if isinstance(installed, dict) else {}
    rows = []
    for name, server in sorted((servers or {}).items(), key=lambda item: str(item[0])):
        if not isinstance(server, dict):
            continue
        row = {
            "name": str(name)[:200],
            "unmanaged": name not in installed,
            "enabled": _server_enabled(server),
            "transport": "stdio" if server.get("command") else "url",
            "chat_status": str(chat.get(name) or "unknown")[:40],
        }
        if name in installed:
            # Remove or update it with xnobrain_capability, not with a card.
            row["brain_installed"] = True
        if isinstance(missing.get(name), list) and missing[name]:
            # Names only: a server missing these values is not usable yet.
            row["missing_env"] = [str(key)[:128] for key in missing[name][:16]]
        url = _public_url(server.get("url"))
        if url:
            row["url"] = url
        rows.append(row)
    return rows


def _server_enabled(server: dict) -> bool:
    value = server.get("enabled", True)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off", "disabled"}


def _public_url(value) -> str:
    """Keep only the scheme, host and path; drop userinfo, query and fragment."""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port:
        host = f"{host}:{port}"
    return f"{parsed.scheme}://{host}{parsed.path or ''}"[:500]


def _toolsets_section(service, target: str, trusted) -> dict:
    if service is None:
        raise _unavailable("toolsets_unavailable")
    inventory = service.list_toolsets(target, trusted, read_only=True)
    rows = []
    for item in inventory.get("toolsets") or []:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "name": str(item.get("id") or item.get("name") or "")[:200],
                "enabled": bool(item.get("enabled")),
                "mutable": bool(item.get("mutable")),
                "available": bool(item.get("available")),
            }
        )
    return {"items": rows}


def _catalog_section(service, mcp_grant: str, catalog_query: str | None) -> dict:
    if not str(mcp_grant or "").strip():
        return {"status": "unavailable", "count": 0}
    try:
        catalog = control_mcp.fetch_catalog(mcp_grant)
    except ValueError:
        return {"status": "unavailable", "count": 0}
    entries = catalog.get("entries") if isinstance(catalog, dict) else None
    entries = [item for item in entries if isinstance(item, dict)] if isinstance(entries, list) else []
    result = {"status": "available", "count": len(entries)}
    query = str(catalog_query or "").strip().casefold()
    if query:
        engine_capabilities = None
        if service is not None:
            try:
                capabilities = service.capabilities()
                engine_capabilities = (
                    capabilities.get("engine_capabilities")
                    if isinstance(capabilities, dict)
                    else None
                )
            except Exception:  # noqa: BLE001 - installable falls back to entry rules
                engine_capabilities = None
        matches = []
        for entry in entries:
            entry_id = str(entry.get("id") or "")
            name = str(entry.get("name") or entry_id)
            if query not in entry_id.casefold() and query not in name.casefold():
                continue
            auth = entry.get("mcp", {}).get("auth") if isinstance(entry.get("mcp"), dict) else {}
            auth = auth if isinstance(auth, dict) else {}
            matches.append(
                {
                    "id": entry_id[:200],
                    "name": name[:200],
                    "auth_kind": str(auth.get("kind") or "none")[:20],
                    "installable": _catalog_installable(entry, engine_capabilities),
                }
            )
            if len(matches) >= MAX_CATALOG_MATCHES:
                break
        result["matches"] = matches
    return result


def _actions_section() -> dict:
    extensions = feature_flags.enabled(feature_flags.FEATURE_AGENT_EXTENSIONS)
    kinds = []
    if extensions:
        kinds.extend(
            [
                "catalog_mcp",
                "plugin_mcp",
                "custom_mcp",
                "manage_mcp",
                "toolset",
                "library_plugin",
            ]
        )
    if feature_flags.enabled(feature_flags.FEATURE_AGENT_CHANNELS):
        kinds.append("channel")
    return {
        "connect_kinds": [kind for kind in CONNECT_KINDS if kind in kinds],
        # When a card kind is available the Brain must use it; the page paths
        # remain only as a fallback for workspaces without that kind.
        "toolset_changes": (
            "kind='toolset' card; the user confirms the change" if extensions else "agent Tools tab"
        ),
        "library_plugin_changes": (
            "kind='library_plugin' card: install -> scan -> review -> approve -> enable; "
            "the user confirms each step"
            if extensions
            else "Plugins page: install -> scan -> review -> approve -> enable"
        ),
        "social_tools": "owner switch, not a toolset; use kind='channel' settings",
    }


def _function_schema() -> dict:
    return {
        "name": TOOL_NAME,
        "description": (
            "Read the live integration state of the target agent before connecting, "
            "installing, enabling, or troubleshooting anything. Reports the agent's "
            "channels with their state, managed and unmanaged MCP servers, installed "
            "plugins with approval and declared MCP state, toolsets, and the Control "
            "catalog. Pass catalog_query when the user names an app or service. It is "
            "read-only: it never installs, connects, changes settings, or accepts "
            "credentials. Call it again after the user finishes a connect card."
        ),
        "parameters": IntegrationStatusArguments.model_json_schema(),
    }


def register_tools(profile_dir):
    """Register the tool in the profile's registry scope."""
    from hermes_constants import hermes_home_key
    from tools.registry import registry

    scope = hermes_home_key(profile_dir)
    with _LOCK:
        function = _function_schema()
        _SCHEMAS[TOOL_NAME] = {"type": "function", "function": function}
        if registry.get_entry(TOOL_NAME, scope=scope) is not None:
            return
        registry.register(
            name=TOOL_NAME,
            toolset=TOOLSET,
            schema=function,
            handler=lambda args, _name=TOOL_NAME, **kw: call(_name, args, **kw),
            description=function["description"],
            scope=scope,
        )


def install_tools(agent, session, profile_dir):
    if current_binding(session) is None or int(getattr(agent, "_delegate_depth", 0) or 0):
        return
    register_tools(profile_dir)
    with _LOCK:
        schemas = copy.deepcopy(list(_SCHEMAS.values()))
    existing = {tool.get("function", {}).get("name") for tool in getattr(agent, "tools", [])}
    agent.tools = list(getattr(agent, "tools", []) or []) + [
        tool for tool in schemas if tool["function"]["name"] not in existing
    ]
    agent.valid_tool_names = set(getattr(agent, "valid_tool_names", set())) | set(_SCHEMAS)
    enabled = getattr(agent, "enabled_toolsets", None)
    if enabled is not None and TOOLSET not in enabled:
        agent.enabled_toolsets = sorted({*enabled, TOOLSET})
