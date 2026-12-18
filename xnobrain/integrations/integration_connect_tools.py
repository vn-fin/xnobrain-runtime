"""Brain connection cards and run-scoped, approval-gated capabilities."""

import copy
import ipaddress
import json
import re
import threading
import uuid
from contextlib import contextmanager
from difflib import get_close_matches
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..defaults import BRAIN_AGENT_ID
from ..feature_flags import FEATURE_AGENT_EXTENSIONS
from ..feature_flags import enabled as feature_enabled
from ..services.base import ServiceError
from ..services.conversation_authority import HostAuthority
from ..trusted_context import TrustedRequestContext
from . import capability_tools, control_mcp
from .channel_platforms import PLATFORMS, ChannelPlatformId, get_platform, platform_ids

_LOCK = threading.RLock()
_BINDINGS = {}
_CAPABILITIES = {}
_SCHEMAS = {}

TOOL_NAME = "xnobrain_integration_connect"
TOOLSET = "xnobrain_integration_connect"
CONNECT_KINDS = {
    "catalog_mcp",
    "plugin_mcp",
    "custom_mcp",
    "manage_mcp",
    "toolset",
    "library_plugin",
}
CHANNEL_KIND = "channel"
TOOLSET_KIND = "toolset"
LIBRARY_PLUGIN_KIND = "library_plugin"
CHANNEL_PLATFORMS = set(platform_ids())
AUTH_KINDS = {"oauth", "api_key", "none"}
SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Channel messaging tools live behind the agent's social-tools owner switch,
# never behind a toolset toggle.
SOCIAL_TOOLSETS = {
    "social_tools",
    "social_channels",
    "xnobrain_channels",
    "channels",
}
MAX_CATALOG_CANDIDATES = 5
_CONNECT_PLATFORM_EXAMPLES = " or ".join(
    f"platform='{entry.id}' for {entry.label}" for entry in PLATFORMS.values()
)
CLI_INTEGRATION_RULE = (
    "Never install, enable or connect plugins, MCP servers or toolsets with "
    "`agent plugins`, `agent mcp` or `agent tools` commands, for any agent."
)
CONNECT_GUIDANCE = (
    "When the user asks to add, connect or sign in to an MCP server, integration, "
    "connector or app (for example Notion or Todoist), or to connect "
    f"{' or '.join(entry.label for entry in PLATFORMS.values())}, call "
    "xnobrain_integration_connect first. Use kind='channel' with "
    f"{_CONNECT_PLATFORM_EXAMPLES}. For an "
    "app, try kind='catalog_mcp' with catalog_id set to the lowercase app name "
    "first (for example 'composio'); the XNOBrain catalog is not the Hermes plugin "
    "index, so do not use `hermes plugins search` to decide. When the user says "
    '"plugin", "app" or a service name, use kind=\'catalog_mcp\'; use '
    "kind='plugin_mcp' only for an MCP server declared by a plugin already installed "
    "on the agent. If the result is "
    "catalog_unknown, retry with one of its candidates; use kind='custom_mcp' only "
    "when no candidate fits, and it accepts an optional server_name. To list or "
    "disconnect an agent's MCP servers, use kind='manage_mcp', but only when the "
    "user asks for that; never add it to an add or connect request. It shows a connect "
    "card where the user enters credentials or signs in. Do not use "
    "`agent mcp add`, the terminal or config edits for this, and never ask for API "
    "keys, tokens or QR callback values in chat. To change one of the agent's "
    "toolsets, use kind='toolset' with the toolset id and enabled=true or false; "
    "social channel tools are not a toolset and always use kind='channel'. To "
    "install or enable an executable Library plugin, use kind='library_plugin' with "
    "the catalog plugin_id. Both show a card, and only the user confirms the change. "
    "When you are unsure what the "
    "agent already has, call xnobrain_integration_status first and follow the "
    "brain-integrations skill. " + CLI_INTEGRATION_RULE
)
INSTRUCTION = (
    "A connect card is shown in the web chat. Ask the user to finish there. "
    "Never ask for credentials in chat."
)
ORGANIZATION_CONNECT_GUIDANCE = (
    "When an organization administrator asks to connect a messaging channel, an MCP "
    "server, integration, connector or app, call xnobrain_integration_connect. Use "
    "kind='channel' with the requested platform, or kind='catalog_mcp' (then "
    "kind='plugin_mcp', 'custom_mcp' or 'manage_mcp') for an agent this organization "
    'workspace manages. When the administrator says "plugin", "app" or a service '
    "name, use kind='catalog_mcp'; use kind='plugin_mcp' only for an MCP server "
    "declared by a plugin already installed on this agent. The card configures this "
    "agent. Never ask for tokens, API keys or QR callback values in chat. To change "
    "a toolset, use kind='toolset' with the toolset id and enabled=true or false; "
    "social channel tools are not a toolset and always use kind='channel'. To "
    "install or enable an executable Library plugin, use kind='library_plugin' with "
    "the catalog plugin_id. Both show a card, and only the user confirms. When you "
    "are unsure what the agent already has, call xnobrain_integration_status first "
    "and follow the brain-integrations skill. " + CLI_INTEGRATION_RULE
)


class IntegrationConnectArguments(BaseModel):
    """Arguments accepted by the connect tool; never contains a secret field."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "catalog_mcp",
        "plugin_mcp",
        "custom_mcp",
        "manage_mcp",
        "channel",
        "toolset",
        "library_plugin",
    ]
    agent_id: str | None = None
    platform: ChannelPlatformId | None = None
    catalog_id: str | None = None
    plugin_id: str | None = None
    server_name: str | None = None
    url: str | None = None
    toolset: str | None = Field(default=None, max_length=128)
    enabled: bool | None = None
    reason: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_kind_fields(self) -> "IntegrationConnectArguments":
        if self.kind == CHANNEL_KIND:
            if self.platform not in CHANNEL_PLATFORMS:
                raise ValueError("channel connect requires a supported platform")
            if any(
                value is not None
                for value in (
                    self.catalog_id,
                    self.plugin_id,
                    self.server_name,
                    self.url,
                    self.toolset,
                    self.enabled,
                )
            ):
                raise ValueError("channel connect accepts no MCP fields")
            return self
        if self.platform is not None:
            raise ValueError("platform is only valid for channel connect")
        if self.kind == TOOLSET_KIND:
            if not str(self.toolset or "").strip() or self.enabled is None:
                raise ValueError("toolset connect requires a toolset and enabled")
            if any(
                value is not None
                for value in (self.catalog_id, self.plugin_id, self.server_name, self.url)
            ):
                raise ValueError("toolset connect accepts no MCP fields")
            return self
        if self.kind == LIBRARY_PLUGIN_KIND:
            if not str(self.plugin_id or "").strip():
                raise ValueError("library plugin connect requires a plugin_id")
            if any(
                value is not None
                for value in (
                    self.catalog_id,
                    self.server_name,
                    self.url,
                    self.toolset,
                    self.enabled,
                )
            ):
                raise ValueError("library plugin connect accepts no MCP fields")
            return self
        if self.toolset is not None or self.enabled is not None:
            raise ValueError("toolset and enabled are only valid for kind='toolset'")
        return self


class _ConnectError(Exception):
    def __init__(self, code: str, candidates: list[str] | None = None):
        super().__init__(code)
        self.code = code
        self.candidates = candidates


def _error(code: str, candidates: list[str] | None = None) -> str:
    error: dict[str, object] = {"code": code}
    if candidates is not None:
        error["candidates"] = candidates
    return json.dumps({"success": False, "error": error})


def call(name, args, **kwargs):
    session = str(kwargs.get("session_id") or "")
    binding = current_binding(session)
    if binding is None:
        return _error("integration_connect_authority_required")
    service, channels_service, trusted, host_authority, mcp_grant = binding[:5]
    try:
        request = IntegrationConnectArguments.model_validate(args or {})
        payload = _connect_request(
            service,
            channels_service,
            request,
            trusted,
            host_authority,
            mcp_grant,
        )
    except ValidationError:
        return _error("invalid_integration_connect_request")
    except _ConnectError as error:
        return _error(error.code, error.candidates)
    except ServiceError as error:
        return _error(error.code or "integration_connect_failed")
    except Exception:
        # Never expose exception text or argument values through the tool result.
        return _error("integration_connect_failed")
    return json.dumps(
        {"success": True, "connect_request": payload, "instruction": INSTRUCTION},
        ensure_ascii=False,
    )


def current_binding(session):
    """Return the verified binding for a run, shared by the connect tools."""
    with _LOCK:
        return _BINDINGS.get(str(session or ""))


def resolve_target(
    trusted,
    requested_agent_id=None,
    *,
    allow_organization_channel: bool = False,
) -> tuple[str, str]:
    """Resolve and authorize the agent targeted by an integration card.

    Organization workspaces may act only on the single agent named by the
    Control-signed management grant. Channel connects keep their historical
    owner check inside the channel service, so only callers that explicitly
    allow it may skip the grant requirement.
    """
    organization_id = str(getattr(trusted, "organization_id", "") or "")
    managed_agent_id = str(getattr(trusted, "channel_manage_agent_id", "") or "")
    target = str(requested_agent_id or managed_agent_id or BRAIN_AGENT_ID).strip()
    has_subject = isinstance(trusted, TrustedRequestContext) and bool(trusted.subject)
    if (
        organization_id
        and not allow_organization_channel
        and not (managed_agent_id and has_subject and target == managed_agent_id)
    ):
        raise _ConnectError("integration_connect_authority_required")
    if not target:
        raise _ConnectError("agent_not_found")
    if not allow_organization_channel and not has_subject:
        raise _ConnectError("trusted_context_required")
    return target, organization_id


def _connect_request(
    service,
    channels_service,
    request: IntegrationConnectArguments,
    trusted,
    host_authority,
    mcp_grant: str = "",
) -> dict:
    target, organization_id = resolve_target(
        trusted,
        request.agent_id,
        allow_organization_channel=request.kind == CHANNEL_KIND,
    )
    if request.kind == CHANNEL_KIND:
        if channels_service is None:
            raise _ConnectError("channel_connect_unavailable")
        try:
            channels_service.connect_target(
                target,
                trusted=trusted,
                host_authority=host_authority,
            )
        except ServiceError as error:
            if error.code in {"not_found", "agent_not_found"}:
                raise _ConnectError("agent_not_found") from error
            raise
        payload = _channel_request(request, target)
        if organization_id:
            payload["organization_id"] = organization_id
    elif request.kind == TOOLSET_KIND:
        try:
            payload = _toolset_request(service, request, target, trusted)
        except ServiceError as error:
            if error.code in {"not_found", "agent_not_found"}:
                raise _ConnectError("agent_not_found") from error
            raise
    elif request.kind == LIBRARY_PLUGIN_KIND:
        try:
            payload = _library_plugin_request(service, request, target, trusted, mcp_grant)
        except ServiceError as error:
            if error.code in {"not_found", "agent_not_found"}:
                raise _ConnectError("agent_not_found") from error
            raise
    else:
        try:
            service.connect_target(target, trusted)
        except ServiceError as error:
            if error.code in {"not_found", "agent_not_found"}:
                raise _ConnectError("agent_not_found") from error
            raise
        if request.kind == "catalog_mcp":
            payload = _catalog_request(service, request, target, mcp_grant)
        elif request.kind == "plugin_mcp":
            try:
                payload = _plugin_request(service, request, target, trusted)
            except _ConnectError as error:
                if error.code != "plugin_mcp_unknown":
                    raise
                payload = _plugin_catalog_fallback(service, request, target, mcp_grant)
        elif request.kind == "manage_mcp":
            payload = _manage_request(target)
        else:
            payload = _custom_request(request, target)

    reason = str(request.reason or "").strip()[:200]
    if reason:
        payload["reason"] = reason
    return payload


def _channel_request(request: IntegrationConnectArguments, target: str) -> dict:
    entry = get_platform(request.platform or "")
    if entry is None:
        raise _ConnectError("invalid_channel_platform")
    return {
        "id": uuid.uuid4().hex,
        "kind": CHANNEL_KIND,
        "agent_id": target,
        "display_name": entry.label,
        "auth_kind": entry.connect_auth_kind,
        "platform": entry.id,
    }


def _catalog_request(
    service,
    request: IntegrationConnectArguments,
    target: str,
    mcp_grant: str = "",
) -> dict:
    try:
        catalog = control_mcp.fetch_catalog(mcp_grant)
    except ValueError as error:
        raise _ConnectError("catalog_unavailable") from error
    entries = catalog.get("entries")
    if not isinstance(entries, list):
        raise _ConnectError("catalog_unknown")
    catalog_id = str(request.catalog_id or "").strip()
    entry = next(
        (item for item in entries if isinstance(item, dict) and item.get("id") == catalog_id),
        None,
    )
    if entry is None:
        raise _ConnectError("catalog_unknown", _catalog_candidates(entries, catalog_id))
    capabilities = service.capabilities()
    engine_capabilities = (
        capabilities.get("engine_capabilities") if isinstance(capabilities, dict) else None
    )
    if not _catalog_installable(entry, engine_capabilities):
        raise _ConnectError("catalog_unsupported")

    mcp = entry.get("mcp") if isinstance(entry.get("mcp"), dict) else {}
    auth = mcp.get("auth") if isinstance(mcp.get("auth"), dict) else {}
    auth_kind = str(auth.get("kind") or "none")
    # The card describes credentials the user must supply. Control still
    # authenticates the platform route after the user chooses to enable it.
    if auth_kind == "platform" and mcp.get("endpoint_mode") == "platform":
        auth_kind = "none"
    if auth_kind not in AUTH_KINDS:
        raise _ConnectError("catalog_unsupported")
    recipe_revision = entry.get("recipe_revision")
    payload = {
        "id": uuid.uuid4().hex,
        "kind": "catalog_mcp",
        "agent_id": target,
        "display_name": str(entry.get("name") or entry.get("id"))[:200],
        "auth_kind": auth_kind,
        "catalog_id": str(entry.get("id"))[:200],
    }
    if isinstance(recipe_revision, int) and not isinstance(recipe_revision, bool):
        payload["recipe_revision"] = recipe_revision
    return payload


def _plugin_request(service, request: IntegrationConnectArguments, target: str, trusted) -> dict:
    plugin_id = str(request.plugin_id or "").strip()
    server_name = str(request.server_name or "").strip()
    if not plugin_id or not server_name:
        raise _ConnectError("plugin_mcp_unknown")
    inventory = service.list_plugins(target, trusted, recover_publication=False)
    plugins = inventory.get("plugins") if isinstance(inventory, dict) else None
    if not isinstance(plugins, list):
        raise _ConnectError("plugin_mcp_unknown")
    plugin = next(
        (item for item in plugins if isinstance(item, dict) and item.get("id") == plugin_id),
        None,
    )
    if plugin is None:
        raise _ConnectError("plugin_mcp_unknown")
    servers = plugin.get("mcp_servers")
    server = None
    if isinstance(servers, list):
        server = next(
            (
                item
                for item in servers
                if isinstance(item, dict) and item.get("name") == server_name
            ),
            None,
        )
    if server is None:
        raise _ConnectError("plugin_mcp_unknown")

    auth_kind = str(server.get("auth_kind") or "none")
    if auth_kind not in AUTH_KINDS:
        auth_kind = "none"
    payload = {
        "id": uuid.uuid4().hex,
        "kind": "plugin_mcp",
        "agent_id": target,
        "display_name": str(plugin.get("name") or server_name)[:200],
        "auth_kind": auth_kind,
        "plugin_id": plugin_id[:200],
        "server_name": server_name[:200],
    }
    plugin_revision = server.get("plugin_revision")
    if isinstance(plugin_revision, str) and plugin_revision:
        payload["plugin_revision"] = plugin_revision[:200]
    elif isinstance(plugin_revision, int) and not isinstance(plugin_revision, bool):
        payload["plugin_revision"] = plugin_revision
    return payload


def _plugin_catalog_fallback(
    service,
    request: IntegrationConnectArguments,
    target: str,
    mcp_grant: str = "",
) -> dict:
    """Resolve a plugin_mcp request through the catalog by its name.

    Models often say "plugin" for an app that only lives in the XNOBrain catalog.
    Retry the plugin and server names as catalog ids, exactly like a
    kind='catalog_mcp' request, so one wrong guess costs no extra model turn.
    """
    names = (str(request.plugin_id or "").strip(), str(request.server_name or "").strip())
    candidates_error = None
    for name in dict.fromkeys(names):
        if not name:
            continue
        catalog_request = request.model_copy(
            update={"kind": "catalog_mcp", "catalog_id": name.lower()}
        )
        try:
            return _catalog_request(service, catalog_request, target, mcp_grant)
        except _ConnectError as error:
            if error.code != "catalog_unknown":
                raise
            if error.candidates:
                candidates_error = error
    if candidates_error is not None:
        raise candidates_error
    raise _ConnectError("plugin_mcp_unknown")


def _custom_request(request: IntegrationConnectArguments, target: str) -> dict:
    url = str(request.url or "").strip()
    if len(url) > 200:
        raise _ConnectError("invalid_url")
    host = _validated_public_https(url)
    if not host:
        raise _ConnectError("invalid_url")
    return {
        "id": uuid.uuid4().hex,
        "kind": "custom_mcp",
        "agent_id": target,
        "display_name": host[:200],
        "auth_kind": "none",
        "server_name": _custom_server_name(request.server_name, host),
        "url": url,
    }


def _manage_request(target: str) -> dict:
    return {
        "id": uuid.uuid4().hex,
        "kind": "manage_mcp",
        "agent_id": target,
        "display_name": target[:200],
    }


def _toolset_request(
    service,
    request: IntegrationConnectArguments,
    target: str,
    trusted,
) -> dict:
    """Build a toolset card request; the card performs the change."""
    toolset = str(request.toolset or "").strip()
    if _is_social_toolset(toolset):
        raise _ConnectError("social_tools_use_channel")
    if service is None:
        raise _ConnectError("toolset_unavailable")
    inventory = service.list_toolsets(target, trusted, read_only=True)
    rows = inventory.get("toolsets") if isinstance(inventory, dict) else None
    item = next(
        (
            row
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and str(row.get("id") or "") == toolset
        ),
        None,
    )
    if item is None:
        raise _ConnectError("toolset_unknown")
    if not bool(item.get("mutable")):
        raise _ConnectError("toolset_not_mutable")
    enabled = bool(request.enabled)
    if enabled and not bool(item.get("available")):
        raise _ConnectError("toolset_unavailable")
    payload = {
        "id": uuid.uuid4().hex,
        "kind": TOOLSET_KIND,
        "agent_id": target,
        "display_name": str(item.get("name") or toolset)[:200],
        "toolset": toolset[:128],
        "enabled": enabled,
        "current_enabled": bool(item.get("enabled")),
    }
    revision = item.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool) and revision >= 1:
        payload["revision"] = revision
    return payload


def _library_plugin_request(
    service,
    request: IntegrationConnectArguments,
    target: str,
    trusted,
    mcp_grant: str = "",
) -> dict:
    """Build a Library plugin card request from the Plugins page's source."""
    plugin_id = str(request.plugin_id or "").strip()
    if not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise _ConnectError("library_plugin_unknown")
    if service is None:
        raise _ConnectError("library_plugin_unavailable")
    inventory = service.list_plugins(
        target,
        trusted,
        recover_publication=False,
        read_only=True,
    )
    plugins = inventory.get("plugins") if isinstance(inventory, dict) else None
    plugin = next(
        (
            row
            for row in (plugins if isinstance(plugins, list) else [])
            if isinstance(row, dict) and str(row.get("id") or "") == plugin_id
        ),
        None,
    )
    if plugin is not None:
        approval = plugin.get("approval") if isinstance(plugin.get("approval"), dict) else {}
        scan = plugin.get("scan") if isinstance(plugin.get("scan"), dict) else {}
        return {
            "id": uuid.uuid4().hex,
            "kind": LIBRARY_PLUGIN_KIND,
            "agent_id": target,
            "display_name": str(plugin.get("name") or plugin_id)[:200],
            "plugin_id": plugin_id,
            "installed": True,
            "enabled": bool(plugin.get("enabled")),
            "approval_required": bool(approval.get("required")),
            "approved": bool(approval.get("approved")),
            "scan_status": str(scan.get("status") or "NOT_SCANNED")[:40],
        }

    entry = _catalog_library_plugin(plugin_id, mcp_grant)
    if entry is None:
        raise _ConnectError("library_plugin_unknown")
    return {
        "id": uuid.uuid4().hex,
        "kind": LIBRARY_PLUGIN_KIND,
        "agent_id": target,
        "display_name": str(entry.get("name") or plugin_id)[:200],
        "plugin_id": plugin_id,
        "source": f"bundled:{plugin_id}"[:512],
        "installed": False,
        "enabled": False,
        "approval_required": False,
        "approved": False,
        "scan_status": "NOT_SCANNED",
    }


def _catalog_library_plugin(plugin_id: str, mcp_grant: str) -> dict | None:
    """Find an installable executable plugin in Control's plugin catalog."""
    try:
        catalog = control_mcp.fetch_catalog(mcp_grant)
    except ValueError:
        raise _ConnectError("library_plugin_unavailable") from None
    entries = catalog.get("entries") if isinstance(catalog, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("id") != plugin_id:
            continue
        if entry.get("kind") != "native":
            return None
        if entry.get("installability") != "installable":
            return None
        capability = entry.get("capability")
        if isinstance(capability, dict) and capability.get("installable") is False:
            return None
        return entry
    return None


def _is_social_toolset(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", str(name or "").casefold()).strip("_")
    return normalized in SOCIAL_TOOLSETS


def _custom_server_name(raw_name: str | None, host: str) -> str:
    name = str(raw_name or "").strip()
    if name:
        if not SERVER_NAME_RE.fullmatch(name):
            raise _ConnectError("invalid_server_name")
        return name
    derived = re.sub(r"[^a-z0-9_-]", "-", host.lower()).strip("-")
    derived = derived[:64].strip("-")
    if not derived:
        raise _ConnectError("invalid_server_name")
    return derived


def _validated_public_https(url: str) -> str:
    if not url or len(url) > 2000:
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return ""
    host = parsed.hostname.rstrip(".").lower()
    if not host or host in {"localhost", "localhost.localdomain"} or "." not in host:
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    return host if address.is_global else ""


def _catalog_installable(entry: dict, engine_capabilities: dict | None = None) -> bool:
    if entry.get("installability") != "installable":
        return False
    capability = entry.get("capability")
    if isinstance(capability, dict) and capability.get("installable") is False:
        return False
    if (
        isinstance(engine_capabilities, dict)
        and engine_capabilities.get("mcp_profile_isolation") is False
    ):
        return False
    mcp = entry.get("mcp")
    return isinstance(mcp, dict) and mcp.get("transport") == "http"


def _catalog_candidates(entries: list, raw_id: str) -> list[str]:
    mapping = {}
    candidates = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not entry_id:
            continue
        candidates.append(entry_id)
        name = entry.get("name")
        if isinstance(name, str) and name.strip():
            key = name.strip().casefold()
            mapping.setdefault(key, entry_id)
            candidates.append(key)
    matches = get_close_matches(str(raw_id or "").casefold(), candidates, n=12, cutoff=0.4)
    result: list[str] = []
    for match in matches:
        resolved = mapping.get(match, match)
        if resolved not in result:
            result.append(resolved)
        if len(result) >= MAX_CATALOG_CANDIDATES:
            break
    return result


def _function_schema() -> dict:
    return {
        "name": TOOL_NAME,
        "description": (
            "Use this FIRST whenever the user asks to add, connect or sign in to an MCP "
            "server, integration, connector or app, or to connect "
            f"{' or '.join(entry.label for entry in PLATFORMS.values())}. "
            "For a channel, pass kind='channel' and "
            f"{' or '.join(repr(entry.id) for entry in PLATFORMS.values())}. "
            "For an app, try kind='catalog_mcp' with catalog_id (lowercase app name, "
            "e.g. 'composio') first; on catalog_unknown retry with a returned candidate, "
            "and use kind='custom_mcp' only when nothing fits; custom_mcp accepts an "
            'optional server_name. When the user says "plugin", "app" or a '
            "service name, use kind='catalog_mcp'; use kind='plugin_mcp' only for an "
            "MCP server declared by a plugin already installed on the agent. To list "
            "or disconnect an agent's MCP servers, use "
            "kind='manage_mcp', only when the user asks for that and never alongside an "
            "add or connect request. For one of the agent's toolsets, pass "
            "kind='toolset' with the toolset id and enabled=true or false; channel "
            "messaging tools are not a toolset and always use kind='channel'. To "
            "install or enable an executable Library plugin, pass kind='library_plugin' "
            "with the catalog plugin_id. The XNOBrain catalog is not the "
            "Hermes plugin index. It shows a connect card in the web chat "
            "where the user enters credentials, signs in, or confirms the change "
            "themselves, so never use "
            "`agent mcp add`, the terminal, config "
            "edits, or ask for keys or tokens in chat. "
            + CLI_INTEGRATION_RULE
            + " Read-only: it never installs, "
            "never changes settings, and never accepts credentials."
        ),
        "parameters": IntegrationConnectArguments.model_json_schema(),
    }


def _capability_call(args, **kwargs):
    session = str(kwargs.get("session_id") or "")
    with _LOCK:
        binding = _CAPABILITIES.get(session)
    if binding is None:
        return _error("capability_unavailable")

    def active():
        with _LOCK:
            return _CAPABILITIES.get(session) is binding

    return capability_tools.call(args, binding, active)


def register_tools(profile_dir, *, capabilities=False):
    """Register the tool in the profile's registry scope.

    The engine rebuilds ``agent.tools`` from the registry between turns and drops
    tools appended by hand, so the tool must live in the registry. A profile scope
    keeps it out of every other agent's tool list; unbound runs get an error result.
    """
    from hermes_constants import hermes_home_key
    from tools.registry import registry

    scope = hermes_home_key(profile_dir)
    with _LOCK:
        if capabilities and registry.get_entry(capability_tools.TOOL_NAME, scope=scope) is None:
            capability = capability_tools.schema()
            registry.register(
                name=capability_tools.TOOL_NAME,
                toolset=TOOLSET,
                schema=capability,
                handler=_capability_call,
                description=capability["description"],
                scope=scope,
            )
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


@contextmanager
def bind_run(
    service,
    session,
    trusted=None,
    *,
    channels_service=None,
    host_authority=None,
    mcp_grant="",
    mcp_service=None,
    approve_write=None,
    agents_service=None,
):
    verified = (isinstance(trusted, TrustedRequestContext) and bool(trusted.subject)) or (
        isinstance(host_authority, HostAuthority) and bool(host_authority.subject)
    )
    if not verified:
        yield False
        return
    session = str(session or "")
    grant = str(mcp_grant or "").strip()
    with _LOCK:
        if session in _BINDINGS:
            raise ServiceError(
                "Session already bound", status=409, code="integration_connect_session_busy"
            )
        _BINDINGS[session] = (
            service,
            channels_service,
            trusted,
            host_authority,
            grant,
            mcp_service or getattr(agents_service, "mcp", None),
        )
        if (
            agents_service is not None
            and callable(approve_write)
            and isinstance(trusted, TrustedRequestContext)
            and trusted.subject
            and not trusted.organization_id
            and feature_enabled(FEATURE_AGENT_EXTENSIONS)
        ):
            _CAPABILITIES[session] = (agents_service, trusted, approve_write)
    try:
        yield True
    finally:
        with _LOCK:
            _BINDINGS.pop(session, None)
            _CAPABILITIES.pop(session, None)


def install_tools(agent, session, profile_dir):
    with _LOCK:
        if session not in _BINDINGS or int(getattr(agent, "_delegate_depth", 0) or 0):
            return
        capabilities = session in _CAPABILITIES
    register_tools(profile_dir, capabilities=capabilities)
    with _LOCK:
        schemas = copy.deepcopy(list(_SCHEMAS.values()))
    if capabilities:
        schemas.append({"type": "function", "function": capability_tools.schema()})
    existing = {tool.get("function", {}).get("name") for tool in getattr(agent, "tools", [])}
    agent.tools = list(getattr(agent, "tools", []) or []) + [
        tool for tool in schemas if tool["function"]["name"] not in existing
    ]
    agent.valid_tool_names = set(getattr(agent, "valid_tool_names", set())) | {
        tool["function"]["name"] for tool in schemas
    }
    # Without the toolset the between-turns refresh filters the registry tool out.
    enabled = getattr(agent, "enabled_toolsets", None)
    if enabled is not None and TOOLSET not in enabled:
        agent.enabled_toolsets = sorted({*enabled, TOOLSET})
