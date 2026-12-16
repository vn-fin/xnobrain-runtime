"""Control-proxied MCP server declarations.

A Control-proxied server names either a user's Control connection
(``xnobrain_connection_id``) or an XNO-hosted platform server
(``xnobrain_platform_id``). Control holds every credential; Runtime always
dials the exact Control route rebuilt here and never a URL stored in a profile.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any

import httpx

from .. import feature_flags
from ..defaults import BRAIN_AGENT_ID

CONNECTION_KEY = "xnobrain_connection_id"
PLATFORM_KEY = "xnobrain_platform_id"
# XNO-hosted MCP server enabled for organization workspaces without an install.
XNO_FINANCIAL_STATEMENTS = "xno-financial-statements"
PLATFORM_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_PROXY_PATH = "/xnobrain/api/control/internal/v1/mcp"
_CATALOG_PATH = "/xnobrain/api/control/internal/v1/plugins/catalog"
_MAX_CATALOG_BYTES = 4 * 1024 * 1024
_CATALOG_UNAVAILABLE_MESSAGE = "Control plugin catalog is unavailable"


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


def personal_brain_mcp(prepared: dict[str, Any]) -> bool:
    """Limit automatic XNO Data access to a signed personal Brain chat."""
    principal = prepared.get("_agent_maker_principal")
    return bool(
        prepared.get("name") == BRAIN_AGENT_ID
        and not prepared.get("_room_isolated")
        and not prepared.get("_channel_host_authority")
        and (prepared.get("ownership_context") or {}).get("owner_kind") == "personal"
        and getattr(principal, "subject", "")
        and not getattr(principal, "organization_id", "")
        and prepared.get("_mcp_grant")
        and feature_flags.enabled("XNO_DATA")
    )


def platform_servers(*, personal_brain: bool = False) -> dict[str, dict[str, str]]:
    """Return optional platform declarations for this profile refresh."""
    if (
        not personal_brain
        and os.environ.get("RUNTIME_WORKSPACE_OWNER_KIND", "").strip() != "organization"
    ):
        return {}
    if not feature_flags.enabled(feature_flags.FEATURE_XNO_MCP) or not control_url():
        return {}
    return {f"xnobrain-{XNO_FINANCIAL_STATEMENTS}": platform_server(XNO_FINANCIAL_STATEMENTS)}


def fetch_catalog(grant: str) -> dict[str, Any]:
    """Fetch the Control-owned plugin catalog using a scoped MCP grant."""
    base = control_url()
    token = str(grant or "").strip() if isinstance(grant, str) else ""
    if not base or not token:
        raise ValueError(_CATALOG_UNAVAILABLE_MESSAGE)

    url = f"{base}{_CATALOG_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        with httpx.Client(
            timeout=10.0,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    raise ValueError(_CATALOG_UNAVAILABLE_MESSAGE)
                declared = response.headers.get("content-length", "")
                if declared.isdecimal() and int(declared) > _MAX_CATALOG_BYTES:
                    raise ValueError(_CATALOG_UNAVAILABLE_MESSAGE)
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > _MAX_CATALOG_BYTES:
                        raise ValueError(_CATALOG_UNAVAILABLE_MESSAGE)
        payload = json.loads(bytes(raw).decode("utf-8"))
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        raise ValueError(_CATALOG_UNAVAILABLE_MESSAGE) from None

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError(_CATALOG_UNAVAILABLE_MESSAGE)
    return data
