"""Discard executable-extension trust when a profile crosses an import boundary."""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from .extension_policy import MANAGED_MCP_KEY, PLUGIN_ID, atomic_json, state_root

_MAX_STATE_BYTES = 4 * 1024 * 1024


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
        if not isinstance(record, dict):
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
