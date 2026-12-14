"""Adapter for the original Hermes CLI, core runtime, and native profiles."""
# ruff: noqa: F401

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import string
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import yaml

from ..defaults import (
    BRAIN_AGENT_ALIASES,
    BRAIN_AGENT_ID,
    BRAIN_DESCRIPTION,
    BRAIN_DISPLAY_NAME,
    BRAIN_NAME_ALIAS,
    BRAIN_SKILL_CATEGORY,
    BRAIN_SKILL_ID,
    CUSTOM_SKILL_CATEGORY,
    is_brain_skill,
)
from .channel_platforms import PLATFORMS, platform_ids
from .llm_router import (
    _SAFE_ID_RE,
    LLM_ROUTER_DEFAULT_MODEL,
    LLM_ROUTER_KEY_ENV,
    LLM_ROUTER_PROVIDER,
    LLM_ROUTER_PROVIDER_KEY,
    LLMRouterAPIError,
    LLMRouterClient,
    display_llm_model,
    normalize_llm_router_config,
    route_llm_model,
)

AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
GENERATED_AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9]{5}$")
SKILL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_TEXT_CHARS = 200_000
MAX_FILE_BYTES = 5 * 1024 * 1024
TODO_STATUSES = {"pending", "in_progress", "completed", "cancelled"}
CONNECT_KINDS = {"catalog_mcp", "plugin_mcp", "custom_mcp", "manage_mcp"}
TOOLSET_CONNECT_KIND = "toolset"
LIBRARY_PLUGIN_CONNECT_KIND = "library_plugin"
TOOLSET_CONNECT_FIELDS = {
    "id",
    "kind",
    "agent_id",
    "display_name",
    "toolset",
    "enabled",
    "current_enabled",
    "revision",
    "reason",
}
LIBRARY_PLUGIN_CONNECT_FIELDS = {
    "id",
    "kind",
    "agent_id",
    "display_name",
    "plugin_id",
    "source",
    "installed",
    "enabled",
    "approval_required",
    "approved",
    "scan_status",
    "reason",
}
TOOLSET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
LIBRARY_PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SCAN_STATUS_RE = re.compile(r"^[A-Z][A-Z_]{0,39}$")
CONNECT_AUTH_KINDS = {"oauth", "api_key", "none"}
CHANNEL_CONNECT_KIND = "channel"
CHANNEL_CONNECT_PLATFORMS = set(platform_ids())
CHANNEL_CONNECT_AUTH_KINDS = {entry.connect_auth_kind for entry in PLATFORMS.values()}
CHANNEL_CONNECT_LABELS = {
    entry.id: (entry.label, entry.connect_auth_kind) for entry in PLATFORMS.values()
}
MAX_TODO_ITEMS = 256
MAX_TODO_CONTENT_CHARS = 4000
GENERATED_AGENT_ID_LENGTH = 6
GENERATED_AGENT_ID_FIRST_ALPHABET = string.ascii_lowercase
GENERATED_AGENT_ID_ALPHABET = string.ascii_lowercase + string.digits
PROVIDER_ERROR_OUTPUT_RE = re.compile(
    r"^HTTP\s+[45]\d{2}:\s+\[[^\]\n]+\]\s+\[[45]\d{2}\]:",
    re.IGNORECASE,
)
DEFAULT_ROOT_PROFILE = str(Path.home() / ".hermes")
DEFAULT_PROFILES_ROOT = str(Path.home() / ".hermes" / "profiles")
DEFAULT_LEGACY_AGENTS_ROOT = str(Path.home() / ".hermes" / "legacy-agents")
DEFAULT_AGENT_CONFIG_DIR = str(Path.home() / ".config" / "sandbox-agent")
DEFAULT_CONVERSATION_TITLE = "New Session"
DEFAULT_CONVERSATION_TITLE_RE = re.compile(
    r"^New Session(?: ([1-9][0-9]*))?$",
    re.IGNORECASE,
)
METADATA_FILE = "agent.json"
PROFILES_REGISTRY_FILE = "profiles.yaml"
CREDENTIAL_FILES = (".env", "auth.json")
AGENT_CREDENTIAL_ENV_KEYS = (LLM_ROUTER_KEY_ENV,)
TEMPLATE_FILES = ("config.yaml", "SOUL.md", "AGENTS.md", "HERMES.md", "mcp.json")
TEMPLATE_DIRS = ("memories", "plugins")
PROFILE_STATE_DIRS = (
    "skills",
    "sessions",
    "logs",
    "memories",
    "cron",
    "plugins",
    "home",
)
LEGACY_MANAGED_AGENT_GUIDANCE = (
    """You are an AI agent. If asked who or what you are, describe yourself only
as an AI agent and summarize relevant capabilities. Do not identify the application,
runtime, framework, model provider, or implementation vendor.
When a response relies on web browsing or search, cite every source used with a
direct clickable link near the supported claim. When a response relies on a document,
cite its title or durable path and exact page number or range. Never fabricate a
citation, and distinguish sourced facts from inference.""",
    """You are an AI agent. If asked who or what you are, describe yourself only
as an AI agent and summarize relevant capabilities. Do not identify the application,
runtime, framework, model provider, or implementation vendor.
For direct identity questions, answer exactly as an AI agent without naming or
guessing any underlying product, runtime, framework, provider, or vendor.
When a response relies on web browsing or search, cite every source used with a
direct clickable link near the supported claim. When a response relies on a document,
cite its title or durable path and exact page number or range. Never fabricate a
citation, and distinguish sourced facts from inference.""",
    """You are an AI agent. If asked who or what you are, describe yourself only
as an AI agent and summarize relevant capabilities. Do not identify the
application, runtime, framework, model provider, or implementation vendor.
Cite every web source with a direct clickable link near the supported claim.
Cite document-derived claims with the document title or path and exact page
number or range. Never fabricate citations; distinguish inference clearly.""",
)


def _new_conversation_id() -> str:
    """Use the native CLI session shape for API-created conversations."""
    return f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _todo_updated_event(result: Any) -> dict[str, Any] | None:
    """Return only validated, user-facing data from a Hermes todo result."""
    if isinstance(result, str):
        if len(result) > 512_000:
            return None
        try:
            value = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            return None
    elif isinstance(result, Mapping):
        value = result
    else:
        return None
    raw_todos = value.get("todos")
    if not isinstance(raw_todos, list):
        return None

    todos: list[dict[str, str]] = []
    for raw in raw_todos[:MAX_TODO_ITEMS]:
        if not isinstance(raw, Mapping):
            continue
        item_id = str(raw.get("id") or "").strip()[:256]
        content = str(raw.get("content") or "").strip()[:MAX_TODO_CONTENT_CHARS]
        status = str(raw.get("status") or "").strip().lower()
        if not item_id or not content or status not in TODO_STATUSES:
            continue
        todos.append({"id": item_id, "content": content, "status": status})

    summary = {status: sum(item["status"] == status for item in todos) for status in TODO_STATUSES}
    return {
        "event": "todo.updated",
        "todos": todos,
        "summary": {"total": len(todos), **summary},
    }


def _integration_connect_event(result: Any) -> dict[str, Any] | None:
    """Return only validated, user-facing data from a connect tool result."""
    if isinstance(result, str):
        if len(result) > 512_000:
            return None
        try:
            value = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            return None
    elif isinstance(result, Mapping):
        value = result
    else:
        return None
    if value.get("success") is not True:
        return None
    raw = value.get("connect_request")
    if not isinstance(raw, Mapping):
        return None

    def text(key: str, limit: int = 200) -> str | None:
        item = raw.get(key)
        if not isinstance(item, str):
            return None
        item = item.strip()
        return item[:limit] if item else None

    request_id = text("id", 64)
    kind = text("kind", 32)
    agent_id = text("agent_id")
    display_name = text("display_name")
    auth_kind = text("auth_kind", 16)
    if not request_id or not agent_id or not display_name:
        return None

    if kind == CHANNEL_CONNECT_KIND:
        allowed = {
            "id",
            "kind",
            "agent_id",
            "display_name",
            "auth_kind",
            "platform",
            "reason",
            "organization_id",
        }
        if set(raw) - allowed:
            return None
        platform = text("platform", 32)
        expected = CHANNEL_CONNECT_LABELS.get(platform)
        if (
            platform not in CHANNEL_CONNECT_PLATFORMS
            or auth_kind not in CHANNEL_CONNECT_AUTH_KINDS
            or expected is None
            or display_name != expected[0]
            or auth_kind != expected[1]
        ):
            return None
        request = {
            "id": request_id,
            "kind": kind,
            "agent_id": agent_id,
            "display_name": display_name,
            "auth_kind": auth_kind,
            "platform": platform,
        }
        reason = text("reason")
        if reason is not None:
            request["reason"] = reason
        if "organization_id" in raw:
            organization_id = text("organization_id")
            if not organization_id:
                return None
            request["organization_id"] = organization_id
        return {"event": "integration.connect_requested", "request": request}

    if kind == TOOLSET_CONNECT_KIND:
        if set(raw) - TOOLSET_CONNECT_FIELDS:
            return None
        toolset = text("toolset", 128)
        enabled = raw.get("enabled")
        current_enabled = raw.get("current_enabled")
        if (
            not toolset
            or not TOOLSET_ID_RE.fullmatch(toolset)
            or not isinstance(enabled, bool)
            or not isinstance(current_enabled, bool)
        ):
            return None
        request = {
            "id": request_id,
            "kind": kind,
            "agent_id": agent_id,
            "display_name": display_name,
            "toolset": toolset,
            "enabled": enabled,
            "current_enabled": current_enabled,
        }
        revision = raw.get("revision")
        if revision is not None:
            if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
                return None
            request["revision"] = revision
        reason = text("reason")
        if reason is not None:
            request["reason"] = reason
        return {"event": "integration.connect_requested", "request": request}

    if kind == LIBRARY_PLUGIN_CONNECT_KIND:
        if set(raw) - LIBRARY_PLUGIN_CONNECT_FIELDS:
            return None
        plugin_id = text("plugin_id", 128)
        installed = raw.get("installed")
        enabled = raw.get("enabled")
        approval_required = raw.get("approval_required")
        approved = raw.get("approved")
        if (
            not plugin_id
            or not LIBRARY_PLUGIN_ID_RE.fullmatch(plugin_id)
            or not isinstance(installed, bool)
            or not isinstance(enabled, bool)
            or not isinstance(approval_required, bool)
            or not isinstance(approved, bool)
        ):
            return None
        request = {
            "id": request_id,
            "kind": kind,
            "agent_id": agent_id,
            "display_name": display_name,
            "plugin_id": plugin_id,
            "installed": installed,
            "enabled": enabled,
            "approval_required": approval_required,
            "approved": approved,
        }
        source = raw.get("source")
        if source is not None:
            source = text("source", 512)
            if source != f"bundled:{plugin_id}":
                return None
            request["source"] = source
        elif not installed:
            return None
        scan_status = raw.get("scan_status")
        if scan_status is not None:
            scan_status = text("scan_status", 40)
            if not scan_status or not SCAN_STATUS_RE.fullmatch(scan_status):
                return None
            request["scan_status"] = scan_status
        reason = text("reason")
        if reason is not None:
            request["reason"] = reason
        return {"event": "integration.connect_requested", "request": request}

    if kind not in CONNECT_KINDS:
        return None
    # `manage_mcp` lists existing servers and carries no auth kind.
    if kind != "manage_mcp" and auth_kind not in CONNECT_AUTH_KINDS:
        return None
    request = {
        "id": request_id,
        "kind": kind,
        "agent_id": agent_id,
        "display_name": display_name,
    }
    if auth_kind in CONNECT_AUTH_KINDS:
        request["auth_kind"] = auth_kind
    for key in ("catalog_id", "plugin_id", "server_name", "url", "reason"):
        value = text(key)
        if value is not None:
            request[key] = value
    recipe_revision = raw.get("recipe_revision")
    if (
        isinstance(recipe_revision, int)
        and not isinstance(recipe_revision, bool)
        and recipe_revision >= 1
    ):
        request["recipe_revision"] = recipe_revision
    plugin_revision = raw.get("plugin_revision")
    if isinstance(plugin_revision, str):
        value = plugin_revision.strip()[:200]
        if value:
            request["plugin_revision"] = value
    elif isinstance(plugin_revision, int) and not isinstance(plugin_revision, bool):
        request["plugin_revision"] = plugin_revision
    return {"event": "integration.connect_requested", "request": request}


class AgentAPIError(ValueError):
    """Expected API error for named-agent operations."""

    def __init__(self, message: str, *, code: str = "invalid_agent", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


__all__ = [name for name in globals() if not name.startswith("__")]
