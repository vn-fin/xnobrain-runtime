"""Sandbox runtime inspection service behavior."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping

import yaml

from ..defaults import (
    BRAIN_AGENT_ID,
    BRAIN_APPROVAL_DEFAULT_MARKER,
    BRAIN_DESCRIPTION,
    BRAIN_DISPLAY_NAME,
    BRAIN_MODEL_DEFAULT_MARKER,
    BRAIN_NATIVE_TOOLSETS,
    BRAIN_SKILL_CATEGORY,
    BRAIN_SKILL_ID,
    CUSTOM_SKILL_CATEGORY,
    DEFAULT_PROFILE_MODEL,
    LEGACY_BRAIN_TOOLSET,
)
from ..integrations import AgentAPIError, ConfigAPIError, LLMRouterAPIError
from ..repositories import StoreError
from .base import ServiceError, iso, utc_now
from .constants import (
    API_KEY_PROVIDERS,
    DEFAULT_TEAM_COORDINATOR_PROMPT,
    DEFAULT_TEAM_SYNTHESIS_PROMPT,
    EVERY_SCHEDULE,
    FREE_MODEL_PROVIDERS,
    NO_AUTH_PROVIDERS,
    OPENAI_COMPATIBLE_PROVIDER_DEFINITIONS,
    PROVIDER_DEFINITIONS,
    SAFE_TOOLSETS,
    SUPPORTED_PROVIDERS,
)
from .cron import CronServiceError
from .helpers import cached_method
from .workspace_preview import WorkspacePreview, WorkspacePreviewError
from .workspace_upload import WorkspaceUploadError


class SandboxesServiceMixin:
    def sandbox(self, action: str) -> dict[str, Any]:
        """Return local runtime detail without exposing a process listing."""
        detail = self.runtime.detail()
        if action == "detail":
            return detail
        if action in {"info", "metrics", "health"}:
            return detail[action]
        if action == "stats":
            return {"metrics": detail["metrics"], "system": detail["system"]}
        raise ServiceError("sandbox resource not found", status=404, code="not_found")
