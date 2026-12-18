"""Discard executable-extension trust when a profile crosses an import boundary."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .extension_policy import (
    MANAGED_MCP_KEY,
    PLUGIN_ID,
    atomic_json,
    load_state,
    safe_child,
    save_state,
    state_root,
)

_MAX_STATE_BYTES = 4 * 1024 * 1024
# Imported profile-owned MCP servers wait here, outside the runtime config, so
# a sender cannot choose what command the receiving agent runs.
IMPORTED_MCP_FILE = "imported-mcp-servers.json"
APPROVAL_KEY = "mcp_import_approvals"


def mcp_server_digest(config: Mapping[str, Any]) -> str:
    """Return the digest that binds one approval to one exact server config."""
    normalized = {key: value for key, value in config.items() if key != "enabled"}
    material = json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(material.encode()).hexdigest()


def missing_env_names(config: Any) -> list[str]:
    """Names of env variables a stdio server declares but the user has not filled in.

    Only names are returned, never values. An empty string is the "not yet set" form.
    """
    env = config.get("env") if isinstance(config, dict) else None
    if not isinstance(env, dict):
        return []
    return sorted(str(key) for key, value in env.items() if isinstance(value, str) and not value)


def brain_package_digest(config: Mapping[str, Any]) -> str:
    """Digest of a Brain-installed stdio package: env NAMES count, env values do not.

    Filling a secret in Settings must not change provenance. Without env this
    equals mcp_server_digest, so earlier records stay valid.
    """
    env = config.get("env")
    if isinstance(env, Mapping):
        config = {**config, "env": sorted(str(key) for key in env)}
    return mcp_server_digest(config)


def _quarantine_path(profile: Path) -> Path:
    # Plain path: reading or discarding the quarantine must never create the
    # extension state directory for a profile that has no quarantined server.
    return safe_child(profile, ".xnobrain", "extensions", IMPORTED_MCP_FILE)


def load_imported_mcp_servers(profile: Path) -> dict[str, Any]:
    """Return the quarantined imported servers without trusting malformed data."""
    path = _quarantine_path(profile)
    if path.is_symlink() or not path.is_file():
        return {"servers": {}, "digests": {}}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"servers": {}, "digests": {}}
    servers = document.get("servers") if isinstance(document, dict) else None
    digests = document.get("digests") if isinstance(document, dict) else None
    return {
        "servers": servers if isinstance(servers, dict) else {},
        "digests": digests if isinstance(digests, dict) else {},
    }


def _write_imported_mcp_servers(
    profile: Path, servers: Mapping[str, Any], digests: Mapping[str, Any]
) -> None:
    path = _quarantine_path(profile)
    if not servers:
        path.unlink(missing_ok=True)
        return
    atomic_json(
        path,
        {
            "version": 1,
            "servers": dict(servers),
            "digests": dict(digests),
        },
    )


def quarantine_imported_mcp_servers(profile: Path, config: dict[str, Any]) -> None:
    """Move profile-owned MCP servers out of an imported config.

    The archive may declare stdio commands. Until someone in the destination
    workspace explicitly approves the exact server digest, the
    quarantined declaration never enters the runtime config and is never
    launched by a native turn or a one-shot engine run.
    """
    servers = config.pop("mcp_servers", None)
    path = _quarantine_path(profile)
    if not isinstance(servers, dict) or not servers:
        path.unlink(missing_ok=True)
        return
    accepted = {
        name: server
        for name, server in servers.items()
        if isinstance(name, str) and name.strip() and isinstance(server, dict)
    }
    _write_imported_mcp_servers(
        profile,
        accepted,
        {name: mcp_server_digest(server) for name, server in accepted.items()},
    )


def _save_import_approvals(
    profile: Path,
    state: dict[str, Any],
    approvals: dict[str, Any],
    quarantined: dict[str, Any],
) -> None:
    state[APPROVAL_KEY] = approvals
    state["revision"] = int(state.get("revision", 1)) + 1
    save_state(profile, state)
    _write_imported_mcp_servers(
        profile,
        quarantined,
        {
            name: mcp_server_digest(server)
            for name, server in quarantined.items()
            if isinstance(server, dict)
        },
    )


def approve_imported_mcp_server(profile: Path, name: str, server: Mapping[str, Any]) -> None:
    """Explicitly approve one imported MCP server for its exact config digest."""
    quarantine = load_imported_mcp_servers(profile)
    quarantined = dict(quarantine["servers"])
    state = load_state(profile)
    approvals = state.get(APPROVAL_KEY)
    approvals = dict(approvals) if isinstance(approvals, dict) else {}
    approvals[name] = mcp_server_digest(server)
    quarantined.pop(name, None)
    _save_import_approvals(profile, state, approvals, quarantined)


def dismiss_imported_mcp_server(profile: Path, name: str) -> bool:
    """Remove one pending imported MCP server from quarantine."""
    quarantine = load_imported_mcp_servers(profile)
    quarantined = dict(quarantine["servers"])
    if name not in quarantined:
        return False
    quarantined.pop(name, None)
    _write_imported_mcp_servers(
        profile,
        quarantined,
        {
            entry_name: mcp_server_digest(server)
            for entry_name, server in quarantined.items()
            if isinstance(server, dict)
        },
    )
    return True


def approvable_name(name: str) -> bool:
    return ".." not in name and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name) is not None


def pending_imports(profile: Path, servers: Mapping[str, Any]) -> dict[str, Any]:
    """Include legacy profiles where a snapshot rewrote an approved declaration."""
    pending = dict(load_imported_mcp_servers(profile)["servers"])
    allowed = filter_imported_mcp_servers(profile, servers)
    pending.update((name, entry) for name, entry in servers.items() if name not in allowed)
    return pending


def stage_imports(profile: Path, servers: Mapping[str, Any]) -> dict[str, Any]:
    """Separate unapproved edits before either chat or a worker can read config.yaml."""
    allowed = filter_imported_mcp_servers(profile, servers)
    if len(allowed) != len(servers):
        pending = dict(load_imported_mcp_servers(profile)["servers"])
        pending.update((name, entry) for name, entry in servers.items() if name not in allowed)
        _write_imported_mcp_servers(
            profile,
            pending,
            {name: mcp_server_digest(entry) for name, entry in pending.items()},
        )
    return allowed


def filter_imported_mcp_servers(profile: Path, servers: Mapping[str, Any]) -> dict[str, Any]:
    """Drop servers that are still quarantined or no longer match an approval."""
    quarantined = load_imported_mcp_servers(profile)["servers"]
    approvals = load_state(profile).get(APPROVAL_KEY)
    approvals = approvals if isinstance(approvals, dict) else {}
    allowed = {}
    for name, server in servers.items():
        if name in quarantined:
            continue
        approved = approvals.get(name)
        if isinstance(approved, str) and (
            not isinstance(server, dict) or approved != mcp_server_digest(server)
        ):
            continue
        allowed[name] = server
    return allowed


def _archived_records(profile: Path) -> dict[str, Any]:
    """Read the archived extension state's MCP records without trusting it."""
    state_path = profile / ".xnobrain" / "extensions" / "state.json"
    if state_path.is_symlink() or not state_path.is_file():
        return {}
    try:
        if state_path.stat().st_size > _MAX_STATE_BYTES:
            return {}
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    records = state.get("mcp") if isinstance(state, dict) else None
    return records if isinstance(records, dict) else {}


def _installed_managed_mcp(profile: Path) -> dict[str, dict[str, Any]]:
    """Return archive-free catalog MCP records for an imported profile.

    Only recipe identity (catalog ID, server name, endpoint mode, recipe
    revision) crosses the import boundary. The archive's endpoint declaration,
    headers and Control connection are discarded: an archive can name any
    server, so enabling one here would let it choose where the agent connects.
    Each install comes back disabled and not signed in; the Library or Brain
    connect card re-resolves the endpoint from Control's catalog recipe exactly
    like a fresh install. ``enabled`` false is the same state
    ``disconnect_catalog`` writes for a stopped connection.
    """
    records: dict[str, dict[str, Any]] = {}
    for catalog_id, record in _archived_records(profile).items():
        if not isinstance(catalog_id, str) or not PLUGIN_ID.fullmatch(catalog_id):
            continue
        if not isinstance(record, dict) or record.get("state") == "removed":
            continue
        server_name = record.get("server_name")
        if server_name != f"xnobrain-{catalog_id}":
            continue
        mode = record.get("endpoint_mode")
        if not isinstance(mode, str) or not mode:
            mode = "static"
        revision = record.get("recipe_revision", 1)
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            revision = 1
        records[catalog_id] = {
            "server_name": server_name,
            "state": "disabled",
            "enabled": False,
            "auth_configured": False,
            "endpoint_mode": mode,
            "recipe_revision": revision,
            "revision": 1,
        }
    return records


def reset_imported_extension_trust(profile: Path, config: dict[str, Any]) -> None:
    """Keep plugin artifacts inert; an archive cannot approve its own code.

    Called only on the validated, private import staging tree, before publication.
    Required plugins are restored by the receiving Runtime's template installer,
    rather than trusting a protected name supplied by an archive.
    """
    mcp_records = _installed_managed_mcp(profile)
    plugin_config = config.get("plugins")
    if not isinstance(plugin_config, dict):
        plugin_config = {}
    disabled: set[str] = set()
    for key in ("enabled", "disabled"):
        values = plugin_config.get(key)
        if isinstance(values, list):
            disabled.update(value for value in values if isinstance(value, str))
    plugin_root = profile / "plugins"
    if plugin_root.is_dir() and not plugin_root.is_symlink():
        disabled.update(child.name for child in plugin_root.iterdir() if child.is_dir())
    if plugin_config or disabled:
        plugin_config["enabled"] = []
        plugin_config["disabled"] = sorted(disabled)
        plugin_config.pop("entries", None)
        config["plugins"] = plugin_config

    # A noninteractive engine can auto-accept configured shell hooks. Import
    # must remove their executable config, not merely delete an approval file.
    config.pop("hooks", None)
    config.pop(MANAGED_MCP_KEY, None)
    for filename in ("shell-hooks-allowlist.json",):
        (profile / filename).unlink(missing_ok=True)
    extension_state = profile / ".xnobrain" / "extensions"
    if extension_state.is_symlink():
        extension_state.unlink()
    elif extension_state.exists():
        shutil.rmtree(extension_state)
    if mcp_records:
        # A fresh generation keeps restored server identities scoped to this
        # profile; every server stays disabled until it is re-enabled from the
        # Control recipe.
        atomic_json(
            state_root(profile) / "state.json",
            {
                "plugins": {},
                "hooks": {},
                "mcp": mcp_records,
                "profile_generation": uuid.uuid4().hex,
                "revision": 1,
            },
        )
    # Gateway directory hooks have a separate loader, independent of `hooks:`
    # in config.yaml. Retain their files outside its discovery directory.
    gateway_hooks = profile / "hooks"
    if gateway_hooks.is_symlink():
        gateway_hooks.unlink()
    elif gateway_hooks.is_dir():
        quarantine = profile / ".xnobrain" / "imported-gateway-hooks"
        quarantine.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if quarantine.exists():
            shutil.rmtree(quarantine)
        gateway_hooks.rename(quarantine)
    # A profile-owned MCP server can run a local command, so an archive must
    # never place one directly into the runtime config. Keep it quarantined
    # outside the config until the destination saves that exact config.
    quarantine_imported_mcp_servers(profile, config)
