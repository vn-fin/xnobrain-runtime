"""Control-proxied MCP server declarations.

A Control-proxied server names either a user's Control connection
(``xnobrain_connection_id``) or an XNO-hosted platform server
(``xnobrain_platform_id``). Control holds every credential; Runtime always
dials the exact Control route rebuilt here and never a URL stored in a profile.
"""

from __future__ import annotations

import os
import re
import uuid
from typing import Any

from .. import feature_flags

CONNECTION_KEY = "xnobrain_connection_id"
PLATFORM_KEY = "xnobrain_platform_id"
# XNO-hosted MCP server enabled for organization workspaces without an install.
XNO_FINANCIAL_STATEMENTS = "xno-financial-statements"
PLATFORM_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_PROXY_PATH = "/xnobrain/api/control/internal/v1/mcp"


def is_control_proxy(config: Any) -> bool:
    """Return whether a server declaration is routed through Control."""
    return isinstance(config, dict) and (CONNECTION_KEY in config or PLATFORM_KEY in config)


def control_url() -> str:
    return os.environ.get("RUNTIME_CONTROL_URL", "").rstrip("/")


def platform_url(platform_id: str) -> str:
    """Return the Control platform route for one catalog entry."""
    base = control_url()
    if not base or not isinstance(platform_id, str) or not PLATFORM_ID.fullmatch(platform_id):
        raise ValueError("Control platform MCP route is invalid")
    return f"{base}{_PROXY_PATH}/platform/{platform_id}"


def connection_url(connection_id: str) -> str:
    """Return the Control proxy route for one canonical connection ID."""
    base = control_url()
    if not base:
        raise ValueError("Control MCP proxy URL is invalid")
    return f"{base}{_PROXY_PATH}/{connection_id}"


def proxy_url(config: dict[str, Any]) -> str:
    """Rebuild the only URL a Control-proxied declaration may dial."""
    if CONNECTION_KEY in config and PLATFORM_KEY in config:
        raise ValueError("Control MCP declaration names both a connection and a platform server")
    if PLATFORM_KEY in config:
        return platform_url(config[PLATFORM_KEY])
    connection_id = config.get(CONNECTION_KEY)
    try:
        canonical = str(uuid.UUID(str(connection_id)))
    except (TypeError, ValueError, AttributeError) as error:
        raise ValueError("Managed MCP Control connection ID is invalid") from error
    if str(connection_id) != canonical:
        raise ValueError("Managed MCP Control proxy URL is invalid")
    return connection_url(canonical)


def platform_server(platform_id: str) -> dict[str, str]:
    return {"url": platform_url(platform_id), PLATFORM_KEY: platform_id}


def organization_platform_servers() -> dict[str, dict[str, str]]:
    """Return platform servers every organization workspace runs without an install."""
    if os.environ.get("RUNTIME_WORKSPACE_OWNER_KIND", "").strip() != "organization":
        return {}
    if not feature_flags.enabled(feature_flags.FEATURE_XNO_MCP) or not control_url():
        return {}
    return {f"xnobrain-{XNO_FINANCIAL_STATEMENTS}": platform_server(XNO_FINANCIAL_STATEMENTS)}
