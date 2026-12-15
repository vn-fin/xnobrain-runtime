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

import re
import threading
from typing import Any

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
