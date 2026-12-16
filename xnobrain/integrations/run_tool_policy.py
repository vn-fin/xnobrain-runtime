"""Tool-surface policy for one Runtime chat run.

Runtime builds a fresh engine agent for every run and then attaches host-bound
tools (Agent Maker, workflows, XNO Data, custom pages, layout assistance) that
are deliberately absent from the shared tool registry. The engine's
between-turns MCP refresh rebuilds ``agent.tools`` from that registry whenever
any MCP tool is registered, which silently removes every host-bound tool before
the model's first request. This module keeps the run's assembled tool surface
and refuses agent profile lifecycle commands that bypass the platform.
"""

from __future__ import annotations

import logging
import re
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

_HOOK = "pre_tool_call"
_LOCK = threading.Lock()
_SHELL_TOOLS = frozenset({"terminal", "execute_code", "process"})
# `hermes profile create`, `agent -p x profile clone`, `/path/hermes profile import`, ...
_PROFILE_LIFECYCLE = re.compile(
    r"(?<![\w.-])(?:hermes|agent)\b(?:\s+[^\s;&|]+)*?\s+profiles?\s+(?:create|clone|import)\b",
    re.IGNORECASE,
)
# The same command spelled as an argv list, e.g. subprocess.run(["hermes", "profile", "create"]).
_PROFILE_LIFECYCLE_ARGV = re.compile(
    r"""["'](?:[^"']*/)?(?:hermes|agent)["']\s*,(?:\s*["'][^"']*["']\s*,)*?\s*["']profiles?["']\s*,\s*["'](?:create|clone|import)["']""",
    re.IGNORECASE,
)
PROFILE_CREATION_REFUSAL = (
    "Creating agent profiles from the terminal is disabled. A profile created this way "
    "has no verified owner, so it cannot be used in workflows or submitted to a "
    "department. Create agents with agent_maker_inspect, agent_maker_prepare and "
    "agent_maker_build. If those tools are unavailable in this chat, tell the user that "
    "Agent Maker is unavailable instead of creating the profile another way."
)


def assemble_run_tool_surface(agent: Any, profile: Path | None = None) -> None:
    """Re-apply Hermes progressive tool search after Runtime adds MCP tools.

    ``AIAgent`` runs tool-search assembly before Runtime attaches host-bound
    tools and profile-scoped MCP servers. Without this final pass, connected
    MCP servers (such as Linear and Notion) append tens of thousands of raw
    schema tokens directly to ``agent.tools`` on every turn.

    Core Hermes tools and host-bound XNOBrain tools (not registered in the
    shared registry) are classified as non-deferrable by Hermes
    ``tools.tool_search`` and always stay eager on ``agent.tools``.
    """
    current_tools = list(getattr(agent, "tools", None) or [])
    if not current_tools:
        return
    try:
        from model_tools import get_tool_definitions
        from tools.tool_search import (
            BRIDGE_TOOL_NAMES,
            assemble_tool_defs,
            is_deferrable_tool_name,
        )
        from tools.tool_search import (
            load_config as load_tool_search_config,
        )
    except Exception:
        return

    from .extension_engine import profile_context

    scope_ctx = profile_context(Path(profile)) if profile is not None else nullcontext()
    with scope_ctx:
        try:
            ts_cfg = load_tool_search_config()
        except Exception:
            return
        if ts_cfg.enabled == "off":
            return

        # Compute the exact registry universe that model_tools.handle_function_call
        # will expose to tool_search / tool_describe / tool_call at dispatch time.
        # Host-bound XNOBrain tools (agent_maker_*, workflow_*, xnobrain_integration_*,
        # xno_data_*, etc.) register with check_fn=lambda: False so they are absent
        # from get_tool_definitions(); keeping any tool outside this universe pinned
        # eager guarantees we NEVER defer a tool that the bridge cannot resolve.
        try:
            pre_assembly = (
                get_tool_definitions(
                    enabled_toolsets=getattr(agent, "enabled_toolsets", None),
                    disabled_toolsets=getattr(agent, "disabled_toolsets", None),
                    quiet_mode=True,
                    skip_tool_search_assembly=True,
                )
                or []
            )
        except Exception:
            pre_assembly = []

        bridge_resolvable: dict[str, dict[str, Any]] = {}
        for td in pre_assembly:
            if not isinstance(td, dict):
                continue
            name = str((td.get("function") or {}).get("name") or "").strip()
            if name and name not in BRIDGE_TOOL_NAMES and is_deferrable_tool_name(name):
                bridge_resolvable[name] = td

        had_bridge = False
        pinned_eager: list[dict[str, Any]] = []
        deferrable_tools: list[dict[str, Any]] = []
        seen_eager: set[str] = set()
        seen_deferred: set[str] = set()
        for td in current_tools:
            if not isinstance(td, dict):
                continue
            name = str((td.get("function") or {}).get("name") or "").strip()
            if name in BRIDGE_TOOL_NAMES:
                had_bridge = True
                continue
            if name and name in bridge_resolvable:
                if name not in seen_deferred:
                    seen_deferred.add(name)
                    deferrable_tools.append(td)
            else:
                if name and name in seen_eager:
                    continue
                if name:
                    seen_eager.add(name)
                pinned_eager.append(td)

        # Preserve any non-core tools that AIAgent.__init__ already deferred
        # behind tool_search before Runtime attached managed MCP servers.
        if had_bridge:
            for name, td in bridge_resolvable.items():
                if name not in seen_deferred and name not in seen_eager:
                    seen_deferred.add(name)
                    deferrable_tools.append(td)

        if not deferrable_tools:
            return

        raw_ctx = getattr(agent, "context_length", None)
        context_length = raw_ctx if isinstance(raw_ctx, int) and raw_ctx > 0 else None
        try:
            assembly = assemble_tool_defs(
                deferrable_tools,
                context_length=context_length,
                config=ts_cfg,
            )
        except Exception:
            _LOGGER.warning(
                "failed to assemble run tool search surface; keeping eager tools",
                exc_info=True,
            )
            return

        if not assembly.activated:
            return

        agent.tools = pinned_eager + list(assembly.tool_defs)
        valid = set(getattr(agent, "valid_tool_names", None) or set())
        for td in agent.tools:
            name = str((td.get("function") or {}).get("name") or "").strip()
            if name:
                valid.add(name)
        for td in deferrable_tools:
            name = str((td.get("function") or {}).get("name") or "").strip()
            if name:
                valid.add(name)
        agent.valid_tool_names = valid


def keep_run_tool_surface(agent: Any) -> None:
    """Keep the tools Runtime assembled for this run through the engine prologue.

    The run's agent is built moments before its only turn, and managed MCP tools
    are installed explicitly at build time, so the between-turns refresh adds no
    late tools here; it would only drop host-bound tools and restore tools that
    restricted modes removed.
    """
    agent._skip_mcp_refresh = True


def _command_text(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    parts = [args.get(key) for key in ("command", "code", "input", "data")]
    return "\n".join(part for part in parts if isinstance(part, str))


def block_terminal_profile_creation(
    *, tool_name: str = "", args: Any = None, **_kwargs: object
) -> dict[str, str] | None:
    """Refuse shell commands that create agent profiles outside Agent Maker."""
    if tool_name not in _SHELL_TOOLS:
        return None
    text = _command_text(args)
    if not (_PROFILE_LIFECYCLE.search(text) or _PROFILE_LIFECYCLE_ARGV.search(text)):
        return None
    return {"action": "block", "message": PROFILE_CREATION_REFUSAL}


def install_profile_creation_guard() -> None:
    """Register once per profile through the embedded engine's plugin API."""
    from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager

    manager = get_plugin_manager()
    with _LOCK:
        manager.discover_and_load()
        if block_terminal_profile_creation in manager.iter_hook_callbacks(_HOOK):
            return
        context = PluginContext(
            PluginManifest(name="xnobrain-profile-creation-guard", version="1.0.0"),
            manager,
        )
        context.register_hook(_HOOK, block_terminal_profile_creation)
