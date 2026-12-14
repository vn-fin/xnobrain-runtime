"""Product-owned defaults that stay stable across profiles and APIs."""

import os
from pathlib import PurePath

# The persisted agent ID predates the Brain name and stays stable for
# conversations, API paths, Router scoping, and profile directories.
BRAIN_AGENT_ID = "big-brother"
BRAIN_DISPLAY_NAME = "Brain"
# Free-text names that always address Brain. "brain" is also a valid
# named-profile ID, so it addresses Brain only while no such profile exists.
BRAIN_AGENT_ALIASES = frozenset({BRAIN_AGENT_ID, "big brother", "default"})
BRAIN_NAME_ALIAS = "brain"
BRAIN_DESCRIPTION = "Platform coordinator for agents, skills, usage, and Kanban work."
BRAIN_SKILL_ID = "brain-control"
BRAIN_INTEGRATIONS_SKILL_ID = "brain-integrations"
BRAIN_SKILL_CATEGORY = "brain"
# Former control-skill identifiers remain protected so a stale install can
# never be copied into, edited from, or removed through a named profile.
LEGACY_BRAIN_SKILL_ID = "big-brother-control"
LEGACY_BRAIN_SKILL_CATEGORY = "big-brother"
BRAIN_PROTECTED_SKILL_IDS = frozenset(
    {BRAIN_SKILL_ID, BRAIN_INTEGRATIONS_SKILL_ID, LEGACY_BRAIN_SKILL_ID}
)
BRAIN_PROTECTED_SKILL_CATEGORIES = frozenset({BRAIN_SKILL_CATEGORY, LEGACY_BRAIN_SKILL_CATEGORY})
CUSTOM_SKILL_CATEGORY = "custom"
BRAIN_NATIVE_TOOLSETS = (
    "browser",
    "clarify",
    "code_execution",
    "computer_use",
    "cronjob",
    "delegation",
    "file",
    "image_gen",
    "kanban",
    "memory",
    "session_search",
    "skills",
    "terminal",
    "todo",
    "tts",
    "vision",
    "xnobrain_runtime_updates",
    "web",
)
BRAIN_APPROVAL_DEFAULT_MARKER = "approval_default_initialized"
BRAIN_MODEL_DEFAULT_MARKER = "model_default_initialized"
DEFAULT_PROFILE_MODEL = "default"
LEGACY_BRAIN_TOOLSET = "xnobrain-control"


def is_brain_skill(skill_id: object, relative_path: object = "") -> bool:
    """Return whether a skill ID or profile-relative path is Brain-only."""
    if str(skill_id or "").strip() in BRAIN_PROTECTED_SKILL_IDS:
        return True
    parts = PurePath(str(relative_path or "")).parts
    return bool(parts) and parts[0] in BRAIN_PROTECTED_SKILL_CATEGORIES


def pin_api_server_disabled(config: dict) -> bool:
    """Keep the gateway's ``api_server`` listener off unless configured.

    Any usable ``API_SERVER_KEY`` in the environment force-enables Hermes'
    ``api_server`` platform. Runtime owns the API port, so the workspace
    profile must carry an explicit ``platforms.api_server.enabled: false``.
    Only fills an absent value; an operator's explicit choice wins.
    """
    platforms = config.get("platforms")
    if not isinstance(platforms, dict):
        platforms = {}
        config["platforms"] = platforms
    api_server = platforms.get("api_server")
    if not isinstance(api_server, dict):
        api_server = {}
        platforms["api_server"] = api_server
    if "enabled" in api_server:
        return False
    api_server["enabled"] = False
    return True


def memory_enabled() -> bool:
    """Return whether the embedded memory subsystem is enabled by default."""
    return os.environ.get("RUNTIME_HONCHO_MEMORY_ENABLE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
