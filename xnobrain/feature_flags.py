"""Environment-owned release feature switches.

Feature switches default off and accept only explicit boolean-like values. They
control product exposure, never identity, authorization, or tenant ownership.
"""

from __future__ import annotations

import os

FEATURE_UI_CUSTOMIZATION = "UI_CUSTOMIZATION"
FEATURE_AGENT_CUSTOM_PAGE = "AGENT_CUSTOM_PAGE"
FEATURE_COMPOSER_SKETCH = "COMPOSER_SKETCH"
FEATURE_AGENT_PORTABILITY = "AGENT_PORTABILITY"
FEATURE_ORGANIZATION_TEAM_AGENTS = "ORGANIZATION_TEAM_AGENTS"
FEATURE_PERSONAL_ORG_WORKSPACE_EXPERIENCE = "PERSONAL_ORG_WORKSPACE_EXPERIENCE"
FEATURE_VM_REBALANCE = "VM_REBALANCE"
FEATURE_AGENT_POOL_MEMORY_ADMISSION = "AGENT_POOL_MEMORY_ADMISSION"
FEATURE_WORKSPACE_IDLE_MEMORY_RECLAIM = "WORKSPACE_IDLE_MEMORY_RECLAIM"
FEATURE_TEAM_ROOM_CONVERSATIONS = "TEAM_ROOM_CONVERSATIONS"
FEATURE_AGENT_EXTENSIONS = "AGENT_EXTENSIONS"
FEATURE_AGENT_CHANNELS = "AGENT_CHANNELS"
FEATURE_XNO_MCP = "XNO_MCP"


# Experimental features are the only exceptions to the enabled-by-default rule.
_DEFAULTS = {
    FEATURE_UI_CUSTOMIZATION: False,
    FEATURE_AGENT_CUSTOM_PAGE: False,
    FEATURE_AGENT_CHANNELS: False,
    FEATURE_WORKSPACE_IDLE_MEMORY_RECLAIM: False,
}


def enabled(feature: str) -> bool:
    """Resolve ``FT_ENABLE_<feature>``; new features default enabled."""
    value = os.getenv(f"FT_ENABLE_{feature}", "").strip().lower()
    if not value:
        return _DEFAULTS.get(feature, True)
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return False
