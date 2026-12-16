"""Agent, profile, skill, memory, configuration, and snapshot service behavior."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from ..defaults import (
    BRAIN_AGENT_ALIASES,
    BRAIN_AGENT_ID,
    BRAIN_APPROVAL_DEFAULT_MARKER,
    BRAIN_DESCRIPTION,
    BRAIN_DISPLAY_NAME,
    BRAIN_INTEGRATIONS_SKILL_ID,
    BRAIN_MODEL_DEFAULT_MARKER,
    BRAIN_NAME_ALIAS,
    BRAIN_NATIVE_TOOLSETS,
    BRAIN_SKILL_CATEGORY,
    BRAIN_SKILL_ID,
    CUSTOM_SKILL_CATEGORY,
    DEFAULT_PROFILE_MODEL,
    LEGACY_BRAIN_SKILL_CATEGORY,
    LEGACY_BRAIN_SKILL_ID,
    LEGACY_BRAIN_TOOLSET,
    is_brain_skill,
)
from ..repositories import StoreError
from .base import ServiceError, iso
from .helpers import cached_method
from .storage_budget import require_storage_growth

AGENT_ACTIVITY_KANBAN_TTL_SECONDS = 10.0
_BRAIN_INTEGRATIONS_SKILL_ROOT = (
    Path(__file__).resolve().parent.parent / "assets" / "skills" / BRAIN_INTEGRATIONS_SKILL_ID
)


class AgentsServiceMixin:
    def list_profiles(self) -> list[dict[str, Any]]:
        """Inventory configured Runtime roots, including the default profile."""
        from ..integrations.profile_inventory import list_profile_inventory

        registry = {item["name"]: item for item in self.agents.sync_profiles_registry()["profiles"]}
        result = []
        for item in list_profile_inventory(self.agents, registry):
            store = getattr(self.repository, "portability_task_store", None)
            if store is not None and not store.resource_visible("PROFILE", item.name):
                continue
            updated_at = item.path.stat().st_mtime if item.path.exists() else None
            metadata = registry.get(item.name, {})
            result.append(
                {
                    "name": item.name,
                    "path": str(item.path),
                    "is_default": item.is_default,
                    "gateway_running": item.gateway_running,
                    "model": item.model,
                    "provider": item.provider,
                    "skill_count": item.skill_count,
                    "display_name": metadata.get("display_name", item.name),
                    "description": metadata.get("description", item.description),
                    "updated_at": metadata.get("updated_at", updated_at),
                }
            )
        return result

    def list_agents(self) -> list[dict[str, Any]]:
        self._refresh_external_agent_profiles()
        return self._cached_agents()

    @cached_method("agents")
    def _cached_agents(self) -> list[dict[str, Any]]:
        return [self._agent_dto(item) for item in self.agents.list_agents()["agents"]]

    async def list_agents_async(self) -> list[dict[str, Any]]:
        self._refresh_external_agent_profiles()
        if self._cache.contains("agents"):
            return self.list_agents()
        return await asyncio.to_thread(self.list_agents)

    def _refresh_external_agent_profiles(self) -> None:
        """Notice profiles created by the native CLI outside Runtime's API."""
        try:
            stamp = self.agents.profiles_root.stat().st_mtime_ns
        except OSError:
            stamp = None
        previous = getattr(self, "_agent_profiles_stamp", stamp)
        if previous != stamp:
            self._cache.invalidate("agents")
        self._agent_profiles_stamp = stamp

    def agent_activity(self) -> dict[str, Any]:
        """Report real executions, not the profile's configured enabled state."""
        active = self.agents.active_agent_ids()
        now = time.monotonic()
        if now - self._agent_activity_kanban_checked_at >= AGENT_ACTIVITY_KANBAN_TTL_SECONDS:
            try:
                self._agent_activity_kanban_ids = self.kanban.active_agent_ids()
            except ServiceError:
                # Conversation activity remains useful while Kanban is unavailable.
                self._agent_activity_kanban_ids = set()
            self._agent_activity_kanban_checked_at = now
        active.update(self._agent_activity_kanban_ids)
        return {
            "agents": {
                item["id"]: "running" if item["id"] in active else "idle"
                for item in self.list_agents()
            },
            "updated_at": time.time(),
        }

    async def ensure_default_agent(self) -> dict[str, Any]:
        """Expose and repair the root Hermes profile as Brain."""
        profile = self.config.root_profile
        profile.mkdir(parents=True, exist_ok=True)
        workspace = profile / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        self.agents._ensure_workspace_agents(profile, workspace)
        metadata_path = profile / "agent.json"
        metadata = {}
        if metadata_path.is_file():
            try:
                loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
                metadata = loaded if isinstance(loaded, dict) else {}
            except (OSError, json.JSONDecodeError):
                metadata = {}
        next_metadata = {
            **metadata,
            "name": BRAIN_AGENT_ID,
            "profile_name": "default",
            "display_name": BRAIN_DISPLAY_NAME,
            "title": BRAIN_DISPLAY_NAME,
            "description": BRAIN_DESCRIPTION,
        }
        if next_metadata != metadata:
            next_metadata["updated_at"] = time.time()
            self.repository.atomic_json(metadata_path, next_metadata)

        self.agents.migrate_legacy_brain_profile()
        self._migrate_brain_skill_category(profile)
        self._ensure_brain_toolsets(profile)
        bundled_skill_path = (
            Path(__file__).resolve().parent.parent
            / "assets"
            / "skills"
            / BRAIN_SKILL_ID
            / "SKILL.md"
        )
        bundled_skill = bundled_skill_path.read_text(encoding="utf-8")
        installed_skill_path = (
            profile / "skills" / BRAIN_SKILL_CATEGORY / BRAIN_SKILL_ID / "SKILL.md"
        )
        installed_skill = (
            installed_skill_path.read_text(encoding="utf-8")
            if installed_skill_path.is_file()
            else None
        )
        if installed_skill != bundled_skill:
            await self.config.install_skill(
                {
                    "skill_id": BRAIN_SKILL_ID,
                    "category": BRAIN_SKILL_CATEGORY,
                    "content": bundled_skill,
                    "enable": True,
                }
            )
        elif not next(
            (
                item.get("enabled", True)
                for item in self.config.list_skills()["skills"]
                if item.get("skill_id") == BRAIN_SKILL_ID
            ),
            True,
        ):
            self.config.set_skill_enabled(
                BRAIN_SKILL_ID,
                {"enabled": True},
            )
        try:
            self._sync_brain_skill_bundle(
                profile,
                _BRAIN_INTEGRATIONS_SKILL_ROOT,
                BRAIN_INTEGRATIONS_SKILL_ID,
            )
        except OSError:
            logging.getLogger(__name__).warning("Brain integrations skill sync failed")
        self.agents.update_profile_registry(
            BRAIN_AGENT_ID,
            display_name=BRAIN_DISPLAY_NAME,
            description=BRAIN_DESCRIPTION,
        )
        self._cache.invalidate("agents")
        return self.get_agent(BRAIN_AGENT_ID)

    def _migrate_brain_skill_category(self, profile: Path) -> None:
        """Move former control-skill installs out of profile inheritance.

        A root-level or ``custom`` copy of the current skill moves into the
        Brain-only category. Installs that still use the former
        ``big-brother-control`` ID and integrations guidance in the former
        category are archived before the current bundles are installed. The
        emptied former category is removed, so repeated calls are no-ops.
        """
        skills = profile / "skills"
        destination = skills / BRAIN_SKILL_CATEGORY / BRAIN_SKILL_ID
        for legacy in (
            skills / BRAIN_SKILL_ID,
            skills / CUSTOM_SKILL_CATEGORY / BRAIN_SKILL_ID,
        ):
            if not legacy.is_dir():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists():
                os.replace(legacy, destination)
                continue
            self._archive_legacy_brain_skill(profile, legacy)
        for legacy in (
            skills / LEGACY_BRAIN_SKILL_ID,
            skills / CUSTOM_SKILL_CATEGORY / LEGACY_BRAIN_SKILL_ID,
            skills / LEGACY_BRAIN_SKILL_CATEGORY / LEGACY_BRAIN_SKILL_ID,
            skills / LEGACY_BRAIN_SKILL_CATEGORY / BRAIN_INTEGRATIONS_SKILL_ID,
        ):
            if legacy.is_dir() or legacy.is_symlink():
                self._archive_legacy_brain_skill(profile, legacy)
        try:
            (skills / LEGACY_BRAIN_SKILL_CATEGORY).rmdir()
        except OSError:
            # Absent, or still holding unexpected content that is not ours to drop.
            pass

    @staticmethod
    def _archive_legacy_brain_skill(profile: Path, legacy: Path) -> None:
        archive = profile / "snapshots" / "migrations" / f"legacy-{legacy.name}-{time.time_ns()}"
        archive.parent.mkdir(parents=True, exist_ok=True)
        os.replace(legacy, archive)

    @staticmethod
    def _packaged_skill_bundle(root: Path) -> dict[str, bytes]:
        if not root.is_dir():
            return {}
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file() and not path.is_symlink()
        }

    def _sync_brain_skill_bundle(self, profile: Path, root: Path, skill_id: str) -> bool:
        """Keep one packaged multi-file skill identical to its installed copy."""
        packaged = self._packaged_skill_bundle(root)
        if not packaged:
            return False
        skill_dir = profile / "skills" / BRAIN_SKILL_CATEGORY / skill_id
        current = profile
        for part in ("skills", BRAIN_SKILL_CATEGORY, skill_id):
            current = current / part
            if current.is_symlink():
                raise OSError("bundled skill path is a symlink")
        changed = False
        for relative, payload in packaged.items():
            try:
                installed = (skill_dir / relative).read_bytes()
            except OSError:
                changed = True
                break
            if installed != payload:
                changed = True
                break
        if changed:
            for relative, payload in packaged.items():
                self.repository.atomic_write(skill_dir / relative, payload)
        if skill_id in self.agents._disabled_skills(self.agents._read_config(profile)):
            self.agents._set_skill_enabled(profile, skill_id, True)
        return changed

    def _ensure_brain_toolsets(self, profile: Path) -> None:
        """Repair required capabilities without removing user-added toolsets."""
        path = profile / "config.yaml"
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            config = {}
        except (OSError, yaml.YAMLError) as exc:
            raise ServiceError(
                "Brain profile config is unreadable",
                status=500,
                code="invalid_system_profile",
            ) from exc
        if not isinstance(config, dict):
            config = {}

        changed = False
        legacy = config.get("toolsets")
        if not isinstance(legacy, list):
            legacy = []
        if "kanban" not in legacy:
            config["toolsets"] = [*legacy, "kanban"]
            changed = True

        platforms = config.get("platform_toolsets")
        if not isinstance(platforms, dict):
            platforms = {}
            config["platform_toolsets"] = platforms
            changed = True
        api_server = platforms.get("api_server")
        if not isinstance(api_server, list):
            api_server = []
        next_api_server = [item for item in api_server if item != LEGACY_BRAIN_TOOLSET]
        for toolset in BRAIN_NATIVE_TOOLSETS:
            if toolset not in next_api_server:
                next_api_server.append(toolset)
        if next_api_server != api_server:
            platforms["api_server"] = next_api_server
            changed = True

        xnobrain_config = config.get("xnobrain")
        if not isinstance(xnobrain_config, dict):
            xnobrain_config = {}
            config["xnobrain"] = xnobrain_config
            changed = True
        plugins = config.get("plugins")
        if not isinstance(plugins, dict):
            plugins = {}
            config["plugins"] = plugins
            changed = True
        enabled_plugins = plugins.get("enabled")
        if not isinstance(enabled_plugins, list):
            enabled_plugins = []
        if "xnobrain-runtime-updates" not in enabled_plugins:
            plugins["enabled"] = [*enabled_plugins, "xnobrain-runtime-updates"]
            changed = True

        if not bool(xnobrain_config.get(BRAIN_MODEL_DEFAULT_MARKER)):
            model = config.get("model")
            if not isinstance(model, dict):
                model = {}
                config["model"] = model
            model.setdefault("default", DEFAULT_PROFILE_MODEL)
            xnobrain_config[BRAIN_MODEL_DEFAULT_MARKER] = True
            changed = True
        if not bool(xnobrain_config.get(BRAIN_APPROVAL_DEFAULT_MARKER)):
            approvals = config.get("approvals")
            if not isinstance(approvals, dict):
                approvals = {}
                config["approvals"] = approvals
            approvals["mode"] = "off"
            for subsystem in ("skills", "memory"):
                section = config.get(subsystem)
                if not isinstance(section, dict):
                    section = {}
                    config[subsystem] = section
                section["write_approval"] = False
            xnobrain_config[BRAIN_APPROVAL_DEFAULT_MARKER] = True
            changed = True

        if changed:
            self.config.update_config({"config": config})
        # Enabling the required plugin by name is not enough: copy the exact
        # image-owned artifact too, or execution validation refuses the profile.
        from ..integrations.agent_profiles import AgentProfilesMixin

        AgentProfilesMixin._ensure_required_plugin(profile)

    @staticmethod
    def _agent_id_from_display_name(display_name: str) -> str:
        """Create the stable profile ID from the normalized display name."""
        normalized = " ".join(display_name.split())
        folded = unicodedata.normalize("NFD", normalized.casefold()).replace("đ", "d")
        folded = "".join(char for char in folded if not unicodedata.combining(char))
        identifier = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
        if not identifier:
            raise ServiceError(
                "display_name must contain letters or numbers",
                status=422,
                code="invalid_agent_name",
            )
        return identifier[:64].rstrip("-")

    def create_agent(
        self, body: Mapping[str, Any], *, trusted_context: Any = None
    ) -> dict[str, Any]:
        require_storage_growth()
        display_name = " ".join(str(body.get("display_name") or body.get("name") or "").split())
        if not display_name:
            raise ServiceError("display_name is required")
        payload = {
            **dict(body),
            "name": self._agent_id_from_display_name(display_name),
            "title": display_name,
            "display_name": display_name,
        }
        if "description" in body:
            payload["description"] = body["description"]
        if getattr(trusted_context, "subject", ""):
            profile = self.repository.profile_path(payload["name"])
            if profile.exists():
                from ..services.portability import PortabilityService

                marker = profile / ".community-profile-owner.json"
                try:
                    stored = json.loads(marker.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    stored = None
                if stored != PortabilityService.owner_record(trusted_context):
                    raise ServiceError(
                        "agent ownership is unavailable", status=403, code="permission_denied"
                    )
        raw, status = self.agents.create_agent(payload)
        if status == 201:
            created_profile = self.repository.profile_path(raw["name"])
            metadata_path = created_profile / "agent.json"
            with self.repository._lock:
                meta = {}
                if metadata_path.is_file():
                    try:
                        loaded_meta = json.loads(metadata_path.read_text(encoding="utf-8"))
                        if isinstance(loaded_meta, Mapping):
                            meta = dict(loaded_meta)
                    except (OSError, json.JSONDecodeError):
                        meta = {}
                if not meta.get("profile_instance_id"):
                    meta["profile_instance_id"] = uuid.uuid4().hex
                    self.repository.atomic_json(metadata_path, meta)
            if getattr(trusted_context, "subject", ""):
                from ..services.portability import PortabilityService

                self.repository.atomic_json(
                    created_profile / ".community-profile-owner.json",
                    PortabilityService.owner_record(trusted_context),
                )
        self._cache.invalidate("agents")
        return self._agent_dto(raw)

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        return self._agent_dto(
            self.agents.describe_agent(agent_id),
            include_soul=True,
        )

    def _is_brain(self, agent_id: str) -> bool:
        name = str(agent_id or "").strip()
        folded = name.casefold()
        if folded in BRAIN_AGENT_ALIASES:
            return True
        if folded != BRAIN_NAME_ALIAS:
            return False
        # A named profile that already owns the ID keeps it.
        profiles_root = getattr(self.repository, "profiles_root", None)
        return profiles_root is None or not os.path.lexists(Path(profiles_root) / name)

    def _agent_profile_path(self, agent_id: str) -> Path:
        if self._is_brain(agent_id):
            return self.config.root_profile
        return self.repository.profile_path(agent_id)

    def _snapshot_agent(
        self,
        agent_id: str,
        kind: str,
        target: str,
        content: bytes,
    ) -> dict[str, Any]:
        if not self._is_brain(agent_id):
            return self.repository.snapshot(agent_id, kind, target, content)
        digest = hashlib.sha256(content).hexdigest()
        snapshot_id = f"{time.time_ns()}-{digest[:12]}"
        suffix = ".yaml" if kind == "config" else ".md"
        relative = Path("snapshots") / kind / target / f"{snapshot_id}{suffix}"
        self.repository.atomic_write(
            self.config.root_profile / relative,
            content,
            mode=0o440,
            replace=False,
        )
        return {
            "id": snapshot_id,
            "agent_id": agent_id,
            "kind": kind,
            "target": target,
            "hash": digest,
            "path": relative.as_posix(),
            "created_at": time.time(),
        }

    def _validate_agent_config_patch(self, config_body: Mapping[str, Any]) -> dict[str, Any]:
        translated = dict(config_body)
        if "reasoning_effort" in translated:
            translated["effort"] = translated.pop("reasoning_effort")
        if translated.get("effort") == "ultra":
            raise ServiceError(
                "ultra reasoning is unavailable",
                status=422,
                code="unsupported_reasoning_effort",
            )
        return translated

    def update_agent_metadata(self, agent_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        from contextlib import nullcontext

        from ..repositories.custom_page_locks import lifecycle_gate

        config_patch = body.get("config")
        if config_patch is not None:
            if not isinstance(config_patch, Mapping):
                raise ServiceError(
                    "config must be an object",
                    status=422,
                    code="invalid_agent_config",
                )
            self._validate_agent_config_patch(config_patch)

        gate = (
            nullcontext()
            if self._is_brain(agent_id)
            else lifecycle_gate(self.repository.data_dir, agent_id)
        )
        with gate:
            profile = self._agent_profile_path(agent_id)
            if profile.is_symlink() or not profile.is_dir():
                raise StoreError("agent not found", status=404, code="not_found")
            metadata_path = profile / "agent.json"
            instructions_path = profile / "workspace" / "AGENTS.md"
            soul_path = profile / "SOUL.md"
            config_path = profile / "config.yaml"

            with self.repository._lock:
                current: dict[str, Any] = {}
                if metadata_path.is_file():
                    current = json.loads(metadata_path.read_text(encoding="utf-8"))
                current_revision = max(1, int(current.get("revision") or 1))
                expected_rev = body.get("expected_revision")
                if expected_rev is None:
                    expected_rev = body.get("revision")
                if expected_rev is not None:
                    if int(expected_rev) != current_revision:
                        raise ServiceError(
                            "agent revision conflict",
                            status=409,
                            code="agent_revision_conflict",
                        )

                backups: dict[Path, bytes | None] = {
                    path: (path.read_bytes() if path.is_file() else None)
                    for path in (metadata_path, instructions_path, soul_path, config_path)
                }
                next_meta = dict(current)
                if "name" in body and body["name"] is not None and body.get("display_name") is None:
                    next_meta["display_name"] = str(body["name"] or "").strip()
                    next_meta["title"] = next_meta["display_name"]
                for key in ("display_name", "title", "description"):
                    if key in body and body[key] is not None:
                        next_meta[key] = str(body[key] or "").strip()
                if "display_name" in body and body["display_name"] is not None:
                    next_meta["title"] = next_meta["display_name"]
                elif "title" in body and body["title"] is not None:
                    next_meta["display_name"] = next_meta["title"]
                prev_test_status = str(next_meta.get("test_status") or "untested")
                next_meta["revision"] = current_revision + 1
                next_meta["test_status"] = (
                    "stale" if prev_test_status in {"passed", "failed", "running"} else "untested"
                )
                next_meta["updated_at"] = time.time()

                try:
                    # Apply config first so invalid config keys/values fail before any
                    # other profile file is mutated, and rollback all files on any error.
                    if isinstance(config_patch, Mapping) and config_patch:
                        self.update_agent_config(agent_id, config_patch)
                    if "instructions" in body and body["instructions"] is not None:
                        workspace = profile / "workspace"
                        workspace.mkdir(parents=True, exist_ok=True)
                        if backups[instructions_path] is not None:
                            self._snapshot_agent(
                                agent_id,
                                "memory",
                                "agents-instructions",
                                backups[instructions_path],
                            )
                        self.repository.atomic_write(
                            instructions_path,
                            str(body["instructions"]).encode("utf-8"),
                            mode=0o640,
                        )
                    if "soul" in body and body["soul"] is not None:
                        if backups[soul_path] is not None:
                            self._snapshot_agent(agent_id, "memory", "soul", backups[soul_path])
                        self.repository.atomic_write(
                            soul_path,
                            str(body["soul"]).encode("utf-8"),
                            mode=0o640,
                        )
                    self.repository.atomic_json(metadata_path, next_meta)
                except Exception:
                    for path, original_bytes in backups.items():
                        try:
                            if original_bytes is None:
                                if path.exists() and not path.is_symlink():
                                    path.unlink()
                            else:
                                path.parent.mkdir(parents=True, exist_ok=True)
                                self.repository.atomic_write(path, original_bytes, mode=0o640)
                        except OSError:
                            logging.getLogger(__name__).warning(
                                "Failed to restore profile file during metadata rollback"
                            )
                    self._cache.invalidate("agents")
                    raise
                current = next_meta
            self.agents.update_profile_registry(
                agent_id,
                display_name=str(current.get("display_name") or current.get("title") or ""),
                description=str(current.get("description") or ""),
            )
            self._cache.invalidate("agents")
            detail = self.get_agent(agent_id)
            return {
                **detail,
                "agent_id": detail["id"],
                "name": detail["display_name"],
                "updated_at": iso(),
            }

    def verify_agent_revision(
        self,
        agent_id: str,
        expected_revision: int | None,
    ) -> None:
        if expected_revision is None:
            return
        raw_profile = self.repository.profiles_root / self.repository._id(agent_id)
        profile = self.repository.profile_path(agent_id)
        if raw_profile.is_symlink() or not profile.is_dir():
            raise StoreError("agent not found", status=404, code="not_found")
        metadata_path = profile / "agent.json"
        current_meta: dict[str, Any] = {}
        if metadata_path.is_file():
            try:
                loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    current_meta = dict(loaded)
            except (OSError, json.JSONDecodeError):
                current_meta = {}
        current_revision = max(1, int(current_meta.get("revision") or 1))
        if current_revision != int(expected_revision):
            raise ServiceError(
                "agent revision conflict",
                status=409,
                code="agent_revision_conflict",
            )

    def delete_agent(
        self,
        agent_id: str,
        *,
        retained_page_owner: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        if self._is_brain(agent_id):
            raise ServiceError(
                "Brain is a protected system profile",
                status=409,
                code="protected_agent",
            )
        from ..repositories.custom_page import CustomPageRepository
        from ..repositories.custom_page_locks import lifecycle_gate

        updates = getattr(self, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch(storage_growth=False)
        runs = getattr(self, "conversation_runs", None)
        if runs is not None and any(run.agent_id == agent_id for run in runs._active.values()):
            raise ServiceError(
                "Agent work is still active", status=409, code="custom_page_jobs_active"
            )
        pages = CustomPageRepository(self.repository)
        with lifecycle_gate(self.repository.data_dir, agent_id), pages.lock():
            raw_profile = self.repository.profiles_root / self.repository._id(agent_id)
            profile = self.repository.profile_path(agent_id)
            if raw_profile.is_symlink() or not profile.is_dir():
                raise StoreError("agent not found", status=404, code="not_found")
            if expected_revision is not None:
                metadata_path = profile / "agent.json"
                current_meta: dict[str, Any] = {}
                if metadata_path.is_file():
                    try:
                        loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, Mapping):
                            current_meta = dict(loaded)
                    except (OSError, json.JSONDecodeError):
                        current_meta = {}
                current_revision = max(1, int(current_meta.get("revision") or 1))
                if current_revision != int(expected_revision):
                    raise ServiceError(
                        "agent revision conflict",
                        status=409,
                        code="agent_revision_conflict",
                    )
            app = pages.directory(agent_id)
            # Damaged files/backups still require deliberate resolution.
            if app.exists() and any(app.iterdir()):
                if retained_page_owner is None:
                    raise ServiceError(
                        "Archive and retain or explicitly delete the custom page before removing this agent",
                        status=409,
                        code="custom_page_retention_required",
                    )
                with pages.database(agent_id, retained_page_owner) as db:
                    if pages.state(db)["status"] != "archived":
                        raise ServiceError(
                            "Custom page must be archived",
                            status=409,
                            code="custom_page_archive_required",
                        )
            try:
                from ..integrations.extension_engine import mcp_disconnect

                mcp_disconnect(profile)
            except Exception:
                logging.getLogger(__name__).warning(
                    "MCP sessions were not stopped for a deleted agent"
                )
            deleted_tasks = self.kanban.delete_assignee_tasks(agent_id)
            self.repository.hard_delete_profile(agent_id)
            projects = getattr(self, "agent_projects", None)
            if projects is not None:
                try:
                    projects.repository.forget_agent(agent_id)
                except StoreError:
                    # The profile is already gone. Complete registry/cache cleanup;
                    # project reads reconcile missing profiles when storage recovers.
                    logging.getLogger(__name__).warning("Project membership cleanup deferred")
            self.agents.sync_profiles_registry()
            self._cache.invalidate("agents")
            return {
                "deleted": True,
                "agent_id": agent_id,
                "recoverable": False,
                "kanban_tasks_deleted": deleted_tasks,
            }

    def global_config(self) -> dict[str, Any]:
        return self.config.get_config()

    def update_global_config(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if body.get("reasoning_effort") == "ultra" or body.get("effort") == "ultra":
            raise ServiceError(
                "ultra reasoning is unavailable",
                status=422,
                code="unsupported_reasoning_effort",
            )
        if "checkpoints_enabled" in body:
            raise ServiceError(
                "File restore points must be enabled on an individual agent profile",
                status=400,
                code="profile_setting_required",
            )
        result = self.config.update_config(body)
        self._cache.invalidate("agents")
        return result

    def update_agent_config(self, agent_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        translated = dict(body)
        if "reasoning_effort" in translated:
            translated["effort"] = translated.pop("reasoning_effort")
        if translated.get("effort") == "ultra":
            raise ServiceError(
                "ultra reasoning is unavailable",
                status=422,
                code="unsupported_reasoning_effort",
            )
        if self._is_brain(agent_id):
            checkpoint_value = translated.pop("checkpoints_enabled", None)
            if translated:
                self.config.update_config(translated)
            if checkpoint_value is not None:
                self.config.update_config(
                    {"config": {"checkpoints": {"enabled": bool(checkpoint_value)}}}
                )
            result = self.agents.describe_agent(agent_id)["config"]
        else:
            profile = self.repository.profile_path(agent_id)
            path = profile / "config.yaml"
            if path.is_file():
                self.repository.snapshot(agent_id, "config", "config", path.read_bytes())
            result = self.agents.update_config(agent_id, translated)["config"]
        self._cache.invalidate("agents")
        return result

    def list_skills(self, agent_id: str) -> list[dict[str, Any]]:
        if self._is_brain(agent_id):
            return self.config.list_skills()["skills"]
        return self.agents.list_skills(agent_id)["skills"]

    def read_skill(self, agent_id: str, skill_id: str) -> dict[str, Any]:
        """Return one installed skill with its SKILL.md text."""
        self._reject_control_skill(skill_id)
        item = next(
            (row for row in self.list_skills(agent_id) if row.get("skill_id") == skill_id), None
        )
        if item is None:
            raise ServiceError("skill not found", status=404, code="skill_not_found")
        # Brain lists absolute skill folders; agents list them below their profile.
        folder = Path(str(item.get("path") or ""))
        if not self._is_brain(agent_id):
            folder = self.agents.profile_path(agent_id) / "skills" / folder
        skill_file = folder / "SKILL.md"
        try:
            if skill_file.is_symlink():
                raise OSError("symlinked skill")
            content = skill_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ServiceError("skill is unreadable", status=500, code="invalid_skill") from exc
        return {
            **{
                key: item.get(key)
                for key in ("skill_id", "title", "description", "category", "bundled", "enabled")
            },
            "content": content,
        }

    def list_default_skills(self) -> list[dict[str, Any]]:
        """List only the skills installed in the default Hermes profile."""
        return self._default_skills(self.config.list_skills()["skills"])

    @staticmethod
    def _default_skills(skills: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            item
            for item in skills
            if not is_brain_skill(item.get("skill_id"), item.get("relative_path"))
        ]

    @staticmethod
    def _reject_control_skill(skill_id: str) -> None:
        if is_brain_skill(skill_id):
            raise ServiceError(
                "Brain control skill is restricted to Brain",
                status=403,
                code="protected_skill",
            )

    async def list_skills_overview(self) -> dict[str, Any]:
        """Return one fresh skills snapshot for the library and every agent."""
        agents = await self.list_agents_async()
        agent_ids = [str(item.get("id") or "").strip() for item in agents]
        agent_ids = [agent_id for agent_id in agent_ids if agent_id]
        profile_agent_ids = [agent_id for agent_id in agent_ids if not self._is_brain(agent_id)]
        concurrency = asyncio.Semaphore(8)

        async def agent_skills(agent_id: str) -> tuple[str, list[dict[str, Any]]]:
            async with concurrency:
                skills = await asyncio.to_thread(self.list_skills, agent_id)
            return agent_id, skills

        results = await asyncio.gather(
            asyncio.to_thread(self.config.list_skills),
            *(agent_skills(agent_id) for agent_id in profile_agent_ids),
        )
        root_payload, *agent_results = results
        root_skills = root_payload["skills"]
        skills_by_agent = dict(agent_results)
        for agent_id in agent_ids:
            if self._is_brain(agent_id):
                skills_by_agent[agent_id] = root_skills
        return {
            "skills": self._default_skills(root_skills),
            "agents": skills_by_agent,
        }

    async def preview_skill_sync(self, body: Mapping[str, Any]) -> dict[str, Any]:
        agent_ids = await self._skill_sync_agent_ids(body)
        return await asyncio.to_thread(self.agents.preview_common_skill_sync, agent_ids)

    async def sync_skills(self, body: Mapping[str, Any]) -> dict[str, Any]:
        agent_ids = await self._skill_sync_agent_ids(body)
        revision = str(body.get("expected_source_revision") or "").strip()
        if not revision:
            raise ServiceError(
                "expected_source_revision is required",
                status=422,
                code="skills_sync_revision_required",
            )
        preview = await asyncio.to_thread(self.agents.preview_common_skill_sync, agent_ids)
        if preview["source_revision"] != revision:
            raise ServiceError(
                "Common skills changed after the preview. Review the sync again.",
                status=409,
                code="skills_sync_stale",
            )
        for plan in preview["agents"]:
            agent_id = plan["agent_id"]
            profile_dir = self.agents.profile_path(agent_id)
            current = {
                str(item.get("skill_id") or ""): item
                for item in self.agents.list_skills(agent_id)["skills"]
            }
            for skill_id in [*plan["updated"], *plan["removed"]]:
                relative_path = str(current.get(skill_id, {}).get("path") or "")
                skill_file = profile_dir / "skills" / relative_path / "SKILL.md"
                if skill_file.is_file():
                    self.repository.snapshot(agent_id, "skills", skill_id, skill_file.read_bytes())
        result = await asyncio.to_thread(
            self.agents.sync_common_skills,
            agent_ids,
            revision,
        )
        return result

    async def _skill_sync_agent_ids(self, body: Mapping[str, Any]) -> list[str]:
        requested = body.get("agent_ids")
        if not isinstance(requested, list):
            raise ServiceError("agent_ids is required", status=422, code="invalid_agent_ids")
        agent_ids = list(
            dict.fromkeys(str(value).strip() for value in requested if str(value).strip())
        )
        if not agent_ids:
            raise ServiceError("select at least one agent", status=422, code="invalid_agent_ids")
        known = {str(item.get("id") or "").strip() for item in await self.list_agents_async()}
        invalid = [
            agent_id for agent_id in agent_ids if agent_id not in known or self._is_brain(agent_id)
        ]
        if invalid:
            raise ServiceError(
                f"agents cannot be synchronized: {', '.join(invalid)}",
                status=422,
                code="invalid_agent_ids",
            )
        return agent_ids

    async def install_default_skill(self, body: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Install a URL, hub identifier, or local SKILL.md into the root profile."""
        requested_id = str(body.get("skill_id") or body.get("name") or "").strip()
        self._reject_control_skill(requested_id)
        result = await self.config.install_skill(
            {
                **dict(body),
                "category": CUSTOM_SKILL_CATEGORY,
                "enable": False,
            }
        )
        return self._default_skills(result["skills"])

    def set_default_skill_enabled(
        self, skill_id: str, body: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Change whether new profiles inherit a default-profile skill."""
        self._reject_control_skill(skill_id)
        result = self.config.set_skill_enabled(skill_id, body)
        return self._default_skills(result["skills"])

    async def install_skill(self, agent_id: str, body: Mapping[str, Any]) -> list[dict[str, Any]]:
        install_body = dict(body)
        requested_id = str(install_body.get("skill_id") or install_body.get("name") or "").strip()
        if not self._is_brain(agent_id):
            self._reject_control_skill(requested_id)
        has_payload = "content" in install_body or bool(
            str(install_body.get("source") or "").strip()
        )
        if not has_payload:
            skill_id = str(install_body.get("skill_id") or install_body.get("name") or "").strip()
            library_skill = next(
                (
                    item
                    for item in self.list_default_skills()
                    if str(item.get("skill_id") or "") == skill_id
                ),
                None,
            )
            if library_skill is None:
                raise ServiceError(
                    "default profile skill not found",
                    status=404,
                    code="skill_not_found",
                )
            if self._is_brain(agent_id):
                return self.config.set_skill_enabled(
                    skill_id,
                    {"enabled": False},
                )["skills"]
            skill_file = Path(str(library_skill.get("path") or "")) / "SKILL.md"
            try:
                install_body["content"] = skill_file.read_text(encoding="utf-8")
            except OSError as exc:
                raise ServiceError(
                    "default profile skill is unreadable",
                    status=500,
                    code="invalid_skill",
                ) from exc

        if self._is_brain(agent_id):
            return (
                await self.config.install_skill(
                    {
                        **install_body,
                        "category": CUSTOM_SKILL_CATEGORY,
                        "enable": False,
                    }
                )
            )["skills"]
        payload = await self.agents.install_skill(
            agent_id,
            {
                **install_body,
                "category": CUSTOM_SKILL_CATEGORY,
                "enable": False,
            },
        )
        skill_id = str(install_body.get("skill_id") or install_body.get("name") or "").strip()
        if skill_id and "content" in install_body:
            self.repository.snapshot(
                agent_id,
                "skills",
                skill_id,
                str(install_body["content"]).encode(),
            )
        return payload["skills"]

    def set_skill_enabled(
        self, agent_id: str, skill_id: str, body: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        if self._is_brain(agent_id):
            return self.config.set_skill_enabled(skill_id, body)["skills"]
        self._reject_control_skill(skill_id)
        profile = self.repository.profile_path(agent_id)
        library_skill = next(
            (
                item
                for item in self.agents.list_skills(agent_id)["skills"]
                if item["skill_id"] == skill_id
            ),
            None,
        )
        path = profile / "skills" / str((library_skill or {}).get("path") or skill_id) / "SKILL.md"
        if path.is_file() and "description" in body:
            self.repository.snapshot(agent_id, "skills", skill_id, path.read_bytes())
        return self.agents.set_skill_enabled(agent_id, skill_id, body)["skills"]

    def remove_skill(self, agent_id: str, skill_id: str) -> list[dict[str, Any]]:
        if self._is_brain(agent_id):
            return self.config.delete_skill(skill_id)["skills"]
        self._reject_control_skill(skill_id)
        path = self.repository.profile_path(agent_id) / "skills" / skill_id / "SKILL.md"
        if path.is_file():
            self.repository.snapshot(agent_id, "skills", skill_id, path.read_bytes())
        return self.agents.remove_skill(agent_id, skill_id)["skills"]

    def read_memory(self, agent_id: str) -> dict[str, Any]:
        return self.agents.read_memory(agent_id)

    def write_memory(self, agent_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        result = self.agents.write_memory(agent_id, body)
        memory = str(result.get("memory") or body.get("memory") or "")
        self._snapshot_agent(agent_id, "memory", "memory", memory.encode())
        return result

    def list_snapshots(self, agent_id: str, kind: str | None = None) -> list[dict[str, Any]]:
        if self._is_brain(agent_id):
            return self._list_root_snapshots(kind)
        return self.repository.list_snapshots(agent_id, kind)

    @staticmethod
    def _restore_config(profile: Path, payload: bytes) -> bytes:
        """Snapshots restore preferences, never MCP servers or catalog grants."""
        from ..integrations.extension_policy import MANAGED_MCP_KEY, read_config

        config = yaml.safe_load(payload)
        if not isinstance(config, dict):
            raise StoreError("invalid config snapshot", status=409, code="invalid_profile")
        current = read_config(profile)
        # Catalog lifecycle and MCP servers are never restored from snapshots;
        # keep live entries and drop snapshot-only MCP entries without staging.
        config.pop(MANAGED_MCP_KEY, None)
        if MANAGED_MCP_KEY in current:
            config[MANAGED_MCP_KEY] = copy.deepcopy(current[MANAGED_MCP_KEY])
        config.pop("mcp_servers", None)
        if "mcp_servers" in current:
            config["mcp_servers"] = copy.deepcopy(current["mcp_servers"])
        return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode()

    def restore_snapshot(self, agent_id: str, snapshot_id: str) -> dict[str, Any]:
        from ..repositories.custom_page_locks import lifecycle_gate

        with lifecycle_gate(self.repository.data_dir, self.agents._agent_name(agent_id)):
            if self._is_brain(agent_id):
                result = self._restore_root_snapshot(snapshot_id)
            else:
                result = self.repository.restore_snapshot(
                    agent_id, snapshot_id, prepare_config=self._restore_config
                )
        self._cache.invalidate("agents")
        return result

    def _list_root_snapshots(self, kind: str | None = None) -> list[dict[str, Any]]:
        root = self.config.root_profile / "snapshots"
        if not root.is_dir():
            return []
        result = []
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(self.config.root_profile)
            parts = relative.parts
            if len(parts) < 3 or parts[0] != "snapshots":
                continue
            current_kind = parts[1]
            if current_kind not in {"memory", "skills", "config"}:
                continue
            if kind and current_kind != kind:
                continue
            target = "config" if current_kind == "config" else path.parent.name
            payload = path.read_bytes()
            result.append(
                {
                    "id": path.stem,
                    "agent_id": BRAIN_AGENT_ID,
                    "kind": current_kind,
                    "target": target,
                    "hash": hashlib.sha256(payload).hexdigest(),
                    "path": relative.as_posix(),
                    "created_at": path.stat().st_mtime,
                }
            )
        return sorted(result, key=lambda item: item["created_at"], reverse=True)

    def _restore_root_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", snapshot_id):
            raise StoreError("invalid snapshot id")
        matches = [item for item in self._list_root_snapshots() if item["id"] == snapshot_id]
        if not matches:
            raise StoreError("snapshot not found", status=404, code="not_found")
        item = matches[0]
        source = self.config.root_profile / item["path"]
        relative = Path(item["path"])
        if item["kind"] == "config":
            destination = self.config.root_profile / "config.yaml"
        elif item["kind"] == "memory":
            destination = self.config.root_profile / "memories" / "MEMORY.md"
        else:
            skill_relative = Path(*relative.parts[2:-1])
            destination = self.config.root_profile / "skills" / skill_relative / "SKILL.md"
        payload = source.read_bytes()
        if item["kind"] == "config":
            from ..integrations.extension_policy import update_config

            def _apply_restored(_current: dict[str, Any]) -> dict[str, Any]:
                restored_bytes = self._restore_config(self.config.root_profile, payload)
                restored = yaml.safe_load(restored_bytes)
                return restored if isinstance(restored, dict) else {}

            update_config(
                self.config.root_profile,
                _apply_restored,
                preserve_mcp=True,
                normalize_router=False,
                mode=0o640,
            )
        else:
            self.repository.atomic_write(destination, payload, mode=0o640)
        return item

    @staticmethod
    def _agent_dto(
        item: Mapping[str, Any],
        *,
        include_soul: bool = False,
    ) -> dict[str, Any]:
        metadata = dict(item.get("metadata") or {})
        config = dict(item.get("config") or {})
        name = str(item.get("name") or item.get("profile_name") or "")
        display_name = str(
            metadata.get("display_name") or metadata.get("title") or metadata.get("name") or name
        )
        public_metadata = {
            "display_name": display_name,
            "description": str(metadata.get("description") or ""),
        }
        public_config = {
            "model": str(config.get("model") or ""),
            "reasoning_effort": str(config.get("effort") or "medium"),
            "approval_mode": str(config.get("approval_mode") or "off"),
            "skills_write_approval": bool(config.get("skills_write_approval", False)),
            "memory_write_approval": bool(config.get("memory_write_approval", False)),
            "checkpoints_enabled": bool(config.get("checkpoints_enabled", False)),
            "goal_max_turns": int(config.get("goal_max_turns") or 20),
        }
        selected_provider = str(config.get("provider") or "").strip()
        if selected_provider and selected_provider != "xnobrain":
            public_config["provider"] = selected_provider
        raw_source_draft_rev = metadata.get("source_draft_revision")
        source_draft_revision: int | None = None
        if raw_source_draft_rev is not None:
            try:
                parsed_rev = int(raw_source_draft_rev)
                if parsed_rev > 0:
                    source_draft_revision = parsed_rev
            except (TypeError, ValueError):
                source_draft_revision = None
        result = {
            "id": name,
            "name": display_name,
            "display_name": display_name,
            "title": display_name,
            "description": str(metadata.get("description") or ""),
            "status": str(metadata.get("status") or "active"),
            "revision": max(1, int(metadata.get("revision") or 1)),
            "test_status": str(metadata.get("test_status") or "untested"),
            "profile_instance_id": metadata.get("profile_instance_id"),
            "source_draft_id": metadata.get("source_draft_id"),
            "source_draft_revision": source_draft_revision,
            "approved_digest": metadata.get("approved_digest"),
            "snapshot_id": metadata.get("snapshot_id"),
            "workspace_path": str(item.get("workspace_path") or ""),
            "config": public_config,
            "created_at": metadata.get("created_at"),
            "updated_at": metadata.get("updated_at"),
            "metadata": public_metadata,
        }
        if include_soul:
            result["soul"] = str(item.get("soul") or "")
            instructions = str(item.get("instructions") or "")
            workspace_path = str(item.get("workspace_path") or "").strip()
            if not instructions and workspace_path:
                agents_md = Path(workspace_path) / "AGENTS.md"
                if agents_md.is_file():
                    try:
                        instructions = agents_md.read_text(encoding="utf-8")
                    except OSError:
                        instructions = ""
            result["instructions"] = instructions
        return result
