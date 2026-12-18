"""Per-profile extension orchestration and approval policy."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from ..integrations import (
    control_mcp,
    extension_engine,
    extension_policy,
    extension_recovery,
    native_provider_packages,
    plugin_formats,
)
from ..integrations.hermes_support import AgentAPIError
from ..repositories.base import StoreError
from ..repositories.custom_page_locks import lifecycle_gate
from ..repositories.extension_operations import ExtensionOperationStore
from .base import ServiceError

_PLUGIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_GIT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_MAX_CLONE_BYTES = 8 * 1024 * 1024
_CLONE_TIMEOUT = 300
_LOGGER = logging.getLogger(__name__)
_MARKETPLACE_LOCK = threading.RLock()
_MARKETPLACE_MANIFESTS = (
    Path(".claude-plugin") / "marketplace.json",
    Path(".agents") / "plugins" / "marketplace.json",
)
_MAX_MARKETPLACE_ENTRIES = 1000


class ExtensionsService:
    def __init__(self, repository, agents):
        self.repository = repository
        self.agents = agents
        self.store = ExtensionOperationStore(repository.data_dir)
        self.worker = ExtensionOperationWorker(self)

    def _personal_identity(
        self,
        trusted: Any,
        agent_id: str | None = None,
        *,
        enforce_feature: bool = True,
    ) -> str:
        """Return the durable owner key for a verified workspace request.

        Organization plugin management is accepted only for the agent named by
        the Control-signed management header. Organization-wide plugin storage
        such as marketplaces passes ``agent_id=None`` because Control already
        requires an organization administrator for those paths.
        """
        if enforce_feature:
            self._require_feature()
        subject = str(getattr(trusted, "subject", "") or "")
        tenant_id = str(getattr(trusted, "tenant_id", "") or "")
        if not subject or not tenant_id:
            raise ServiceError(
                "Verified personal identity required", status=401, code="identity_required"
            )
        ownership = dict(getattr(trusted, "ownership_context", None) or {})
        organization_id = str(getattr(trusted, "organization_id", "") or "")
        if organization_id or ownership.get("owner_kind") == "organization":
            if not organization_id:
                raise ServiceError(
                    "Organization workspace required", status=403, code="permission_denied"
                )
            if agent_id is not None and (
                str(getattr(trusted, "channel_manage_agent_id", "") or "") != agent_id
            ):
                raise ServiceError(
                    "Organization plugin management requires a signed agent grant",
                    status=403,
                    code="permission_denied",
                )
            if ownership.get("state", "active") != "active":
                raise ServiceError(
                    "Organization workspace is inactive", status=403, code="permission_denied"
                )
            return f"{tenant_id}\0organization:{organization_id}"
        if ownership.get("state", "active") != "active":
            raise ServiceError(
                "Personal workspace is inactive", status=403, code="permission_denied"
            )
        return f"{tenant_id}\0{subject}"

    def _profile(
        self,
        agent_id: str,
        trusted: Any,
        *,
        recover_publication: bool = True,
        write_owner: bool = True,
        enforce_feature: bool = True,
    ) -> tuple[Path, str]:
        owner_key = self._personal_identity(trusted, agent_id, enforce_feature=enforce_feature)
        try:
            profile = Path(self.agents.profile_path(agent_id))
        except Exception as error:
            raise ServiceError("Agent profile not found", status=404, code="not_found") from error
        if profile.is_symlink() or not profile.is_dir():
            raise ServiceError("Agent profile not found", status=404, code="not_found")
        profile = profile.resolve()
        if (
            profile != self.repository.root_profile
            and self.repository.profiles_root not in profile.parents
        ):
            raise ServiceError("Invalid agent profile", status=404, code="not_found")
        marker = profile / ".community-profile-owner.json"
        if marker.is_symlink():
            raise ServiceError(
                "Profile ownership unavailable", status=403, code="permission_denied"
            )
        ownership = dict(getattr(trusted, "ownership_context", None) or {})
        organization_id = str(getattr(trusted, "organization_id", "") or "")
        organization_request = bool(
            organization_id or ownership.get("owner_kind") == "organization"
        )
        if marker.exists():
            try:
                owner = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise ServiceError(
                    "Profile ownership unavailable", status=403, code="permission_denied"
                ) from error
            if organization_request:
                if not isinstance(owner, dict) or (
                    owner.get("tenant_id") != trusted.tenant_id
                    or owner.get("organization_id") != organization_id
                ):
                    raise ServiceError(
                        "Profile ownership unavailable", status=403, code="permission_denied"
                    )
            else:
                expected = {
                    "subject": trusted.subject,
                    "tenant_id": trusted.tenant_id,
                    "organization_id": "",
                }
                if owner != expected:
                    raise ServiceError(
                        "Profile ownership unavailable", status=403, code="permission_denied"
                    )
        elif organization_request:
            # The organization owns the agent profile, not the administrator who
            # first manages it, so the marker never records the request subject
            # as the durable owner. Read-only callers never claim the profile.
            if not write_owner:
                return profile, owner_key
            self.repository.atomic_json(
                marker,
                {
                    "subject": str(trusted.subject),
                    "tenant_id": str(trusted.tenant_id),
                    "organization_id": organization_id,
                },
            )
        if recover_publication:
            self._recover_publication(agent_id, profile)
            if (extension_policy.state_root(profile) / "mcp-recovery.json").exists():
                with self._lifecycle(agent_id):
                    self._recover_mcp_mirror(profile)
            # Plugins enabled before one-shot shadows existed get them on first load.
            if self._plugin_mcp_shadows(profile) is not None:
                try:
                    with self._lifecycle(agent_id):
                        self._sync_plugin_mcp_shadows(profile)
                except ServiceError:
                    pass  # busy or invalid config: the next request retries
        return profile, owner_key

    def connect_target(self, agent_id: str, trusted: Any) -> Path:
        """Validate a connect-card target without repairing or writing its profile."""
        self._require_feature()
        profile, _owner = self._profile(agent_id, trusted, recover_publication=False)
        return profile

    def authorize_read(self, agent_id: str, trusted: Any) -> bool:
        """Authorize read-only profile access without repairing or writing it.

        Uses the same ownership rule as every plugin and toolset read: verified
        identity, active workspace, and profile-owner or organization-grant
        match. The extension feature switch does not decide profile ownership,
        so a channel-only run keeps its channel state while extension sections
        report ``disabled``.
        """
        self._profile(
            agent_id,
            trusted,
            recover_publication=False,
            write_owner=False,
            enforce_feature=False,
        )
        return True

    @staticmethod
    def _require_feature() -> None:
        from ..feature_flags import FEATURE_AGENT_EXTENSIONS, enabled

        if not enabled(FEATURE_AGENT_EXTENSIONS):
            raise ServiceError("Agent extensions are disabled", status=404, code="not_found")

    @staticmethod
    def _state(profile: Path) -> dict[str, Any]:
        return extension_policy.load_state(profile)

    @staticmethod
    def _save(profile: Path, state: dict[str, Any]) -> None:
        extension_policy.save_state(profile, state)

    @contextmanager
    def _lifecycle(self, agent_id: str):
        try:
            with lifecycle_gate(self.repository.data_dir, agent_id):
                yield
        except StoreError as error:
            if error.code == "custom_page_jobs_active":
                raise ServiceError(
                    "Agent has an active run", status=409, code="agent_busy"
                ) from error
            raise

    def _snapshot_config(self, agent_id: str, profile: Path) -> bytes | None:
        path = profile / "config.yaml"
        if path.is_symlink():
            raise ServiceError("Unsafe profile config", status=409, code="invalid_profile")
        if not path.exists():
            return None
        if not path.is_file():
            raise ServiceError(
                "Profile config is invalid", status=409, code="invalid_profile_config"
            )
        content = path.read_bytes()
        self.repository.snapshot(agent_id, "config", "config", content)
        return content

    def _profile_generation(self, profile: Path, *, initialize: bool = False) -> str:
        state = self._state(profile)
        generation = state.get("profile_generation")
        if isinstance(generation, str) and re.fullmatch(r"[a-f0-9]{32}", generation):
            return generation
        if not initialize:
            raise ServiceError(
                "Agent profile was recreated after operation acceptance",
                status=409,
                code="profile_generation_conflict",
            )
        generation = uuid.uuid4().hex
        state["profile_generation"] = generation
        self._save(profile, state)
        return generation

    def _require_profile_generation(self, profile: Path, expected: Any) -> None:
        if not isinstance(expected, str) or self._profile_generation(profile) != expected:
            raise ServiceError(
                "Agent profile was recreated after operation acceptance",
                status=409,
                code="profile_generation_conflict",
            )

    def _recover_publication(self, agent_id: str, profile: Path) -> bool:
        try:
            intent = extension_recovery.publication_path(profile)
            if not intent.exists():
                return False
            with self._lifecycle(agent_id):
                return extension_recovery.recover_publication(
                    profile,
                    staging_root=self.repository.data_dir / "extension-staging",
                )
        except extension_recovery.ExtensionRecoveryError as error:
            raise ServiceError(
                "Plugin publication recovery is required",
                status=503,
                code="extension_recovery_required",
            ) from error

    def _recover_all_publications(self) -> None:
        candidates = []
        root_profile = self.repository.root_profile
        if root_profile is not None and root_profile.is_dir() and not root_profile.is_symlink():
            candidates.append(("big-brother", root_profile))
        profiles_root = self.repository.profiles_root
        if profiles_root.is_dir() and not profiles_root.is_symlink():
            for profile in profiles_root.iterdir():
                if profile.is_dir() and not profile.is_symlink():
                    candidates.append((profile.name, profile))
        for agent_id, profile in candidates:
            try:
                self._recover_publication(agent_id, profile)
                extension_recovery.discard_unjournaled_stages(profile)
            except (ServiceError, StoreError) as error:
                _LOGGER.warning(
                    "Plugin publication recovery deferred",
                    extra={
                        "agent_id": agent_id,
                        "error_code": getattr(error, "code", "recovery_failed"),
                    },
                )
        try:
            extension_recovery.discard_staging_root(self.repository.data_dir / "extension-staging")
        except extension_recovery.ExtensionRecoveryError:
            _LOGGER.warning(
                "Extension staging cleanup deferred",
                extra={"error_code": "extension_recovery_required"},
            )

    def capabilities(self) -> dict[str, Any]:
        """Report Runtime-owned capability facts for the Control-owned catalog."""
        self._require_feature()
        return {
            "engine_capabilities": {
                "mcp_profile_isolation": extension_engine.mcp_profile_isolation_supported()
            },
            "managed_provider_packages": {
                "schema_versions": [native_provider_packages.SCHEMA_VERSION]
            },
        }

    def _marketplaces_path(self) -> Path:
        root = self.repository.data_dir / "extensions"
        path = root / "marketplaces.json"
        if root.is_symlink() or path.is_symlink():
            raise ServiceError(
                "Marketplace storage is unsafe", status=503, code="marketplace_storage_invalid"
            )
        if path.exists() and not path.is_file():
            raise ServiceError(
                "Marketplace storage is unsafe", status=503, code="marketplace_storage_invalid"
            )
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or not root.is_dir():
            raise ServiceError(
                "Marketplace storage is unsafe", status=503, code="marketplace_storage_invalid"
            )
        return path

    def _read_marketplaces(self) -> list[dict[str, Any]]:
        path = self._marketplaces_path()
        if not path.exists():
            return []
        try:
            if not stat.S_ISREG(path.stat().st_mode) or path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("invalid marketplace store")
            value = json.loads(path.read_text(encoding="utf-8"))
            rows = value["marketplaces"]
            if not isinstance(rows, list):
                raise ValueError("invalid marketplaces")
            return rows
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ServiceError(
                "Marketplace storage is unavailable", status=503, code="marketplace_storage_invalid"
            ) from error

    def _write_marketplaces(self, rows: list[dict[str, Any]]) -> None:
        path = self._marketplaces_path()
        try:
            extension_policy.atomic_json(path, {"marketplaces": rows})
        except (OSError, ValueError) as error:
            raise ServiceError(
                "Marketplace storage is unavailable", status=503, code="marketplace_storage_invalid"
            ) from error

    @staticmethod
    def _marketplace_source(source: Any) -> tuple[str, str]:
        if not isinstance(source, str) or len(source) > 2048:
            raise ServiceError("Git source is invalid", status=422, code="invalid_git_source")
        raw = source.strip()
        ref = ""
        if "#" in raw:
            if raw.count("#") != 1:
                raise ServiceError("Git reference is invalid", status=422, code="invalid_git_ref")
            raw, ref = raw.rsplit("#", 1)
            if not ref or not _GIT_REF.fullmatch(ref):
                raise ServiceError("Git reference is invalid", status=422, code="invalid_git_ref")
        normalized, validated_ref, _ = ExtensionsService._validate_git_source(raw, ref)
        return normalized, validated_ref

    def _fetch_marketplace(self, source: str, ref: str) -> dict[str, Any]:
        root = self.repository.data_dir / "extension-staging"
        if root.is_symlink():
            raise ServiceError(
                "Extension staging is unsafe", status=503, code="extension_staging_invalid"
            )
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or not root.is_dir():
            raise ServiceError(
                "Extension staging is unsafe", status=503, code="extension_staging_invalid"
            )
        stage_parent = Path(tempfile.mkdtemp(prefix="marketplace-", dir=root))
        stage = stage_parent / "repo"
        try:
            # Shortcut: marketplace refresh is synchronous; clone_plugin has its own bounded timeout.
            # Only the manifest is read, so skip the per-plugin artifact limits (the
            # 32 MiB Git limit still applies). shortcut: repos above 32 MiB fail; use a
            # sparse checkout of the manifest if large marketplaces are needed.
            commit = extension_engine.clone_plugin(source, ref or None, stage, artifact=False)
            manifest = None
            for relative in _MARKETPLACE_MANIFESTS:
                candidate = stage / relative
                current = stage
                for part in relative.parts:
                    current = current / part
                    if current.is_symlink():
                        raise ServiceError(
                            "Marketplace manifest is unsafe",
                            status=422,
                            code="marketplace_manifest_invalid",
                        )
                if candidate.is_symlink():
                    raise ServiceError(
                        "Marketplace manifest is unsafe",
                        status=422,
                        code="marketplace_manifest_invalid",
                    )
                if candidate.is_file():
                    info = candidate.stat()
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                        raise ServiceError(
                            "Marketplace manifest is too large",
                            status=422,
                            code="marketplace_manifest_invalid",
                        )
                    try:
                        manifest = json.loads(candidate.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as error:
                        raise ServiceError(
                            "Marketplace manifest is invalid",
                            status=422,
                            code="marketplace_manifest_invalid",
                        ) from error
                    break
            if manifest is None:
                raise ServiceError(
                    "Marketplace manifest is missing",
                    status=422,
                    code="marketplace_manifest_missing",
                )
            if not isinstance(manifest, dict):
                raise ServiceError(
                    "Marketplace manifest is invalid",
                    status=422,
                    code="marketplace_manifest_invalid",
                )
            entries, skipped = self._parse_marketplace_entries(manifest, source, commit)
            name = manifest.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 80:
                name = (
                    urlsplit(source).path.rstrip("/").split("/")[-1].removesuffix(".git")
                    or "Marketplace"
                )
            return {
                "name": name.strip(),
                "source": source,
                "ref": ref or None,
                "commit": commit,
                "refreshed_at": int(time.time()),
                "entries": entries,
                "skipped": skipped,
            }
        finally:
            shutil.rmtree(stage_parent, ignore_errors=True)

    def _parse_marketplace_entries(self, manifest: dict[str, Any], source: str, commit: str):
        plugins = manifest.get("plugins", [])
        if not isinstance(plugins, list):
            plugins = []
        entries, skipped = [], []
        for item in plugins[:_MAX_MARKETPLACE_ENTRIES]:
            if not isinstance(item, dict):
                skipped.append({"name": "", "reason": "invalid_source"})
                continue
            name = item.get("name")
            if not isinstance(name, str) or not _PLUGIN_ID.fullmatch(name):
                skipped.append({"name": str(name or "")[:128], "reason": "invalid_name"})
                continue
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            plugin_root = metadata.get("pluginRoot")
            if plugin_root is not None and (
                not isinstance(plugin_root, str) or not plugin_root.startswith("./")
            ):
                skipped.append({"name": name, "reason": "invalid_source"})
                continue
            spec = item.get("source")
            try:
                if isinstance(spec, str) and spec.startswith("./"):
                    relative = "/".join(
                        filter(
                            None, [plugin_root.removeprefix("./") if plugin_root else "", spec[2:]]
                        )
                    )
                    path = "/".join(extension_engine.plugin_subdirectory(relative))
                    entry_source, entry_ref = source, commit
                elif isinstance(spec, dict) and spec.get("source") == "local":
                    local = spec.get("path")
                    if not isinstance(local, str) or not local.startswith("./"):
                        raise ValueError("invalid_source")
                    relative = "/".join(
                        filter(
                            None, [plugin_root.removeprefix("./") if plugin_root else "", local[2:]]
                        )
                    )
                    path = "/".join(extension_engine.plugin_subdirectory(relative))
                    entry_source, entry_ref = source, commit
                elif isinstance(spec, dict) and spec.get("source") == "github":
                    repo = spec.get("repo")
                    if not isinstance(repo, str):
                        raise ValueError("invalid_source")
                    entry_source, entry_ref, path = self._validate_git_source(
                        f"https://github.com/{repo}.git",
                        spec.get("sha") or spec.get("ref"),
                        spec.get("path"),
                    )
                elif isinstance(spec, dict) and spec.get("source") in {"url", "git-subdir"}:
                    if not isinstance(spec.get("url"), str):
                        raise ValueError("invalid_source")
                    if spec.get("source") == "git-subdir" and not isinstance(spec.get("path"), str):
                        raise ValueError("invalid_source")
                    entry_source, entry_ref, path = self._validate_git_source(
                        spec.get("url"),
                        spec.get("sha") or spec.get("ref"),
                        spec.get("path"),
                    )
                else:
                    raise ValueError("unsupported_source")
            except Exception as error:
                reason = (
                    str(error)
                    if str(error) in {"unsupported_source", "invalid_source"}
                    else "invalid_source"
                )
                skipped.append({"name": name, "reason": reason})
                continue
            description = item.get("description", "")
            version = item.get("version", "")
            entries.append(
                {
                    "name": name,
                    "description": description if isinstance(description, str) else "",
                    "version": version if isinstance(version, str) else "",
                    "source": entry_source,
                    "path": path or None,
                    "ref": entry_ref or None,
                }
            )
        for item in plugins[_MAX_MARKETPLACE_ENTRIES:]:
            raw_name = item.get("name") if isinstance(item, dict) else ""
            skipped.append(
                {
                    "name": str(raw_name)[:128] if isinstance(raw_name, str) else "",
                    "reason": "entry_limit",
                }
            )
        return entries, skipped

    def list_marketplaces(self, trusted: Any) -> dict[str, Any]:
        self._personal_identity(trusted)
        with _MARKETPLACE_LOCK:
            return {"marketplaces": self._read_marketplaces()}

    def add_marketplace(self, source: Any, trusted: Any) -> dict[str, Any]:
        self._personal_identity(trusted)
        normalized, ref = self._marketplace_source(source)
        identifier = hashlib.sha256(normalized.encode()).hexdigest()[:12]

        def check(rows: list[dict[str, Any]]) -> None:
            if any(row.get("source") == normalized for row in rows):
                raise ServiceError(
                    "Marketplace already exists", status=409, code="marketplace_exists"
                )
            if len(rows) >= 20:
                raise ServiceError(
                    "Marketplace limit reached", status=409, code="marketplace_limit"
                )

        with _MARKETPLACE_LOCK:
            check(self._read_marketplaces())
        # Clone outside the lock so a slow Git host never blocks list/delete.
        result = {"id": identifier, **self._fetch_marketplace(normalized, ref)}
        with _MARKETPLACE_LOCK:
            rows = self._read_marketplaces()
            check(rows)
            self._write_marketplaces([*rows, result])
        return result

    def refresh_marketplace(self, marketplace_id: str, trusted: Any) -> dict[str, Any]:
        self._personal_identity(trusted)
        with _MARKETPLACE_LOCK:
            row = next(
                (row for row in self._read_marketplaces() if row.get("id") == marketplace_id),
                None,
            )
        if row is None:
            raise ServiceError("Marketplace not found", status=404, code="not_found")
        result = {
            "id": marketplace_id,
            **self._fetch_marketplace(row["source"], row.get("ref") or ""),
        }
        with _MARKETPLACE_LOCK:
            rows = self._read_marketplaces()
            index = next(
                (i for i, item in enumerate(rows) if item.get("id") == marketplace_id), None
            )
            if index is None:  # Deleted while refreshing.
                raise ServiceError("Marketplace not found", status=404, code="not_found")
            rows[index] = result
            self._write_marketplaces(rows)
        return result

    def delete_marketplace(self, marketplace_id: str, trusted: Any) -> dict[str, bool]:
        self._personal_identity(trusted)
        with _MARKETPLACE_LOCK:
            rows = self._read_marketplaces()
            next_rows = [row for row in rows if row.get("id") != marketplace_id]
            if len(next_rows) == len(rows):
                raise ServiceError("Marketplace not found", status=404, code="not_found")
            self._write_marketplaces(next_rows)
        return {"deleted": True}

    def list_plugins(
        self,
        agent_id: str,
        trusted: Any,
        *,
        recover_publication: bool = True,
        read_only: bool = False,
    ) -> dict[str, Any]:
        profile, _owner = self._profile(
            agent_id,
            trusted,
            recover_publication=False if read_only else recover_publication,
            write_owner=not read_only,
        )
        state = self._state(profile)
        try:
            plugins = extension_engine.plugin_inventory(profile)
            mcp_status = extension_engine.mcp_status(profile)
        except (ImportError, AttributeError, RuntimeError) as error:
            raise ServiceError(
                "Extension runtime is unavailable", status=503, code="extension_engine_unavailable"
            ) from error
        records = state["plugins"]
        provider_connections = state.get("provider_connections") or {}
        result = []
        for item in plugins:
            plugin_id = str(item.get("id") or "")
            if not _PLUGIN_ID.fullmatch(plugin_id):
                continue
            record = records.get(plugin_id, {})
            artifact = profile / "plugins" / plugin_id
            try:
                digest = extension_policy.tree_digest(artifact) if artifact.is_dir() else ""
            except Exception:
                digest = ""
            required = extension_policy.trusted_required(profile, plugin_id)
            approval = record.get("approval") or {}
            scan = record.get("scan") or {"status": "NOT_SCANNED", "verdict": "unknown"}
            scanned_digest = str(record.get("artifact_digest") or scan.get("artifact_digest") or "")
            if required:
                scan = {
                    "status": "COMPLETED",
                    "verdict": "system",
                    "coverage": {"files_scanned": 0, "unsupported_files": []},
                    "findings": [],
                }
            elif digest and scanned_digest != digest:
                # A stored scan only describes the exact artifact digest it was
                # taken from; a changed artifact has no current scan.
                scan = {
                    "status": "STALE",
                    "verdict": "unknown",
                    "coverage": {"files_scanned": 0, "unsupported_files": []},
                    "findings": [],
                }
            plugin_row: dict[str, Any] = {
                "id": plugin_id,
                "kind": "native",
                "name": item.get("name", plugin_id),
                "version": item.get("version", ""),
                "source": item.get("source", "unknown"),
                "enabled": bool(item.get("enabled")),
                "hidden": bool(record.get("hidden", False)),
                "required": required,
                "system_managed": required,
                "artifact_digest": digest,
                "status": item.get("status", "enabled" if item.get("enabled") else "disabled"),
                "revision": int(record.get("revision", 1)),
                "provides_hooks": self._safe_names(item.get("provides_hooks")),
                "provides_skills": self._safe_names(item.get("provides_skills")),
                "format": str(item.get("format") or "native"),
                "commit": str(record.get("commit") or "")[:72],
                "pinned": bool(record.get("pinned")),
                "path": str(record.get("path") or "")[:512],
                "dropped_components": self._safe_names(item.get("dropped_components")),
                "mcp_servers": self._plugin_mcp_rows(
                    profile,
                    plugin_id,
                    item.get("mcp_servers"),
                    bool(item.get("enabled")),
                    record,
                ),
                "scan": self._public_scan(scan),
                "approval": {
                    "required": not required,
                    "approved": required
                    or (
                        bool(approval.get("approved")) and approval.get("artifact_digest") == digest
                    ),
                    "artifact_digest": digest if required else approval.get("artifact_digest"),
                },
                "native_package": self._public_native_package(record.get("native_package")),
            }
            bound = provider_connections.get(plugin_id)
            if isinstance(bound, dict) and isinstance(bound.get("connection_id"), str):
                prov_conn: dict[str, Any] = {"connection_id": bound["connection_id"]}
                if isinstance(bound.get("connection_revision"), int) and not isinstance(
                    bound.get("connection_revision"), bool
                ):
                    prov_conn["connection_revision"] = bound["connection_revision"]
                plugin_row["provider_connection"] = prov_conn
            result.append(plugin_row)
        config = self._read_profile_config(profile)
        _managed_path, _managed_cfg, managed_servers = self._read_managed_mcp_config(profile)
        mcp_rows = []
        by_id = {str(item.get("catalog_id")): item for item in mcp_status if isinstance(item, dict)}
        for catalog_id, record in state["mcp"].items():
            if not isinstance(record, dict) or record.get("state") == "removed":
                continue
            server_name = record.get("server_name", "")
            status = by_id.get(catalog_id, {})
            mcp_row: dict[str, Any] = {
                "catalog_id": catalog_id,
                "kind": "mcp",
                "server_name": server_name,
                "enabled": bool(status.get("enabled", False)),
                "auth_configured": bool(record.get("auth_configured", False)),
                "connected": bool(status.get("connected", False)),
                "status": status.get("status", "configured"),
                "revision": int(record.get("revision", 1)),
                "recipe_revision": int(record.get("recipe_revision", 0)),
                "connection_generation": int(status.get("connection_generation", 0)),
            }
            conn_id = record.get("connection_id")
            if not (isinstance(conn_id, str) and conn_id):
                cfg_name = extension_engine.catalog_server_name(catalog_id, record, managed_servers)
                cfg_entry = managed_servers.get(cfg_name)
                if isinstance(cfg_entry, Mapping):
                    conn_id = cfg_entry.get("xnobrain_connection_id")
            if isinstance(conn_id, str) and conn_id:
                mcp_row["connection_id"] = conn_id
            if isinstance(record.get("connection_revision"), int) and not isinstance(
                record.get("connection_revision"), bool
            ):
                mcp_row["connection_revision"] = record["connection_revision"]
            mcp_rows.append(mcp_row)
        custom_servers = extension_engine._custom_mcp_servers(profile, config, state)
        stored_custom_revs = state.get("custom_mcp_revisions") or {}
        custom_mcp_revisions = {
            name: int(stored_custom_revs.get(name, 1))
            for name in custom_servers
            if isinstance(name, str)
        }
        custom_mcp_rows = [
            {
                "name": name,
                "enabled": extension_engine._is_mcp_enabled(entry),
                "revision": custom_mcp_revisions[name],
                **self._safe_custom_binding_projection(entry, state, name),
            }
            for name, entry in custom_servers.items()
            if isinstance(name, str) and isinstance(entry, dict)
        ]
        return {
            "agent_id": agent_id,
            "plugins": result,
            "mcp_servers": mcp_rows,
            "custom_mcp_servers": custom_mcp_rows,
            "custom_mcp_revisions": custom_mcp_revisions,
            "mcp_detach_version": 2,
            "integration_ops_version": 3,
            "custom_mcp_binding_version": 1,
            "binding_cas_version": 1,
        }

    @staticmethod
    def _plugin_mcp_rows(
        profile: Path, plugin_id: str, servers: Any, enabled: bool, record: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Return a portable plugin's MCP servers with their chat status."""
        if not isinstance(servers, list):
            return []
        revision = str(record.get("commit") or "")
        state = extension_policy.load_state(profile)
        mappings = state.get("plugin_mcp") or {}
        rows = [
            {
                "name": str(item.get("name", ""))[:128],
                "host": str(item.get("host", ""))[:255],
                "auth_kind": item.get("auth_kind", "none"),
                "auth_header": item.get("auth_header"),
                "upstream_url": item.get("upstream_url", ""),
                "plugin_revision": revision,
                "connection_id": (
                    (mappings.get(f"{plugin_id}/{item.get('name')}") or {}).get("connection_id")
                    if (mappings.get(f"{plugin_id}/{item.get('name')}") or {}).get(
                        "plugin_revision"
                    )
                    == revision
                    else None
                ),
            }
            for item in servers
            if isinstance(item, dict) and item.get("name")
        ]
        status: dict[str, str] = {}
        engine_names: dict[str, str] = {}
        if enabled and rows:
            try:
                from hermes_cli.plugins import _portable_skill_namespace

                from ..integrations.managed_mcp import plugin_mcp_status

                namespace = _portable_skill_namespace(plugin_id)
                engine_names = {row["name"]: f"{namespace}__{row['name']}" for row in rows}
                status = plugin_mcp_status(profile, list(engine_names.values()))
            except Exception:
                status = {}
        for row in rows:
            mapped = row["connection_id"] is not None
            live = status.get(engine_names.get(row["name"], ""), "pending")
            if row["auth_kind"] == "none" and (mapped or live == "needs_sign_in"):
                # No secret header, yet it needs credentials: the server signs in with OAuth.
                row["auth_kind"] = "oauth"
            needs_auth = row["auth_kind"] != "none"
            row["chat_status"] = (
                "disabled"
                if not enabled
                else (
                    status.get(engine_names.get(row["name"], ""), "pending")
                    if mapped or not needs_auth
                    else "needs_sign_in"
                )
            )
        return rows

    @staticmethod
    def _parse_optional_positive_int(raw: Any, *, message: str, code: str) -> int | None:
        if raw is None:
            return None
        if type(raw) is not int or raw < 1:
            raise ServiceError(message, status=422, code=code)
        return raw

    @staticmethod
    def _binding_conflict() -> ServiceError:
        return ServiceError(
            "Integration binding changed", status=409, code="runtime_binding_conflict"
        )

    @classmethod
    def _binding_tuple(cls, connection_id: Any, revision: Any) -> tuple[str | None, int | None]:
        """Unreadable persisted pins must never count as an unbound target."""
        if connection_id is not None and (
            not isinstance(connection_id, str)
            or not extension_engine._valid_connection_id(connection_id)
        ):
            raise cls._binding_conflict()
        if revision is not None and (
            type(revision) is not int or revision < 1 or connection_id is None
        ):
            raise cls._binding_conflict()
        return connection_id, revision

    @classmethod
    def _check_binding_write(
        cls,
        current: tuple[str | None, int | None],
        connection_id: str | None,
        revision: int | None,
        *,
        expected_revision: int | None = None,
        expected_connection_id: str | None = None,
        expected_connection_revision: int | None = None,
    ) -> None:
        old_id, old_revision = current
        if revision is not None and not connection_id:
            raise ServiceError("Missing connection id", status=422, code="invalid_request")
        cls._check_expected_binding(
            "enable", expected_connection_id, expected_connection_revision, old_id, old_revision
        )
        if old_id == connection_id:
            if old_revision is not None and (revision is None or revision < old_revision):
                raise cls._binding_conflict()
        elif old_id is not None and (
            expected_revision is None
            or expected_revision <= 0
            or expected_connection_id != old_id
            or expected_connection_revision != old_revision
            or revision is None
        ):
            # A new identity starts its own counter. Require a resource CAS and
            # an explicit pin on the old identity instead of comparing counters.
            raise cls._binding_conflict()

    def set_provider_connection(self, agent_id, plugin_id, body, trusted):
        from uuid import UUID

        profile, _ = self._profile(agent_id, trusted)
        if not _PLUGIN_ID.fullmatch(str(plugin_id or "")):
            raise ServiceError("Unknown provider", status=422, code="invalid_provider")
        entry: dict[str, Any] | None = None
        with self._lifecycle(agent_id):
            state = self._state(profile)
            record = state["plugins"].get(plugin_id)
            if body is not None and plugin_id not in state["plugins"]:
                raise ServiceError("Install the plugin first", status=404, code="not_found")
            if self._installed_native_definition(profile, plugin_id, record) is None:
                raise ServiceError("Unknown provider", status=422, code="invalid_provider")
            mappings = state.setdefault("provider_connections", {})
            if not isinstance(mappings, dict):
                raise self._binding_conflict()
            previous = mappings.get(plugin_id)
            if body is None:
                if plugin_id in mappings:
                    mappings.pop(plugin_id, None)
                    if isinstance(record, dict):
                        record["revision"] = int(record.get("revision", 1)) + 1
                    state["revision"] = int(state.get("revision", 1)) + 1
                self._save(profile, state)
            else:
                conn_id = str(UUID(str(body["connection_id"])))
                conn_rev = self._parse_optional_positive_int(
                    body.get("connection_revision"),
                    message="Invalid connection revision",
                    code="invalid_connection_revision",
                )
                expected = body.get("expected_revision")
                if expected is not None:
                    self._check_expected_revision(expected, True, int(record.get("revision", 1)))
                self._check_binding_write(
                    self._current_target_binding(profile, state, "plugin", plugin_id),
                    conn_id,
                    conn_rev,
                    expected_revision=expected,
                    expected_connection_id=body.get("expected_connection_id"),
                    expected_connection_revision=body.get("expected_connection_revision"),
                )
                entry = {"connection_id": conn_id}
                if conn_rev is not None:
                    entry["connection_revision"] = conn_rev
                if previous != entry:
                    mappings[plugin_id] = entry
                    if isinstance(record, dict):
                        record["revision"] = int(record.get("revision", 1)) + 1
                    state["revision"] = int(state.get("revision", 1)) + 1
                    self._save(profile, state)
        self._set_mcp_grant(profile, trusted)
        result: dict[str, Any] = {
            "plugin_id": plugin_id,
            "configured": body is not None,
            "revision": int(record.get("revision", 1)) if isinstance(record, dict) else 0,
        }
        if entry is not None:
            result["connection_id"] = entry["connection_id"]
            if "connection_revision" in entry:
                result["connection_revision"] = entry["connection_revision"]
        return result

    def _installed_native_definition(
        self, profile: Path, plugin_id: str, record: Any
    ) -> dict[str, Any] | None:
        """Accept a Control-defined provider only from its installed package."""
        if not isinstance(record, dict):
            return None
        if self._public_native_package(record.get("native_package")) is None:
            return None
        try:
            definition = native_provider_packages.load_installed_definition(
                profile / "plugins" / plugin_id / "provider.json"
            )
        except native_provider_packages.NativePackageError:
            return None
        return definition if definition["id"] == plugin_id else None

    def set_plugin_mcp_connection(
        self, agent_id: str, plugin_id: str, server_name: str, body: dict[str, Any], trusted: Any
    ) -> dict[str, Any]:
        profile, _ = self._profile(agent_id, trusted)
        with self._lifecycle(agent_id):
            state = self._state(profile)
            record = state["plugins"].get(plugin_id)
            revision = str(record.get("commit") or "") if record else ""
            if not revision or body.get("plugin_revision") != revision:
                raise ServiceError(
                    "Plugin revision changed", status=409, code="plugin_revision_mismatch"
                )
            from hermes_cli.plugins import _portable_skill_namespace

            engine_name = f"{_portable_skill_namespace(plugin_id)}__{server_name}"
            if engine_name not in extension_engine.portable_plugin_mcp_names(profile, plugin_id):
                raise ServiceError("Plugin MCP server not found", status=404, code="not_found")
            mappings = state.setdefault("plugin_mcp", {})
            mappings[f"{plugin_id}/{server_name}"] = {
                "connection_id": body["connection_id"],
                "plugin_revision": revision,
            }
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "plugin_id": plugin_id,
            "server_name": server_name,
            "connection_id": body["connection_id"],
            "plugin_revision": revision,
        }

    def delete_plugin_mcp_connection(
        self, agent_id: str, plugin_id: str, server_name: str, trusted: Any
    ) -> dict[str, Any]:
        profile, _ = self._profile(agent_id, trusted)
        with self._lifecycle(agent_id):
            state = self._state(profile)
            state.setdefault("plugin_mcp", {}).pop(f"{plugin_id}/{server_name}", None)
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "plugin_id": plugin_id,
            "server_name": server_name,
            "deleted": True,
        }

    def reconnect_plugin_mcp(
        self, agent_id: str, trusted: Any, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Force a fresh proxy connection and report the safe catalog state.

        Control sends the catalog id it is reconnecting. The response contains
        only public status and the connection generation, which Control compares
        with its pre-reconnect read before it marks the agent ready.
        """
        profile, _ = self._profile(agent_id, trusted)
        self._set_mcp_grant(profile, trusted)
        catalog_id = ""
        conn_id: str | None = None
        conn_rev: int | None = None
        if isinstance(body, dict):
            catalog_id = str(body.get("catalog_id") or "").strip()
            raw_conn_id = body.get("connection_id")
            if raw_conn_id is not None and str(raw_conn_id).strip():
                try:
                    conn_id = str(uuid.UUID(str(raw_conn_id).strip()))
                except (TypeError, ValueError, AttributeError) as error:
                    raise ServiceError(
                        "Invalid connection id", status=422, code="invalid_request"
                    ) from error
            conn_rev = self._parse_optional_positive_int(
                body.get("connection_revision"),
                message="Invalid connection revision",
                code="invalid_request",
            )
        if conn_id is not None or conn_rev is not None:
            if not catalog_id or conn_id is None:
                raise ServiceError("Missing binding target", status=422, code="invalid_request")
            with self._lifecycle(agent_id):
                state = self._state(profile)
                record = state["mcp"].get(catalog_id)
                current = self._current_target_binding(profile, state, "catalog_mcp", catalog_id)
                if current[0] != conn_id or not record or not record.get("enabled"):
                    raise self._binding_conflict()
                self._check_binding_write(current, conn_id, conn_rev)
                if current[1] != conn_rev:
                    record["connection_id"] = conn_id
                    record["connection_revision"] = conn_rev
                    record["revision"] = int(record.get("revision", 1)) + 1
                    state["revision"] = int(state.get("revision", 1)) + 1
                    self._save(profile, state)
        from ..integrations.managed_mcp import reconnect_profile_mcp

        status = reconnect_profile_mcp(profile, catalog_id or None)
        from ..integrations.extension_engine import mcp_status

        servers = [
            {
                "catalog_id": str(row.get("catalog_id", "")),
                "server_name": str(row.get("server_name", "")),
                "connected": bool(row.get("connected", False)),
                "status": str(row.get("status", "")),
                "auth_configured": bool(row.get("auth_configured", False)),
                "revision": int(row.get("revision", 0)),
                "recipe_revision": int(row.get("recipe_revision", 0)),
                "connection_generation": int(row.get("connection_generation", 0)),
            }
            for row in mcp_status(profile)
        ]
        return {
            "agent_id": agent_id,
            "reconnected": status == "reconnected",
            "status": status,
            "catalog_servers": servers,
        }

    @staticmethod
    def _safe_names(values: Any) -> list[str]:
        if not isinstance(values, list):
            return []
        return [value[:128] for value in values if isinstance(value, str) and 0 < len(value) <= 128]

    @staticmethod
    def _public_scan(scan: dict[str, Any]) -> dict[str, Any]:
        coverage = scan.get("coverage") or {}
        if not isinstance(coverage, dict):
            complete = coverage == "complete_text"
            coverage = {
                "complete": complete,
                "files_scanned": int(scan.get("files_scanned", scan.get("files", 0))),
                "unsupported_files": scan.get(
                    "unsupported_files", [] if complete else ["unscanned_or_nontext"]
                ),
            }
        unsupported_files = [
            str(item) for item in coverage.get("unsupported_files", []) if isinstance(item, str)
        ]
        complete = bool(coverage.get("complete", not unsupported_files)) and not unsupported_files
        return {
            "status": scan.get("status", "BLOCKED"),
            "verdict": scan.get("verdict", "unknown"),
            "coverage": {
                "complete": complete,
                "files_scanned": int(coverage.get("files_scanned", 0)),
                "unsupported_files": unsupported_files,
            },
            "findings": [
                {
                    "severity": str(item.get("severity", "")),
                    "category": str(item.get("category", "")),
                    "file": str(item.get("file", "")),
                    "line": item.get("line"),
                    "description": str(item.get("description", item.get("message", ""))),
                }
                for item in scan.get("findings", [])
                if isinstance(item, dict)
            ],
        }

    @staticmethod
    def _public_native_package(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        revision = value.get("definition_revision")
        digest = value.get("package_sha256")
        if (
            value.get("schema_version") != native_provider_packages.SCHEMA_VERSION
            or isinstance(revision, bool)
            or not isinstance(revision, int)
            or not 1 <= revision <= 1_000_000
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            return None
        return {
            "schema_version": native_provider_packages.SCHEMA_VERSION,
            "definition_revision": revision,
            "package_sha256": digest,
        }

    def install_catalog(self, agent_id: str, body: dict[str, Any], trusted: Any) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        self._set_mcp_grant(profile, trusted)
        entry = self._catalog_entry(body, trusted, agent_id)
        with self._lifecycle(agent_id):
            return self._install_catalog_under_lifecycle(
                agent_id,
                profile,
                entry,
                body.get("fields", {}),
                body.get("connection_id"),
                connection_revision=body.get("connection_revision"),
                expected_revision=body.get("expected_revision"),
                expected_connection_id=body.get("expected_connection_id"),
                expected_connection_revision=body.get("expected_connection_revision"),
            )

    def _install_catalog_under_lifecycle(
        self,
        agent_id: str,
        profile: Path,
        entry: dict[str, Any],
        fields: Any,
        connection_id: Any,
        connection_revision: int | None = None,
        expected_revision: int | None = None,
        expected_connection_id: str | None = None,
        expected_connection_revision: int | None = None,
    ) -> dict[str, Any]:
        connection_revision = self._parse_optional_positive_int(
            connection_revision,
            message="Invalid connection revision",
            code="invalid_connection_revision",
        )
        server_config, endpoint_mode, auth_configured = self._catalog_server_config(
            entry, fields, connection_id
        )
        server_name = f"xnobrain-{entry['id']}"
        self._recover_mcp_mirror(profile)
        config_path = profile / "config.yaml"
        if config_path.is_symlink():
            raise ServiceError("Unsafe profile config", status=409, code="invalid_profile")
        try:
            config = (
                yaml.safe_load(config_path.read_text(encoding="utf-8"))
                if config_path.is_file()
                else {}
            )
        except (OSError, yaml.YAMLError) as error:
            raise ServiceError(
                "Profile config is invalid", status=409, code="invalid_profile_config"
            ) from error
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise ServiceError(
                "Profile config is invalid", status=409, code="invalid_profile_config"
            )
        servers = config.get(extension_policy.MANAGED_MCP_KEY) or {}
        if not isinstance(servers, dict):
            raise ServiceError("MCP config is invalid", status=409, code="invalid_mcp_config")
        prior = servers.get(server_name)
        state = self._state(profile)
        prior_record = state["mcp"].get(entry["id"])
        if prior_record is not None and not isinstance(prior_record, dict):
            raise self._binding_conflict()
        old = prior_record or {}
        exists = prior_record is not None and old.get("state") != "removed"
        before_revision = int(old.get("revision", 1)) if exists else int(old.get("revision", 0))
        if expected_revision is not None:
            self._check_expected_revision(expected_revision, exists, before_revision)
        self._check_binding_write(
            self._current_target_binding(profile, state, "catalog_mcp", entry["id"]),
            connection_id,
            connection_revision,
            expected_revision=expected_revision,
            expected_connection_id=expected_connection_id,
            expected_connection_revision=expected_connection_revision,
        )
        resolved_prior = (
            extension_engine.catalog_server_name(entry["id"], prior_record, servers)
            if prior_record
            else None
        )
        if prior and prior_record:
            if resolved_prior != server_name:
                raise ServiceError(
                    "Server name is already in use", status=409, code="mcp_server_conflict"
                )
        elif prior:
            raise ServiceError(
                "Server name is already in use", status=409, code="mcp_server_conflict"
            )
        mcp_record: dict[str, Any] = {
            "server_name": server_name,
            "config_digest": self._mcp_config_digest(server_config),
            "state": "enabled",
            "enabled": True,
            "auth_configured": auth_configured,
            "endpoint_mode": endpoint_mode,
            "recipe_revision": entry["recipe_revision"],
            "revision": before_revision + 1,
        }
        if isinstance(connection_id, str) and connection_id.strip():
            mcp_record["connection_id"] = connection_id.strip()
        if connection_revision is not None:
            mcp_record["connection_revision"] = int(connection_revision)
        if (
            exists
            and prior == server_config
            and all(old.get(key) == value for key, value in mcp_record.items() if key != "revision")
        ):
            return {
                "agent_id": agent_id,
                "catalog_id": entry["id"],
                "configured": True,
                "revision": before_revision,
                "server_name": server_name,
                "enabled": True,
                "auth_configured": auth_configured,
            }
        self._snapshot_config(agent_id, profile)
        self._profile_generation(profile, initialize=True)
        state = self._state(profile)
        state["mcp"][entry["id"]] = mcp_record
        marker = extension_policy.state_root(profile) / "mcp-recovery.json"
        extension_policy.atomic_json(
            marker,
            {
                "catalog_id": entry["id"],
                "server_name": server_name,
                "config_digest": self._mcp_config_digest(server_config),
                "record": state["mcp"][entry["id"]],
                "before_revision": before_revision,
                "before_connection_id": old.get("connection_id"),
                "before_connection_revision": old.get("connection_revision"),
            },
        )

        def _mutate(current: dict[str, Any]) -> None:
            current_servers = current.get(extension_policy.MANAGED_MCP_KEY) or {}
            if not isinstance(current_servers, dict):
                current_servers = {}
            if prior_record and resolved_prior and resolved_prior != server_name:
                current_servers.pop(resolved_prior, None)
            current_servers[server_name] = copy.deepcopy(server_config)
            current[extension_policy.MANAGED_MCP_KEY] = current_servers

        extension_policy.update_config(profile, _mutate, preserve_mcp=False, normalize_router=True)
        state["revision"] = int(state.get("revision", 1)) + 1
        self._save(profile, state)
        marker.unlink(missing_ok=True)
        return {
            "agent_id": agent_id,
            "catalog_id": entry["id"],
            "configured": True,
            "revision": state["mcp"][entry["id"]]["revision"],
            "server_name": server_name,
            "enabled": True,
            "auth_configured": auth_configured,
        }

    def _catalog_entry(self, body: dict[str, Any], trusted: Any, agent_id: str) -> dict[str, Any]:
        self._personal_identity(trusted, agent_id)
        entry = getattr(trusted, "catalog_recipe", None)
        if not isinstance(entry, dict) or not entry:
            raise ServiceError(
                "Catalog recipe is unavailable",
                status=403,
                code="catalog_recipe_unavailable",
            )
        if entry.get("id") != body.get("catalog_id"):
            raise ServiceError(
                "Catalog recipe does not match the request",
                status=422,
                code="invalid_catalog_recipe",
            )
        if body["recipe_revision"] != entry.get("recipe_revision"):
            raise ServiceError(
                "Catalog recipe changed; refresh and retry",
                status=409,
                code="recipe_revision_conflict",
            )
        if entry.get("installability") != "installable":
            raise ServiceError(
                "Catalog entry is not installable", status=422, code="catalog_entry_unsupported"
            )
        if not extension_engine.mcp_profile_isolation_supported():
            raise ServiceError(
                "MCP profile isolation is unavailable in this Runtime",
                status=503,
                code="plugins_unavailable",
            )
        mcp = entry.get("mcp")
        if not isinstance(mcp, dict) or mcp.get("transport") != "http":
            raise ServiceError(
                "Only remote HTTP integrations are supported",
                status=422,
                code="unsupported_transport",
            )
        return entry

    @staticmethod
    def _read_profile_config(profile: Path) -> dict[str, Any]:
        path = profile / "config.yaml"
        if path.is_symlink():
            raise ServiceError("Unsafe profile config", status=409, code="invalid_profile")
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, yaml.YAMLError) as error:
            raise ServiceError(
                "Profile config is invalid", status=409, code="invalid_profile_config"
            ) from error
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise ServiceError(
                "Profile config is invalid", status=409, code="invalid_profile_config"
            )
        return config

    def _catalog_server_config(
        self, entry: dict[str, Any], fields: dict[str, str], connection_id: str | None = None
    ):
        mcp = entry.get("mcp", {})
        auth = mcp.get("auth", {})
        expected = set()
        url = mcp.get("url", "")
        if auth.get("kind") in {"api_key", "oauth"}:
            if fields or not connection_id:
                raise ServiceError(
                    "Catalog fields do not match this recipe",
                    status=422,
                    code="invalid_catalog_fields",
                )
            try:
                parsed_id = uuid.UUID(connection_id)
            except (TypeError, ValueError, AttributeError) as error:
                raise ServiceError(
                    "Catalog connection ID is invalid", status=422, code="invalid_catalog_fields"
                ) from error
            if str(parsed_id) != connection_id:
                raise ServiceError(
                    "Catalog connection ID is invalid", status=422, code="invalid_catalog_fields"
                )
            control_url = os.environ.get("RUNTIME_CONTROL_URL", "").rstrip("/")
            if not control_url:
                raise ServiceError(
                    "Control MCP proxy is unavailable", status=503, code="mcp_unavailable"
                )
            url = f"{control_url}/xnobrain/api/control/internal/v1/mcp/{connection_id}"
            return (
                {"url": url, "xnobrain_connection_id": connection_id},
                str(mcp.get("endpoint_mode", "static")),
                True,
            )
        if auth.get("kind") == "platform":
            # XNO-hosted: Control authorizes by grant and injects its own token.
            if fields or connection_id or mcp.get("endpoint_mode") != "platform":
                raise ServiceError(
                    "Catalog fields do not match this recipe",
                    status=422,
                    code="invalid_catalog_fields",
                )
            try:
                server = control_mcp.platform_server(str(entry.get("id", "")))
            except ValueError as error:
                raise ServiceError(
                    "Control MCP proxy is unavailable", status=503, code="mcp_unavailable"
                ) from error
            return (server, "platform", True)
        if mcp.get("endpoint_mode") == "user_configured":
            expected.add("endpoint_url")
            url = fields.get("endpoint_url", "")
        if set(fields) != expected:
            raise ServiceError(
                "Catalog fields do not match this recipe", status=422, code="invalid_catalog_fields"
            )
        self._validate_catalog_endpoint(str(url), str(mcp.get("url_policy", "")))
        result: dict[str, Any] = {"url": url, "xnobrain_catalog_id": entry["id"]}
        if auth.get("kind") != "none":
            raise ServiceError(
                "Catalog authentication is unsupported", status=422, code="unsupported_auth"
            )
        return (
            result,
            str(mcp.get("endpoint_mode", "static")),
            False,
        )

    @staticmethod
    def _validate_catalog_endpoint(url: str, policy: str) -> None:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ServiceError(
                "MCP endpoint must be public HTTPS", status=422, code="unsafe_endpoint"
            )
        if parsed.port not in (None, 443):
            raise ServiceError(
                "MCP endpoint port is not allowed", status=422, code="unsafe_endpoint"
            )
        host = parsed.hostname.rstrip(".").lower()
        if policy == "https_only_public_composio_host" and not (
            host == "composio.dev" or host.endswith(".composio.dev")
        ):
            raise ServiceError(
                "Composio endpoint host is not allowed", status=422, code="unsafe_endpoint"
            )
        if policy not in {"", "https_only_public_composio_host"}:
            raise ServiceError(
                "Catalog URL policy is unsupported", status=422, code="unsafe_endpoint"
            )
        try:
            addresses = (
                {ipaddress.ip_address(host)}
                if _is_ip(host)
                else {
                    ipaddress.ip_address(item[4][0])
                    for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
                }
            )
        except (OSError, ValueError) as error:
            raise ServiceError(
                "MCP endpoint could not be resolved", status=422, code="unsafe_endpoint"
            ) from error
        if not addresses or any(not address.is_global for address in addresses):
            raise ServiceError(
                "MCP endpoint must resolve to public addresses", status=422, code="unsafe_endpoint"
            )

    @staticmethod
    def _is_catalog_owned(config: Any, catalog_id: str) -> bool:
        return isinstance(config, dict) and config.get("xnobrain_catalog_id") == catalog_id

    def _recover_mcp_mirror(self, profile: Path) -> None:
        marker = profile / ".xnobrain" / "extensions" / "mcp-recovery.json"
        if not marker.exists():
            return
        path = profile / "config.yaml"
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, yaml.YAMLError) as error:
            raise ServiceError(
                "MCP recovery is unavailable", status=503, code="mcp_recovery_failed"
            ) from error
        servers = (
            config.get(extension_policy.MANAGED_MCP_KEY, {}) if isinstance(config, dict) else {}
        )
        try:
            intent = json.loads(marker.read_text())
            catalog_id = intent["catalog_id"]
            server_name = intent["server_name"]
            record = intent["record"]
            expected = intent["config_digest"]
            if (
                not isinstance(servers, dict)
                or not isinstance(catalog_id, str)
                or not _PLUGIN_ID.fullmatch(catalog_id)
                or server_name != f"xnobrain-{catalog_id}"
                or not isinstance(record, dict)
                or record.get("server_name") != server_name
            ):
                raise ValueError("invalid recovery intent")
            actual = (
                self._mcp_config_digest(servers[server_name]) if server_name in servers else None
            )
            state = self._state(profile)
            existing_record = state["mcp"].get(catalog_id)
            previous = existing_record or {}
            if not isinstance(previous, dict):
                raise ValueError("unreadable previous binding")
            previous_exists = existing_record is not None and previous.get("state") != "removed"
            previous_rev = (
                int(previous.get("revision", 1))
                if previous_exists
                else int(previous.get("revision", 0))
            )
            if record == previous or record.get("revision", 0) <= previous_rev:
                # A crash after the state write or a superseded marker must never
                # repeat an effect or replace a newer binding with an older one.
                marker.unlink(missing_ok=True)
                return
            if "before_revision" in intent and (
                intent["before_revision"] != previous_rev
                or intent.get("before_connection_id") != previous.get("connection_id")
                or intent.get("before_connection_revision") != previous.get("connection_revision")
            ):
                raise ValueError("stale recovery intent")
            if record.get("state") == "removed" or (
                previous.get("state") == "removed" and "before_revision" not in intent
            ):
                # Tombstone: a removed catalog integration must never be revived.
                if server_name in servers:

                    def _drop_removed(current: dict[str, Any]) -> None:
                        managed = current.get(extension_policy.MANAGED_MCP_KEY)
                        if isinstance(managed, dict):
                            managed.pop(server_name, None)

                    extension_policy.update_config(
                        profile, _drop_removed, preserve_mcp=False, normalize_router=False
                    )
                tombstone = dict(record)
                tombstone["state"] = "removed"
                tombstone["enabled"] = False
                state["mcp"][catalog_id] = tombstone
                state["revision"] = int(state.get("revision", 1)) + 1
                self._save(profile, state)
            elif actual == expected:
                target_id, target_rev = self._binding_tuple(
                    record.get("connection_id"), record.get("connection_revision")
                )
                if actual is not None:
                    server = servers[server_name]
                    if (
                        not isinstance(server, Mapping)
                        or server.get("xnobrain_connection_id") != target_id
                    ):
                        raise ValueError("inconsistent recovery binding")
                self._check_binding_write(
                    self._binding_tuple(
                        previous.get("connection_id"), previous.get("connection_revision")
                    ),
                    target_id,
                    target_rev,
                    expected_revision=intent.get("before_revision"),
                    expected_connection_id=intent.get("before_connection_id"),
                    expected_connection_revision=intent.get("before_connection_revision"),
                )
                state["mcp"][catalog_id] = record
                state["revision"] = int(state.get("revision", 1)) + 1
                self._save(profile, state)
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ServiceError(
                "MCP recovery is unavailable", status=503, code="mcp_recovery_failed"
            ) from error
        marker.unlink(missing_ok=True)

    @staticmethod
    def _mcp_config_digest(config: Any) -> str:
        return hashlib.sha256(
            json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def disconnect_catalog(
        self,
        agent_id: str,
        catalog_id: str,
        trusted: Any,
        *,
        remove: bool = False,
        kind: str | None = None,
    ) -> dict[str, Any]:
        if kind is not None and kind not in {"mcp", "native"}:
            raise ServiceError("Invalid catalog kind", status=422, code="invalid_catalog_kind")
        profile, _owner = self._profile(agent_id, trusted)
        with self._lifecycle(agent_id):
            resolved_kind = self._detach_catalog(
                agent_id, profile, catalog_id, remove=remove, kind=kind, trusted=trusted
            )
        return {
            "agent_id": agent_id,
            "catalog_id": catalog_id,
            "kind": resolved_kind,
            "enabled": False,
            "removed": remove,
        }

    def _read_managed_mcp_config(
        self, profile: Path
    ) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        self._recover_mcp_mirror(profile)
        config_path = profile / "config.yaml"
        if config_path.is_symlink():
            raise ServiceError("Unsafe profile config", status=409, code="invalid_profile")
        config = (
            yaml.safe_load(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
        )
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise ServiceError(
                "Profile config is invalid", status=409, code="invalid_profile_config"
            )
        servers = config.get(extension_policy.MANAGED_MCP_KEY) or {}
        if not isinstance(servers, dict):
            raise ServiceError("MCP config is invalid", status=409, code="invalid_mcp_config")
        return config_path, config, servers

    @staticmethod
    def _is_owned_catalog_entry(catalog_id: str, entry: Any, trusted: Any = None) -> bool:
        if not isinstance(entry, dict):
            return False
        if "command" in entry or any(
            key in entry and entry[key] != catalog_id
            for key in ("xnobrain_catalog_id", "xnobrain_platform_id")
        ):
            return False
        if "xnobrain_catalog_id" in entry or "xnobrain_platform_id" in entry:
            return True
        connection_id = entry.get("xnobrain_connection_id")
        if isinstance(connection_id, str) and connection_id.strip():
            return extension_engine._valid_connection_id(connection_id) and str(
                entry.get("url", "")
            ).endswith(f"/xnobrain/api/control/internal/v1/mcp/{connection_id}")
        recipe = getattr(trusted, "catalog_recipe", None)
        if isinstance(recipe, dict) and recipe.get("id") == catalog_id:
            mcp = recipe.get("mcp")
            recipe_url = mcp.get("url") if isinstance(mcp, dict) else None
            if isinstance(recipe_url, str) and recipe_url and entry == {"url": recipe_url}:
                return True
        return False

    def _detach_orphan_mcp_entry(
        self, agent_id: str, profile: Path, catalog_id: str, *, trusted: Any = None
    ) -> None:
        """Remove an orphaned managed MCP config entry only when catalog ownership is proven."""
        config_path, config, servers = self._read_managed_mcp_config(profile)
        server_name = extension_engine.catalog_server_name(catalog_id, None, servers)
        if server_name not in servers:
            return
        if not self._is_owned_catalog_entry(catalog_id, servers.get(server_name), trusted):
            raise ServiceError(
                "Managed MCP server ownership cannot be verified",
                status=409,
                code="mcp_ownership_unknown",
            )
        self._snapshot_config(agent_id, profile)

        def _drop_orphan(current: dict[str, Any]) -> None:
            managed = current.get(extension_policy.MANAGED_MCP_KEY)
            if isinstance(managed, dict):
                managed.pop(server_name, None)
                current[extension_policy.MANAGED_MCP_KEY] = managed

        extension_policy.update_config(
            profile, _drop_orphan, preserve_mcp=False, normalize_router=False
        )
        extension_engine.mcp_disconnect(profile, server_name)

    def _detach_catalog(
        self,
        agent_id: str,
        profile: Path,
        catalog_id: str,
        *,
        remove: bool,
        kind: str | None = None,
        trusted: Any = None,
    ) -> str:
        """Stop a catalog connection; ``remove`` also forgets its record.

        Returns the catalog entry kind (``mcp`` or ``native``) so Control can
        route the remaining lifecycle calls. The caller holds the agent
        lifecycle lock.
        """
        if kind == "native":
            self._detach_native_entry(agent_id, profile, catalog_id, remove=remove)
            return "native"
        state = self._state(profile)
        record = state["mcp"].get(catalog_id)
        if not record:
            if kind == "mcp":
                self._detach_orphan_mcp_entry(agent_id, profile, catalog_id, trusted=trusted)
                return "mcp"
            self._detach_native_entry(agent_id, profile, catalog_id, remove=remove)
            return "native"
        config_path, config, servers = self._read_managed_mcp_config(profile)
        server_name = extension_engine.catalog_server_name(catalog_id, record, servers)
        connected = server_name in servers
        if connected and kind == "mcp":
            current = servers[server_name]
            if not isinstance(current, dict) or any(
                key in current and current[key] != catalog_id
                for key in ("xnobrain_catalog_id", "xnobrain_platform_id")
            ):
                raise ServiceError(
                    "Managed MCP server ownership cannot be verified",
                    status=409,
                    code="mcp_ownership_unknown",
                )
        if (
            not connected
            and not remove
            and kind == "mcp"
            and (record.get("state") in {"disabled", "removed"} or not record.get("enabled", True))
        ):
            return "mcp"
        if not connected and not remove and kind != "mcp":
            raise ServiceError(
                "Catalog integration is not configured", status=404, code="not_found"
            )
        self._snapshot_config(agent_id, profile)
        if connected:
            marker = extension_policy.state_root(profile) / "mcp-recovery.json"
            record["server_name"] = server_name
            record["state"] = "removed" if remove else "disabled"
            record["enabled"] = False
            record["revision"] = int(record.get("revision", 1)) + 1
            extension_policy.atomic_json(
                marker,
                {
                    "catalog_id": catalog_id,
                    "server_name": server_name,
                    "config_digest": None,
                    "record": record,
                },
            )

            def _drop_connected(current: dict[str, Any]) -> None:
                managed = current.get(extension_policy.MANAGED_MCP_KEY)
                if isinstance(managed, dict):
                    managed.pop(server_name, None)
                    current[extension_policy.MANAGED_MCP_KEY] = managed

            extension_policy.update_config(
                profile, _drop_connected, preserve_mcp=False, normalize_router=False
            )
        if remove:
            tombstone = {
                "server_name": server_name,
                "state": "removed",
                "enabled": False,
                "auth_configured": False,
                "endpoint_mode": record.get("endpoint_mode", "static"),
                "recipe_revision": int(record.get("recipe_revision", 0)),
                "revision": int(record.get("revision", 1)) + (0 if connected else 1),
            }
            state["mcp"][catalog_id] = tombstone
        elif not connected:
            record["state"] = "disabled"
            record["enabled"] = False
            record["revision"] = int(record.get("revision", 1)) + 1
        state["revision"] = int(state.get("revision", 1)) + 1
        self._save(profile, state)
        if connected:
            marker.unlink(missing_ok=True)
            extension_engine.mcp_disconnect(profile, server_name)
        return "mcp"

    def _detach_native_entry(
        self, agent_id: str, profile: Path, plugin_id: str, *, remove: bool
    ) -> None:
        """Stop or remove a native plugin entry that has no managed MCP record.

        A native catalog entry is an installed plugin artifact. Returning a
        bare 404 here let Control report a disconnect while the plugin stayed
        enabled and kept running in the next turn.
        """
        artifact = profile / "plugins" / plugin_id
        record = self._state(profile)["plugins"].get(plugin_id)
        installed = artifact.is_dir() and not artifact.is_symlink()
        if not installed and not record:
            raise ServiceError(
                "Catalog integration is not configured", status=404, code="not_found"
            )
        if plugin_id in extension_policy.REQUIRED_PLUGINS:
            raise ServiceError(
                "Required system plugin cannot be removed",
                status=409,
                code="required_plugin",
            )
        if remove:
            self._remove_plugin(agent_id, profile, plugin_id)
            return
        if not self._plugin_enabled(profile, plugin_id):
            return
        self._snapshot_config(agent_id, profile)
        try:
            extension_engine.plugin_set_enabled(profile, plugin_id, False)
            self._sync_plugin_mcp_shadows(profile)
        except (ImportError, AttributeError, RuntimeError, ValueError) as error:
            raise ServiceError(
                "Plugin lifecycle is unavailable",
                status=503,
                code="extension_engine_unavailable",
            ) from error
        if self._plugin_enabled(profile, plugin_id):
            raise ServiceError(
                "Plugin is still enabled after disconnect",
                status=409,
                code="plugin_still_enabled",
            )
        state = self._state(profile)
        plugin_record = state["plugins"].setdefault(plugin_id, {})
        plugin_record["revision"] = int(plugin_record.get("revision", 0)) + 1
        state["revision"] = int(state.get("revision", 1)) + 1
        self._save(profile, state)

    def _plugin_enabled(self, profile: Path, plugin_id: str) -> bool:
        settings = self._read_profile_config(profile).get("plugins") or {}
        if not isinstance(settings, dict):
            return False
        enabled = settings.get("enabled") or []
        disabled = settings.get("disabled") or []
        return plugin_id in enabled and plugin_id not in disabled

    def _remove_plugin(self, agent_id: str, profile: Path, plugin_id: str) -> None:
        """Remove an installed plugin artifact and its profile records."""
        self._snapshot_config(agent_id, profile)
        extension_engine.plugin_remove(profile, plugin_id)
        self._sync_plugin_mcp_shadows(profile)
        state = self._state(profile)
        state["plugins"].pop(plugin_id, None)
        state.setdefault("provider_connections", {}).pop(plugin_id, None)
        state["plugin_mcp"] = {
            key: value
            for key, value in (state.get("plugin_mcp") or {}).items()
            if not key.startswith(f"{plugin_id}/")
        }
        state["revision"] = int(state.get("revision", 1)) + 1
        self._save(profile, state)

    def set_plugin_visibility(
        self, agent_id: str, plugin_id: str, body: dict[str, Any], trusted: Any
    ) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        if not _PLUGIN_ID.fullmatch(plugin_id):
            raise ServiceError("Plugin id is invalid", status=422, code="invalid_plugin_id")
        with self._lifecycle(agent_id):
            state = self._state(profile)
            record = state["plugins"].get(plugin_id)
            if record is None:
                if not (profile / "plugins" / plugin_id).is_dir():
                    raise ServiceError("Plugin not found", status=404, code="plugin_not_found")
                record = {"revision": 1}
                state["plugins"][plugin_id] = record
            self._require_revision(record, body["expected_revision"])
            record["hidden"] = bool(body["hidden"])
            record["revision"] = int(record.get("revision", 1)) + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "plugin_id": plugin_id,
            "hidden": record["hidden"],
            "revision": record["revision"],
        }

    def approve_plugin(
        self, agent_id: str, plugin_id: str, body: dict[str, Any], trusted: Any
    ) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        if not _PLUGIN_ID.fullmatch(plugin_id):
            raise ServiceError("Plugin id is invalid", status=422, code="invalid_plugin_id")
        with self._lifecycle(agent_id):
            if (
                plugin_id in extension_policy.REQUIRED_PLUGINS
                and not extension_policy.trusted_required(profile, plugin_id)
            ):
                raise ServiceError(
                    "Required system plugin does not match its packaged source",
                    status=409,
                    code="required_plugin_invalid",
                )
            artifact = profile / "plugins" / plugin_id
            extension_policy.normalize_plugin_bytecode(artifact)
            digest = extension_policy.tree_digest(artifact)
            if digest != body["artifact_digest"]:
                raise ServiceError(
                    f"Plugin '{plugin_id}' changed since scan",
                    status=409,
                    code="plugin_scan_stale",
                )
            state = self._state(profile)
            record = state["plugins"].get(plugin_id)
            if not record:
                raise ServiceError(
                    "Plugin scan is required", status=409, code="plugin_scan_required"
                )
            self._require_revision(record, body["expected_revision"])
            scan = record.get("scan") or {}
            scanned_digest = str(record.get("artifact_digest") or scan.get("artifact_digest") or "")
            if scanned_digest != digest:
                # Approval binds the exact artifact that was scanned. A changed
                # artifact needs a fresh scan before it can be approved.
                raise ServiceError(
                    f"Plugin '{plugin_id}' changed since scan",
                    status=409,
                    code="plugin_scan_stale",
                )
            if scan.get("status") != "COMPLETED" or scan.get("verdict") == "dangerous":
                raise ServiceError(
                    "Plugin has no approvable complete scan",
                    status=409,
                    code="plugin_scan_required",
                )
            record["approval"] = {"approved": bool(body["approved"]), "artifact_digest": digest}
            record["revision"] = int(record.get("revision", 1)) + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "plugin_id": plugin_id,
            "approved": bool(body["approved"]),
            "artifact_digest": digest,
            "revision": record["revision"],
        }

    def set_plugin_enabled(
        self, agent_id: str, plugin_id: str, enabled: bool, trusted: Any
    ) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        if not _PLUGIN_ID.fullmatch(plugin_id):
            raise ServiceError("Plugin id is invalid", status=422, code="invalid_plugin_id")
        with self._lifecycle(agent_id):
            return self._set_plugin_enabled_under_lifecycle(agent_id, profile, plugin_id, enabled)

    def _set_plugin_enabled_under_lifecycle(
        self, agent_id: str, profile: Path, plugin_id: str, enabled: bool
    ) -> dict[str, Any]:
        artifact = profile / "plugins" / plugin_id
        if not artifact.is_dir() or artifact.is_symlink():
            raise ServiceError("Plugin not found", status=404, code="plugin_not_found")
        if enabled:
            extension_policy.validate_profile_extensions(profile)
            state = self._state(profile)
            record = state["plugins"].get(plugin_id, {})
            artifact = profile / "plugins" / plugin_id
            extension_policy.normalize_plugin_bytecode(artifact)
            digest = extension_policy.tree_digest(artifact)
            scan = record.get("scan") or {}
            approval = record.get("approval") or {}
            required = extension_policy.trusted_required(profile, plugin_id)
            if not required and (
                scan.get("status") != "COMPLETED"
                or scan.get("verdict") == "dangerous"
                or approval.get("approved") is not True
                or approval.get("artifact_digest") != digest
            ):
                raise ServiceError(
                    "Plugin requires a complete scan and approval",
                    status=409,
                    code="plugin_approval_required",
                )

        elif extension_policy.trusted_required(profile, plugin_id):
            raise ServiceError(
                "Required system plugin cannot be disabled", status=409, code="required_plugin"
            )
        elif plugin_id in extension_policy.REQUIRED_PLUGINS:
            raise ServiceError(
                "Required system plugin does not match its packaged source",
                status=409,
                code="required_plugin_invalid",
            )
        was_enabled = self._plugin_enabled(profile, plugin_id)
        self._snapshot_config(agent_id, profile)
        try:
            result = extension_engine.plugin_set_enabled(profile, plugin_id, enabled)
            self._sync_plugin_mcp_shadows(profile)
        except (ImportError, AttributeError, RuntimeError, ValueError) as error:
            raise ServiceError(
                "Plugin lifecycle is unavailable",
                status=503,
                code="extension_engine_unavailable",
            ) from error
        if was_enabled != enabled:
            state = self._state(profile)
            record = state["plugins"].setdefault(plugin_id, {})
            record["revision"] = int(record.get("revision", 0)) + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
        return {"agent_id": agent_id, "plugin_id": plugin_id, "enabled": enabled, "result": result}

    def _sync_plugin_mcp_shadows(self, profile: Path) -> None:
        config = self._plugin_mcp_shadows(profile)
        if config is not None:
            extension_policy.update_config(
                profile, lambda _current: config, preserve_mcp=False, normalize_router=False
            )

    def _plugin_mcp_shadows(self, profile: Path) -> dict[str, Any] | None:
        """Return the config with one-shot plugin MCP shadows, or None if unchanged."""
        config = self._read_profile_config(profile)
        servers = config.get("mcp_servers") or {}
        if not isinstance(servers, dict):
            raise ServiceError("MCP config is invalid", status=409, code="invalid_mcp_config")
        original = json.dumps(config, sort_keys=True, separators=(",", ":"))
        servers = dict(servers)
        for name, server in list(servers.items()):
            if isinstance(server, dict) and server.get("xnobrain_plugin_shadow"):
                servers.pop(name, None)
        plugin_root = profile / "plugins"
        if plugin_root.is_dir():
            for plugin in plugin_root.iterdir():
                if not plugin.is_dir() or plugin.is_symlink():
                    continue
                try:
                    names = extension_engine.portable_plugin_mcp_names(profile, plugin.name)
                except Exception:  # noqa: BLE001 - an unreadable package is not loadable by the engine either
                    continue
                for name in names:
                    if name not in servers:
                        servers[name] = {"enabled": False, "xnobrain_plugin_shadow": True}
        if servers:
            config["mcp_servers"] = servers
        else:
            config.pop("mcp_servers", None)
        if json.dumps(config, sort_keys=True, separators=(",", ":")) == original:
            return None
        return config

    def list_toolsets(
        self, agent_id: str, trusted: Any, *, read_only: bool = False
    ) -> dict[str, Any]:
        profile, _owner = self._profile(
            agent_id,
            trusted,
            recover_publication=not read_only,
            write_owner=not read_only,
        )
        try:
            toolsets = extension_engine.toolset_inventory(profile)
        except (ImportError, AttributeError, RuntimeError) as error:
            raise ServiceError(
                "Tool registry is unavailable", status=503, code="extension_engine_unavailable"
            ) from error
        revisions = self._state(profile).setdefault("toolsets", {})
        for item in toolsets:
            item["revision"] = int(revisions.get(item.get("id"), 1))
        return {"agent_id": agent_id, "toolsets": toolsets}

    def set_toolset(
        self, agent_id: str, toolset: str, body: dict[str, Any], trusted: Any
    ) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        with self._lifecycle(agent_id):
            inventory = extension_engine.toolset_inventory(profile)
            item = next((entry for entry in inventory if entry.get("id") == toolset), None)
            if not item or not item.get("mutable"):
                raise ServiceError(
                    "Toolset cannot be changed", status=422, code="toolset_not_mutable"
                )
            if body["enabled"] and not item.get("available"):
                raise ServiceError("Toolset is unavailable", status=409, code="toolset_unavailable")
            state = self._state(profile)
            revisions = state.setdefault("toolsets", {})
            revision = int(revisions.get(toolset, 1))
            if revision != body["expected_revision"]:
                raise ServiceError(
                    "Toolset state changed", status=409, code="extension_revision_conflict"
                )
            self._snapshot_config(agent_id, profile)
            extension_engine.toolset_set_enabled(profile, toolset, body["enabled"])
            revisions[toolset] = revision + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "toolset": toolset,
            "enabled": body["enabled"],
            "revision": revisions[toolset],
        }

    def list_hooks(self, agent_id: str, trusted: Any) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        _config, state = extension_policy.migrate_legacy_hooks(profile)
        try:
            engine_rows = extension_engine.hook_list(profile)
            event_contract = extension_engine.hook_events()
            observability = extension_engine.hook_observability(profile)
        except (ImportError, AttributeError, RuntimeError) as error:
            raise ServiceError(
                "Hook runtime is unavailable", status=503, code="extension_engine_unavailable"
            ) from error
        active = {
            (item.get("event"), item.get("command_label")): item
            for item in engine_rows
            if isinstance(item, dict)
        }
        hooks = []
        for hook_id, record in state["hooks"].items():
            label = "hook-" + hashlib.sha256(record.get("command", "").encode()).hexdigest()[:12]
            native = active.get((record.get("event"), label), {})
            approval = record.get("approval") or {}
            hooks.append(
                {
                    "id": hook_id,
                    "event": record.get("event"),
                    "matcher": record.get("matcher"),
                    "timeout": record.get("timeout"),
                    "enabled": bool(record.get("enabled")) and bool(native),
                    "command_digest": record.get("command_digest"),
                    "approval": {
                        "approved": approval.get("approved") is True
                        and approval.get("digest") == record.get("command_digest")
                    },
                    "revision": int(record.get("revision", 1)),
                }
            )
        return {
            "agent_id": agent_id,
            "hooks": hooks,
            "available_events": event_contract.get("valid_events", []),
            "unsupported_events": event_contract.get("unsupported", []),
            "plugin_hooks": observability.get("plugin_hooks", []),
            "gateway_hooks": observability.get("gateway_hooks", []),
        }

    def create_hook(self, agent_id: str, body: dict[str, Any], trusted: Any) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        try:
            event_contract = extension_engine.hook_events()
        except (ImportError, AttributeError, RuntimeError) as error:
            raise ServiceError(
                "Hook runtime is unavailable", status=503, code="extension_engine_unavailable"
            ) from error
        event, command = body["event"], body["command"].strip()
        valid = set(event_contract.get("valid_events", []))
        unsupported = set(event_contract.get("unsupported", []))
        if event not in valid or event in unsupported:
            raise ServiceError("Hook event is unsupported", status=422, code="invalid_hook_event")
        matcher = str(body.get("matcher") or "").strip() or None
        if matcher:
            try:
                re.compile(matcher)
            except re.error as error:
                raise ServiceError(
                    "Hook matcher is invalid", status=422, code="invalid_hook_matcher"
                ) from error
        if "\x00" in command or len(command.encode()) > 4096:
            raise ServiceError("Hook command is invalid", status=422, code="invalid_hook_command")
        timeout = int(body.get("timeout", 30))
        if not 1 <= timeout <= 300:
            raise ServiceError("Hook timeout is invalid", status=422, code="invalid_hook_timeout")
        record_digest = self._hook_digest(event, command, matcher, timeout)
        with self._lifecycle(agent_id):
            state = self._state(profile)
            hook_id = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
            state["hooks"][hook_id] = {
                "event": event,
                "command": command,
                "matcher": matcher,
                "timeout": timeout,
                "command_digest": record_digest,
                "enabled": False,
                "approval": {"approved": False, "digest": ""},
                "revision": 1,
            }
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "id": hook_id,
            "event": event,
            "command_digest": record_digest,
            "enabled": False,
            "approval_required": True,
            "revision": 1,
        }

    @staticmethod
    def _hook_digest(event: str, command: str, matcher: str | None, timeout: int) -> str:
        return extension_policy.hook_digest(event, command, matcher, timeout)

    def approve_hook(
        self, agent_id: str, hook_id: str, body: dict[str, Any], trusted: Any
    ) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        with self._lifecycle(agent_id):
            state = self._state(profile)
            record = state["hooks"].get(hook_id)
            if not record:
                raise ServiceError("Hook not found", status=404, code="not_found")
            self._require_revision(record, body["expected_revision"])
            if body["command_digest"] != record["command_digest"]:
                raise ServiceError(
                    "Hook changed since review", status=409, code="hook_approval_stale"
                )
            if body["approved"]:
                extension_engine.hook_record_approval(profile, record["event"], record["command"])
                record["enabled"] = False
                record["approval"] = {"approved": True, "digest": record["command_digest"]}
            else:
                self._snapshot_config(agent_id, profile)
                extension_engine.hook_revoke(
                    profile,
                    record["event"],
                    record["command"],
                    record.get("matcher"),
                    exclude_hook_id=hook_id,
                )
                record["enabled"] = False
                record["approval"] = {"approved": False, "digest": ""}
            record["revision"] = int(record.get("revision", 1)) + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "id": hook_id,
            "approved": body["approved"],
            "revision": record["revision"],
        }

    def set_hook_enabled(
        self, agent_id: str, hook_id: str, enabled: bool, trusted: Any
    ) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        with self._lifecycle(agent_id):
            state = self._state(profile)
            record = state["hooks"].get(hook_id)
            if not record:
                raise ServiceError("Hook not found", status=404, code="not_found")
            if enabled:
                approval = record.get("approval") or {}
                if approval.get("approved") is not True or approval.get("digest") != record.get(
                    "command_digest"
                ):
                    raise ServiceError(
                        "Hook requires approval", status=409, code="hook_approval_required"
                    )
            if enabled:
                extension_engine.hook_record_approval(profile, record["event"], record["command"])
                self._snapshot_config(agent_id, profile)
                extension_engine.hook_register(
                    profile,
                    record["event"],
                    record["command"],
                    record.get("matcher"),
                    record["timeout"],
                )
            else:
                self._snapshot_config(agent_id, profile)
                extension_engine.hook_revoke(
                    profile,
                    record["event"],
                    record["command"],
                    record.get("matcher"),
                    exclude_hook_id=hook_id,
                )
            record["enabled"] = enabled
            record["revision"] = int(record.get("revision", 1)) + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
        return {
            "agent_id": agent_id,
            "id": hook_id,
            "enabled": enabled,
            "revision": record["revision"],
        }

    def delete_hook(self, agent_id: str, hook_id: str, trusted: Any) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        with self._lifecycle(agent_id):
            state = self._state(profile)
            record = state["hooks"].get(hook_id)
            if not record:
                raise ServiceError("Hook not found", status=404, code="not_found")
            self._snapshot_config(agent_id, profile)
            extension_engine.hook_revoke(
                profile,
                record["event"],
                record["command"],
                record.get("matcher"),
                exclude_hook_id=hook_id,
            )
            state["hooks"].pop(hook_id, None)
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
        return {"agent_id": agent_id, "id": hook_id, "deleted": True}

    def create_operation(
        self, agent_id: str, body: dict[str, Any], trusted: Any, *, _upload: bool = False
    ) -> dict[str, Any]:
        profile, owner = self._profile(agent_id, trusted)
        kind = str(body.get("kind", ""))
        if kind in {"install", "probe"}:
            self._set_mcp_grant(profile, trusted)
        plugin_id = str(body.get("plugin_id", ""))
        if not _PLUGIN_ID.fullmatch(plugin_id):
            raise ServiceError("Plugin id is invalid", status=422, code="invalid_plugin_id")
        native_intent: dict[str, Any] | None = None
        identity: dict[str, Any] | None = None
        with self._lifecycle(agent_id):
            profile_generation = self._profile_generation(profile, initialize=True)
            if kind in {"install", "update"}:
                requested_source = str(body.get("source") or "")
                if kind == "update" and not requested_source:
                    requested_source = (
                        self._state(profile)["plugins"].get(plugin_id, {}).get("source", "")
                    )
                if kind == "update" and str(body.get("source") or "").startswith("upload:"):
                    raise ServiceError(
                        "Uploaded plugins must be uploaded again to update",
                        status=422,
                        code="upload_update_requires_reupload",
                    )
                if requested_source.startswith("bundled:"):
                    if (
                        requested_source != f"bundled:{plugin_id}"
                        or body.get("ref")
                        or body.get("path")
                    ):
                        raise ServiceError(
                            "Bundled source is invalid", status=422, code="invalid_plugin_source"
                        )
                    native_intent = self._native_provider_intent(trusted, agent_id, kind, plugin_id)
                    identity = {
                        "plugin_id": plugin_id,
                        "source": requested_source,
                        "ref": "",
                        "path": "",
                        "profile_generation": profile_generation,
                    }
                    existing = self.store.find_idempotent(
                        agent_id=agent_id,
                        owner=owner,
                        kind=kind,
                        idempotency_key=str(body.get("idempotency_key", "")),
                        idempotency_inputs=identity,
                    )
                    if existing is not None:
                        return existing
                    self._require_plugin_target(profile, kind, plugin_id)
                elif kind == "install" and str(body.get("source") or "").startswith("upload:"):
                    if not _upload:
                        raise ServiceError(
                            "Upload sources are not accepted here",
                            status=422,
                            code="invalid_git_source",
                        )
                    identity = {
                        "plugin_id": plugin_id,
                        "source": str(body["source"]),
                        "ref": "",
                        "path": "",
                        "profile_generation": profile_generation,
                    }
                    self._require_plugin_target(profile, kind, plugin_id)
                elif kind == "update" and self._state(profile)["plugins"].get(plugin_id, {}).get(
                    "source", ""
                ).startswith("upload:"):
                    raise ServiceError(
                        "Uploaded plugins must be uploaded again to update",
                        status=422,
                        code="upload_update_requires_reupload",
                    )
                elif kind == "update" and not body.get("source"):
                    prior = self._state(profile)["plugins"].get(plugin_id, {})
                    if not prior.get("source"):
                        raise ServiceError(
                            "Plugin source is unavailable",
                            status=409,
                            code="plugin_source_unavailable",
                        )
                    # A pinned commit stays pinned until the user names a new ref.
                    source, ref, path = self._validate_git_source(
                        prior["source"],
                        body.get("ref") or prior.get("ref") or "",
                        body.get("path") or prior.get("path") or "",
                    )
                    identity = {
                        "plugin_id": plugin_id,
                        "source": source,
                        "ref": ref,
                        "path": path,
                        "profile_generation": profile_generation,
                    }
                    self._require_plugin_target(profile, kind, plugin_id)
                else:
                    source, ref, path = self._validate_git_source(
                        body.get("source"), body.get("ref"), body.get("path")
                    )
                    identity = {
                        "plugin_id": plugin_id,
                        "source": source,
                        "ref": ref,
                        "path": path,
                        "profile_generation": profile_generation,
                    }
                    self._require_plugin_target(profile, kind, plugin_id)
            else:
                identity = {
                    "plugin_id": plugin_id,
                    "source": "",
                    "ref": "",
                    "path": "",
                    "profile_generation": profile_generation,
                }
            if native_intent is None:
                result, _created = self.store.create(
                    agent_id=agent_id,
                    owner=owner,
                    kind=kind,
                    inputs=identity,
                    idempotency_key=str(body.get("idempotency_key", "")),
                    idempotency_inputs=identity,
                )
                return result
        # Download and verify outside the lifecycle lock, then revalidate the
        # captured profile generation before a durable enqueue. The cache lock
        # spans publication and enqueue so GC cannot evict accepted bytes.
        pin, raw = self._pin_native_package(trusted, native_intent, plugin_id)
        inputs = {**identity, "native_package": pin}
        with native_provider_packages.cache_lock(self.repository.data_dir):
            native_provider_packages.store_cached_package(
                self.repository.data_dir, pin["package_sha256"], raw
            )
            with self._lifecycle(agent_id):
                self._require_profile_generation(profile, identity["profile_generation"])
                existing = self.store.find_idempotent(
                    agent_id=agent_id,
                    owner=owner,
                    kind=kind,
                    idempotency_key=str(body.get("idempotency_key", "")),
                    idempotency_inputs=identity,
                )
                if existing is not None:
                    return existing
                self._require_plugin_target(profile, kind, plugin_id)
                result, _created = self.store.create(
                    agent_id=agent_id,
                    owner=owner,
                    kind=kind,
                    inputs=inputs,
                    idempotency_key=str(body.get("idempotency_key", "")),
                    idempotency_inputs=identity,
                )
        return result

    def _require_plugin_target(self, profile: Path, kind: str, plugin_id: str) -> None:
        target = profile / "plugins" / plugin_id
        if kind == "install" and target.exists():
            raise ServiceError(
                "Plugin is already installed; use update", status=409, code="plugin_exists"
            )
        if kind == "update" and not target.is_dir():
            raise ServiceError("Plugin is not installed", status=404, code="plugin_not_found")

    def _native_provider_intent(
        self, trusted: Any, agent_id: str, kind: str, plugin_id: str
    ) -> dict[str, Any]:
        intent = getattr(trusted, "native_provider_intent", None)
        if not isinstance(intent, dict):
            raise ServiceError(
                "A Control-signed native provider intent is required",
                status=403,
                code="native_provider_intent_required",
            )
        if (
            intent.get("provider") != plugin_id
            or intent.get("agent_id") != agent_id
            or intent.get("kind") != kind
        ):
            raise ServiceError(
                "Native provider intent does not match the request",
                status=403,
                code="native_provider_intent_invalid",
            )
        return intent

    def _pin_native_package(
        self, trusted: Any, intent: dict[str, Any], plugin_id: str
    ) -> tuple[dict[str, Any], bytes]:
        grant = str(getattr(trusted, "mcp_grant", "") or "").strip()
        if not grant:
            raise ServiceError(
                "A scoped Control grant is required to download the package",
                status=401,
                code="native_provider_grant_required",
            )
        base = os.environ.get("RUNTIME_CONTROL_URL", "").strip()
        if not base:
            raise ServiceError(
                "Control package endpoint is unavailable",
                status=503,
                code="native_provider_package_unavailable",
            )
        try:
            raw = native_provider_packages.download_package(
                base_url=base,
                provider=plugin_id,
                agent_id=str(intent["agent_id"]),
                grant=grant,
            )
            digest = hashlib.sha256(raw).hexdigest()
            if digest != intent["package_sha256"]:
                raise ServiceError(
                    "Native provider package changed before installation",
                    status=409,
                    code="native_provider_package_digest_mismatch",
                )
            package = native_provider_packages.parse_package(raw, expected_provider=plugin_id)
            if (
                package.definition_revision != intent["definition_revision"]
                or package.package_version != intent["package_version"]
            ):
                raise ServiceError(
                    "Native provider package does not match its intent",
                    status=409,
                    code="native_provider_package_digest_mismatch",
                )
        except native_provider_packages.NativePackageError as error:
            raise ServiceError(str(error), status=error.status, code=error.code) from error
        return (
            {
                "schema_version": native_provider_packages.SCHEMA_VERSION,
                "provider": plugin_id,
                "package_version": package.package_version,
                "definition_revision": package.definition_revision,
                "package_sha256": package.package_sha256,
            },
            raw,
        )

    @staticmethod
    def _set_mcp_grant(profile: Path, trusted: Any) -> None:
        grant = str(getattr(trusted, "mcp_grant", "") or "")
        if not grant:
            return
        from ..integrations.control_grants import set as set_control_grant
        from ..integrations.managed_mcp import _profile_scope

        set_control_grant(_profile_scope(profile), grant)

    @staticmethod
    def _validate_git_source(source: Any, ref: Any, path: Any = None) -> tuple[str, str, str]:
        if not isinstance(source, str) or len(source) > 2048 or source.startswith("upload:"):
            raise ServiceError("Git source is invalid", status=422, code="invalid_git_source")
        if path is not None and not isinstance(path, str):
            raise ServiceError("Plugin subdirectory is invalid", status=422, code="invalid_source")
        path = (path or "").rstrip("/")
        shorthand = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)((?:/[^/]+)+)?", source)
        if shorthand and "://" not in source:
            # GitHub "owner/repo/sub/dir" installs one subdirectory of the repo.
            if shorthand.group(2):
                if path:
                    raise ServiceError(
                        "Give the subdirectory once", status=422, code="invalid_source"
                    )
                path = shorthand.group(2).strip("/")
            source = f"https://github.com/{shorthand.group(1)}.git"
        try:
            extension_engine.plugin_subdirectory(path)
        except Exception as error:
            raise ServiceError(
                "Plugin subdirectory is invalid", status=422, code="invalid_source"
            ) from error
        parsed = urlsplit(source)
        if parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname:
            raise ServiceError(
                "Git source must use public HTTPS", status=422, code="invalid_git_source"
            )
        host = parsed.hostname.lower().rstrip(".")
        if parsed.port not in (None, 443) or parsed.query or parsed.fragment:
            raise ServiceError("Git host is not allowed", status=422, code="invalid_git_source")
        if not parsed.path.endswith(".git") and parsed.path.count("/") != 2:
            raise ServiceError(
                "Git repository path is invalid", status=422, code="invalid_git_source"
            )
        if ref and (not isinstance(ref, str) or not _GIT_REF.fullmatch(ref)):
            raise ServiceError(
                "Git branch, tag or commit is invalid", status=422, code="invalid_git_ref"
            )
        return source.rstrip("/"), str(ref or ""), path

    def list_operations(self, agent_id: str, trusted: Any) -> list[dict[str, Any]]:
        _profile, owner = self._profile(agent_id, trusted)
        return self.store.list(agent_id, owner)

    def get_operation(self, agent_id: str, operation_id: str, trusted: Any) -> dict[str, Any]:
        _profile, owner = self._profile(agent_id, trusted)
        return self.store.get(agent_id, owner, operation_id)

    def cancel_operation(self, agent_id: str, operation_id: str, trusted: Any) -> dict[str, Any]:
        _profile, owner = self._profile(agent_id, trusted)
        return self.store.cancel(agent_id, owner, operation_id)

    _MAX_INTEGRATION_OPS = 500
    _INTEGRATION_OPS_RETENTION_DAYS = 30
    _INTEGRATION_OP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")

    @staticmethod
    def _utc_now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _parse_integration_op_timestamp(value: Any) -> datetime | None:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _prune_integration_ops(
        cls, entries: list[dict[str, Any]], *, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        current = now or datetime.now(timezone.utc)
        cutoff = current - timedelta(days=cls._INTEGRATION_OPS_RETENTION_DAYS)
        done_indices = [
            idx for idx, entry in enumerate(entries) if entry.get("state") != "applying"
        ]
        if len(done_indices) <= cls._MAX_INTEGRATION_OPS:
            return list(entries)
        recent_tail = set(done_indices[-cls._MAX_INTEGRATION_OPS :])
        kept: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            if entry.get("state") == "applying" or idx in recent_tail:
                kept.append(entry)
                continue
            recorded_at = cls._parse_integration_op_timestamp(entry.get("recorded_at"))
            if recorded_at is not None and recorded_at >= cutoff:
                kept.append(entry)
        return kept

    @staticmethod
    def _integration_ops_path(profile: Path) -> Path:
        return extension_policy.safe_child(profile, ".xnobrain", "extensions", "operations.json")

    def _load_integration_ops(self, profile: Path) -> list[dict[str, Any]]:
        path = self._integration_ops_path(profile)
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ServiceError(
                "Integration operations ledger is unavailable",
                status=503,
                code="extension_state_invalid",
            ) from error
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        return [entry for entry in entries if isinstance(entry, dict)]

    def _save_integration_ops(self, profile: Path, entries: list[dict[str, Any]]) -> None:
        extension_policy.atomic_json(
            self._integration_ops_path(profile),
            {"version": 1, "entries": self._prune_integration_ops(entries)},
        )

    @staticmethod
    def _integration_op_digest(payload: Mapping[str, Any]) -> str:
        canonical: dict[str, Any] = {
            "op_id": payload["op_id"],
            "kind": payload["kind"],
            "target_id": payload["target_id"],
            "action": payload["action"],
            "expected_revision": payload["expected_revision"],
            "connection_id": payload.get("connection_id"),
        }
        for key in (
            "connection_revision",
            "expected_connection_id",
            "expected_connection_revision",
            "custom_mcp_binding_version",
        ):
            if payload.get(key) is not None:
                canonical[key] = payload[key]
        if payload.get("server") is not None:
            canonical["server"] = payload["server"]
        return hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    @classmethod
    def _custom_binding_projection(
        cls, entry: Mapping[str, Any], state: Mapping[str, Any], name: str
    ) -> dict[str, Any]:
        revisions = state.get("custom_mcp_connection_revisions", {})
        if (
            not isinstance(revisions, Mapping)
            or ("xnobrain_connection_id" in entry and not entry.get("xnobrain_connection_id"))
            or (name in revisions and revisions[name] is None)
        ):
            raise cls._binding_conflict()
        conn_id, revision = cls._binding_tuple(
            entry.get("xnobrain_connection_id"), revisions.get(name)
        )
        return {"connection_id": conn_id or "", "connection_revision": revision}

    @classmethod
    def _safe_custom_binding_projection(
        cls, entry: Mapping[str, Any], state: Mapping[str, Any], name: str
    ) -> dict[str, Any]:
        try:
            return cls._custom_binding_projection(entry, state, name)
        except ServiceError:
            return {"connection_id": None, "connection_revision": None, "binding_invalid": True}

    def _current_target_binding(
        self, profile: Path, state: Mapping[str, Any], kind: str, target_id: str
    ) -> tuple[str | None, int | None]:
        if kind == "plugin":
            bindings = state.get("provider_connections", {})
            if not isinstance(bindings, Mapping):
                raise self._binding_conflict()
            if target_id not in bindings:
                return None, None
            bound = bindings[target_id]
            if not isinstance(bound, Mapping) or not bound.get("connection_id"):
                raise self._binding_conflict()
            return self._binding_tuple(bound["connection_id"], bound.get("connection_revision"))
        if kind == "catalog_mcp":
            record = state["mcp"].get(target_id)
            if target_id in state["mcp"] and not isinstance(record, Mapping):
                raise self._binding_conflict()
            if record is None or (isinstance(record, Mapping) and record.get("state") == "removed"):
                return None, None
            if not isinstance(record, Mapping):
                raise self._binding_conflict()
            conn_id = record.get("connection_id")
            _path, _config, servers = self._read_managed_mcp_config(profile)
            name = extension_engine.catalog_server_name(target_id, record, servers)
            if name in servers:
                server = servers[name]
                if not isinstance(server, Mapping):
                    raise self._binding_conflict()
                actual = server.get("xnobrain_connection_id")
                if conn_id is not None and conn_id != actual:
                    raise self._binding_conflict()
                conn_id = actual
                if conn_id and not str(server.get("url", "")).endswith(
                    f"/xnobrain/api/control/internal/v1/mcp/{conn_id}"
                ):
                    raise self._binding_conflict()
            elif record.get("enabled") and conn_id:
                raise self._binding_conflict()
            return self._binding_tuple(conn_id, record.get("connection_revision"))
        config = self._read_profile_config(profile)
        custom = extension_engine._custom_mcp_servers(profile, config, state)
        if target_id not in custom:
            return None, None
        entry = custom[target_id]
        if not isinstance(entry, Mapping):
            raise self._binding_conflict()
        pin = self._custom_binding_projection(entry, state, target_id)
        return pin["connection_id"] or None, pin["connection_revision"]

    @classmethod
    def _check_expected_binding(
        cls,
        action: str,
        expected_connection_id: str | None,
        expected_connection_revision: int | None,
        current_connection_id: str | None,
        current_connection_revision: int | None,
    ) -> None:
        if action == "disable":
            return
        if (
            expected_connection_id is not None
            and (current_connection_id or "") != expected_connection_id
        ):
            raise cls._binding_conflict()
        if expected_connection_revision is not None and (
            not expected_connection_id
            or current_connection_revision != expected_connection_revision
        ):
            raise cls._binding_conflict()

    def _integration_target_snapshot(
        self, profile: Path, kind: str, target_id: str
    ) -> tuple[bool, int, dict[str, Any]]:
        state = self._state(profile)
        if kind == "catalog_mcp":
            record = state["mcp"].get(target_id)
            exists = isinstance(record, dict) and record.get("state") != "removed"
            current_rev = int(record.get("revision", 1)) if isinstance(record, dict) else 0
            enabled = exists and bool(record.get("enabled", False))
            return exists, current_rev, {"enabled": enabled}
        if kind == "plugin":
            record = state["plugins"].get(target_id)
            artifact = profile / "plugins" / target_id
            exists = isinstance(record, dict) or (artifact.is_dir() and not artifact.is_symlink())
            current_rev = (
                int(record.get("revision", 1)) if isinstance(record, dict) else (1 if exists else 0)
            )
            enabled = exists and self._plugin_enabled(profile, target_id)
            return exists, current_rev, {"enabled": enabled}
        config = self._read_profile_config(profile)
        servers = config.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ServiceError("MCP config is invalid", status=409, code="invalid_mcp_config")
        custom = extension_engine._custom_mcp_servers(profile, config, state)
        exists = target_id in custom
        revs = state.get("custom_mcp_revisions") or {}
        current_rev = int(revs.get(target_id, 1)) if exists else int(revs.get(target_id, 0))
        entry = custom.get(target_id)
        enabled = exists and extension_engine._is_mcp_enabled(entry)
        if target_id in servers and (not exists or not isinstance(entry, Mapping)):
            raise self._binding_conflict()
        return exists, current_rev, {"enabled": enabled, "server": entry}

    @staticmethod
    def _integration_has_action_effect(
        kind: str,
        action: str,
        exists: bool,
        info: Mapping[str, Any],
    ) -> bool:
        if action == "enable":
            return exists and bool(info.get("enabled"))
        if action in {"disable", "detach"}:
            return (not exists) or (not bool(info.get("enabled")))
        if action == "remove":
            return not exists
        if action == "create":
            return kind == "custom_mcp" and exists and bool(info.get("enabled"))
        return False

    @staticmethod
    def _operation_pending() -> ServiceError:
        return ServiceError(
            "Integration operation needs reconciliation",
            status=503,
            code="integration_operation_pending",
        )

    def _resolve_applying_entry(
        self, profile: Path, entry: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        kind = str(entry.get("kind") or "")
        target_id = str(entry.get("target_id") or "")
        action = str(entry.get("action") or "")
        before_revision = int(entry.get("before_revision", -1))
        exists, current_rev, info = self._integration_target_snapshot(profile, kind, target_id)
        if kind == "custom_mcp":
            # A name alone (or the legacy default revision of 1) is not a receipt.
            # Keep ambiguous partial writes durable rather than replaying a side effect.
            server_digest = self._mcp_config_digest(info.get("server"))
            if current_rev == before_revision and server_digest == entry.get("before_digest"):
                return None
            state = self._state(profile)
            stored_revision = state.get("custom_mcp_revisions", {}).get(target_id)
            if (
                "target_digest" not in entry
                or stored_revision != before_revision + 1
                or current_rev != stored_revision
                or server_digest != entry["target_digest"]
                or state.get("custom_mcp_last_operation", {}).get(target_id)
                != entry["request_digest"]
            ):
                raise self._operation_pending()
            try:
                pin = self._current_target_binding(profile, state, kind, target_id)
            except ServiceError:
                if action != "disable":
                    raise
                pin = (None, None)
            if pin != (entry.get("connection_id"), entry.get("connection_revision")):
                raise self._operation_pending()
            if action == "remove" and target_id in state.get("custom_mcp_connection_revisions", {}):
                raise self._operation_pending()
        if kind == "catalog_mcp" and action == "enable" and current_rev != before_revision:
            pin = self._current_target_binding(profile, self._state(profile), kind, target_id)
            if pin != (entry.get("connection_id"), entry.get("connection_revision")):
                raise self._operation_pending()
        if current_rev == before_revision + 1 and self._integration_has_action_effect(
            kind, action, exists, info
        ):
            return {
                "op_id": str(entry.get("op_id") or ""),
                "kind": kind,
                "target_id": target_id,
                "action": action,
                "outcome": "applied",
                "revision": current_rev,
            }
        return None

    def get_integration_operation(self, agent_id: str, op_id: str, trusted: Any) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted, write_owner=False)
        if not self._INTEGRATION_OP_ID.fullmatch(op_id) or ".." in op_id:
            raise ServiceError(
                "Integration operation not found", status=404, code="integration_op_unknown"
            )
        with self._lifecycle(agent_id):
            entries = self._load_integration_ops(profile)
            for idx, entry in enumerate(entries):
                if entry.get("op_id") != op_id:
                    continue
                if entry.get("state") == "applying":
                    resolved = self._resolve_applying_entry(profile, entry)
                    if resolved is not None:
                        entries[idx] = {
                            "op_id": op_id,
                            "request_digest": entry.get("request_digest"),
                            "state": "done",
                            "result": resolved,
                            "recorded_at": self._utc_now_iso(),
                        }
                        self._save_integration_ops(profile, entries)
                        return resolved
                    del entries[idx]
                    self._save_integration_ops(profile, entries)
                    raise ServiceError(
                        "Integration operation not found",
                        status=404,
                        code="integration_op_unknown",
                    )
                if isinstance(entry.get("result"), dict):
                    return dict(entry["result"])
        raise ServiceError(
            "Integration operation not found", status=404, code="integration_op_unknown"
        )

    def apply_integration_operation(
        self, agent_id: str, body: Mapping[str, Any], trusted: Any
    ) -> dict[str, Any]:
        profile, _owner = self._profile(agent_id, trusted)
        op_id = str(body.get("op_id") or "")
        if not self._INTEGRATION_OP_ID.fullmatch(op_id) or ".." in op_id:
            raise ServiceError("Invalid operation id", status=422, code="invalid_op_id")
        kind = str(body.get("kind") or "")
        target_id = str(body.get("target_id") or "")
        action = str(body.get("action") or "")
        expected_revision = int(body["expected_revision"])
        connection_id = body.get("connection_id")
        connection_revision = self._parse_optional_positive_int(
            body.get("connection_revision"),
            message="Invalid integration operation",
            code="invalid_integration_operation",
        )
        raw_expected_conn_id = body.get("expected_connection_id")
        expected_connection_id = (
            str(raw_expected_conn_id) if raw_expected_conn_id is not None else None
        )
        expected_connection_revision = self._parse_optional_positive_int(
            body.get("expected_connection_revision"),
            message="Invalid integration operation",
            code="invalid_integration_operation",
        )
        server = body.get("server")
        binding_version = body.get("custom_mcp_binding_version")
        if binding_version is not None and (
            kind != "custom_mcp" or type(binding_version) is not int or binding_version != 1
        ):
            raise ServiceError(
                "Invalid binding version", status=422, code="invalid_integration_operation"
            )
        if kind in {"catalog_mcp", "plugin"}:
            if not _PLUGIN_ID.fullmatch(target_id):
                raise ServiceError("Invalid target id", status=422, code="invalid_target_id")
        elif kind == "custom_mcp":
            from ..integrations.extension_imports import approvable_name

            if not approvable_name(target_id):
                raise ServiceError("Invalid target id", status=422, code="invalid_target_id")
        else:
            raise ServiceError("Invalid integration kind", status=422, code="invalid_kind")

        if action not in {"enable", "disable", "detach", "remove", "create"}:
            raise ServiceError(
                "Invalid integration operation",
                status=422,
                code="invalid_integration_operation",
            )
        server_payload: dict[str, Any] | None = None
        server_digest_payload: dict[str, Any] | None = None
        server_connection_revision: int | None = None
        if action == "create":
            if (
                kind != "custom_mcp"
                or expected_revision != 0
                or not isinstance(server, Mapping)
                or not isinstance(server.get("url"), str)
            ):
                raise ServiceError(
                    "Invalid integration operation",
                    status=422,
                    code="invalid_integration_operation",
                )
            server_payload = {"url": str(server["url"])}
            if server.get("xnobrain_connection_id") is not None:
                server_payload["xnobrain_connection_id"] = str(server["xnobrain_connection_id"])
            server_digest_payload = dict(server_payload)
            if server.get("xnobrain_connection_revision") is not None:
                server_connection_revision = self._parse_optional_positive_int(
                    server.get("xnobrain_connection_revision"),
                    message="Invalid integration operation",
                    code="invalid_integration_operation",
                )
                server_digest_payload["xnobrain_connection_revision"] = server_connection_revision
            server_id = server_payload.get("xnobrain_connection_id")
            if (
                (server_connection_revision is not None and not server_id)
                or (binding_version and server_id and server_connection_revision is None)
                or (server_id is not None and not extension_engine._valid_connection_id(server_id))
                or connection_id
                or connection_revision is not None
                or expected_connection_id is not None
                or expected_connection_revision is not None
            ):
                raise ServiceError(
                    "Invalid create binding", status=422, code="invalid_integration_operation"
                )
        elif server is not None:
            raise ServiceError(
                "Invalid integration operation",
                status=422,
                code="invalid_integration_operation",
            )

        request_digest = self._integration_op_digest(
            {
                "op_id": op_id,
                "kind": kind,
                "target_id": target_id,
                "action": action,
                "expected_revision": expected_revision,
                "connection_id": connection_id,
                "connection_revision": connection_revision,
                "expected_connection_id": expected_connection_id,
                "expected_connection_revision": expected_connection_revision,
                "server": server_digest_payload,
                "custom_mcp_binding_version": binding_version,
            }
        )
        with self._lifecycle(agent_id):
            entries = self._load_integration_ops(profile)
            for idx, existing in enumerate(entries):
                if existing.get("op_id") != op_id:
                    continue
                if existing.get("request_digest") != request_digest:
                    raise ServiceError(
                        "Operation id reused with a different request body",
                        status=409,
                        code="integration_op_conflict",
                    )
                if existing.get("state") == "applying":
                    resolved = self._resolve_applying_entry(profile, existing)
                    if resolved is not None:
                        entries[idx] = {
                            "op_id": op_id,
                            "request_digest": request_digest,
                            "state": "done",
                            "result": resolved,
                            "recorded_at": self._utc_now_iso(),
                        }
                        self._save_integration_ops(profile, entries)
                        return resolved
                    entries = [e for e in entries if e.get("op_id") != op_id]
                    break
                if isinstance(existing.get("result"), dict):
                    return dict(existing["result"])

            if expected_revision == -1 and (
                action not in {"disable", "detach"} or (kind == "plugin" and action == "detach")
            ):
                raise ServiceError(
                    "Integration revision conflict",
                    status=409,
                    code="runtime_revision_conflict",
                )
            exists, before_revision, _info = self._integration_target_snapshot(
                profile, kind, target_id
            )
            self._check_expected_revision(expected_revision, exists, before_revision)
            state = self._state(profile)
            current = (None, None)
            if action != "disable":
                current = self._current_target_binding(profile, state, kind, target_id)
                if not exists and expected_connection_id is not None:
                    raise self._binding_conflict()
                self._check_expected_binding(
                    action, expected_connection_id, expected_connection_revision, *current
                )
                if kind == "catalog_mcp" and action == "enable":
                    self._check_binding_write(
                        current,
                        connection_id,
                        connection_revision,
                        expected_revision=expected_revision,
                        expected_connection_id=expected_connection_id,
                        expected_connection_revision=expected_connection_revision,
                    )
                if kind == "custom_mcp" and action != "create":
                    if binding_version and (
                        not exists
                        or expected_connection_id is None
                        or (current[0] and expected_connection_revision is None)
                    ):
                        raise self._binding_conflict()
                    if (connection_id and current[0] != connection_id) or (
                        connection_revision is not None and current[1] != connection_revision
                    ):
                        raise self._binding_conflict()

            applying_entry: dict[str, Any] = {
                "op_id": op_id,
                "request_digest": request_digest,
                "state": "applying",
                "kind": kind,
                "target_id": target_id,
                "action": action,
                "before_revision": before_revision,
                "recorded_at": self._utc_now_iso(),
            }
            if kind == "custom_mcp":
                if action == "create":
                    target_server = server_payload
                    current = (
                        server_payload.get("xnobrain_connection_id"),
                        server_connection_revision,
                    )
                elif action == "remove":
                    target_server = None
                    current = (None, None)
                else:
                    target_server = dict(_info.get("server") or {})
                    target_server["enabled"] = action == "enable"
                    if action == "disable" and exists:
                        try:
                            current = self._current_target_binding(profile, state, kind, target_id)
                        except ServiceError:
                            # A malformed credential pin cannot block turning a server off.
                            current = (None, None)
                applying_entry.update(
                    connection_id=current[0],
                    connection_revision=current[1],
                    before_digest=self._mcp_config_digest(_info.get("server")),
                    target_digest=self._mcp_config_digest(target_server),
                )
            elif kind == "catalog_mcp" and action == "enable":
                applying_entry.update(
                    connection_id=connection_id, connection_revision=connection_revision
                )
            entries.append(applying_entry)
            self._save_integration_ops(profile, entries)

            outcome, revision = self._execute_integration_operation(
                agent_id,
                profile,
                kind=kind,
                target_id=target_id,
                action=action,
                expected_revision=expected_revision,
                connection_id=connection_id,
                connection_revision=connection_revision,
                expected_connection_id=expected_connection_id,
                expected_connection_revision=expected_connection_revision,
                server_connection_revision=server_connection_revision,
                request_digest=request_digest,
                server=server_payload,
                trusted=trusted,
            )
            if kind == "custom_mcp" and outcome == "applied" and action != "disable":
                if self._resolve_applying_entry(profile, applying_entry) is None:
                    raise self._operation_pending()
            result = {
                "op_id": op_id,
                "kind": kind,
                "target_id": target_id,
                "action": action,
                "outcome": outcome,
                "revision": revision,
            }
            entries = [e for e in entries if e.get("op_id") != op_id]
            entries.append(
                {
                    "op_id": op_id,
                    "request_digest": request_digest,
                    "state": "done",
                    "result": result,
                    "recorded_at": self._utc_now_iso(),
                }
            )
            self._save_integration_ops(profile, entries)
            return result

    def _execute_integration_operation(
        self,
        agent_id: str,
        profile: Path,
        *,
        kind: str,
        target_id: str,
        action: str,
        expected_revision: int,
        connection_id: Any,
        connection_revision: int | None = None,
        expected_connection_id: str | None = None,
        expected_connection_revision: int | None = None,
        server_connection_revision: int | None = None,
        request_digest: str,
        server: Mapping[str, Any] | None = None,
        trusted: Any,
    ) -> tuple[str, int]:
        state = self._state(profile)
        if expected_revision == -1 and (
            action not in {"disable", "detach"} or (kind == "plugin" and action == "detach")
        ):
            raise ServiceError(
                "Integration revision conflict",
                status=409,
                code="runtime_revision_conflict",
            )

        if kind == "catalog_mcp":
            record = state["mcp"].get(target_id)
            exists = isinstance(record, dict) and record.get("state") != "removed"
            current_rev = int(record.get("revision", 1)) if exists else 0
            self._check_expected_revision(expected_revision, exists, current_rev)
            if action == "enable":
                self._set_mcp_grant(profile, trusted)
                recipe = getattr(trusted, "catalog_recipe", None)
                recipe_rev = recipe.get("recipe_revision") if isinstance(recipe, dict) else None
                entry = self._catalog_entry(
                    {"catalog_id": target_id, "recipe_revision": recipe_rev},
                    trusted,
                    agent_id,
                )
                installed = self._install_catalog_under_lifecycle(
                    agent_id,
                    profile,
                    entry,
                    {},
                    connection_id,
                    connection_revision=connection_revision,
                    expected_revision=expected_revision,
                    expected_connection_id=expected_connection_id,
                    expected_connection_revision=expected_connection_revision,
                )
                revision = int(installed["revision"])
                return ("noop" if revision == current_rev else "applied"), revision
            remove_flag = action == "remove"
            if not exists and expected_revision == -1:
                self._detach_catalog(
                    agent_id, profile, target_id, remove=False, kind="mcp", trusted=trusted
                )
                return "noop", 0
            was_enabled = bool(record.get("enabled", False)) if isinstance(record, dict) else False
            self._detach_catalog(
                agent_id, profile, target_id, remove=remove_flag, kind="mcp", trusted=trusted
            )
            updated = self._state(profile)["mcp"].get(target_id)
            new_rev = (
                int(updated.get("revision", current_rev))
                if isinstance(updated, dict)
                else current_rev
            )
            if not remove_flag and not was_enabled and new_rev == current_rev:
                if action == "disable" and exists and expected_revision > 0:
                    return self._fence_disabled_target(profile, "mcp", target_id, current_rev)
                return "noop", new_rev
            return "applied", new_rev

        if kind == "plugin":
            record = state["plugins"].get(target_id)
            artifact = profile / "plugins" / target_id
            exists = isinstance(record, dict) or (artifact.is_dir() and not artifact.is_symlink())
            current_rev = (
                int(record.get("revision", 1)) if isinstance(record, dict) else (1 if exists else 0)
            )
            self._check_expected_revision(expected_revision, exists, current_rev)
            if action == "enable":
                was_enabled = self._plugin_enabled(profile, target_id)
                self._set_plugin_enabled_under_lifecycle(agent_id, profile, target_id, True)
                updated = self._state(profile)["plugins"].get(target_id, {})
                new_rev = int(updated.get("revision", current_rev))
                return ("noop" if was_enabled else "applied"), new_rev
            if not exists:
                return "noop", 0
            if action == "remove":
                self._detach_native_entry(agent_id, profile, target_id, remove=True)
                return "applied", current_rev + 1
            was_enabled = self._plugin_enabled(profile, target_id)
            if not was_enabled:
                if action == "disable" and expected_revision > 0:
                    return self._fence_disabled_target(profile, "plugins", target_id, current_rev)
                return "noop", current_rev
            self._detach_native_entry(agent_id, profile, target_id, remove=False)
            updated = self._state(profile)["plugins"].get(target_id, {})
            return "applied", int(updated.get("revision", current_rev + 1))

        # kind == "custom_mcp"
        config = self._read_profile_config(profile)
        servers = config.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ServiceError("MCP config is invalid", status=409, code="invalid_mcp_config")
        custom = extension_engine._custom_mcp_servers(profile, config, state)
        exists = target_id in custom
        revs = state.setdefault("custom_mcp_revisions", {})
        current_rev = int(revs.get(target_id, 1)) if exists else 0
        self._check_expected_revision(expected_revision, exists, current_rev)
        if action == "create":
            self._snapshot_config(agent_id, profile)
            try:
                self.agents.mutate_mcp(
                    agent_id,
                    {
                        "action": "create",
                        "name": target_id,
                        "server": dict(server or {}),
                    },
                    create_binding=(target_id, server_connection_revision, request_digest),
                )
            except AgentAPIError as exc:
                raise ServiceError(str(exc), status=exc.status, code=exc.code) from exc
            updated_state = self._state(profile)
            updated_revs = updated_state.get("custom_mcp_revisions") or {}
            return "applied", int(updated_revs.get(target_id, 1))
        state.setdefault("custom_mcp_last_operation", {})[target_id] = request_digest
        if action == "enable":
            if not exists:
                raise ServiceError("MCP server not found", status=404, code="mcp_server_not_found")
            if extension_engine._is_mcp_enabled(custom[target_id]):
                return "noop", current_rev

            def _enable_custom(current: dict[str, Any]) -> None:
                entry = (current.get("mcp_servers") or {}).get(target_id)
                if isinstance(entry, dict):
                    entry["enabled"] = True

            extension_policy.update_config(
                profile, _enable_custom, preserve_mcp=False, normalize_router=False
            )
            revs[target_id] = current_rev + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
            return "applied", revs[target_id]
        if action in {"disable", "detach"}:
            if not exists:
                return "noop", current_rev
            if not extension_engine._is_mcp_enabled(custom[target_id]):
                if action == "disable" and expected_revision > 0:
                    revs[target_id] = current_rev + 1
                    state["revision"] = int(state.get("revision", 1)) + 1
                    self._save(profile, state)
                    return "applied", revs[target_id]
                return "noop", current_rev

            def _disable_custom(current: dict[str, Any]) -> None:
                entry = (current.get("mcp_servers") or {}).get(target_id)
                if isinstance(entry, dict):
                    entry["enabled"] = False

            extension_policy.update_config(
                profile, _disable_custom, preserve_mcp=False, normalize_router=False
            )
            revs[target_id] = current_rev + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            self._save(profile, state)
            return "applied", revs[target_id]

        # action == "remove"
        if not exists:
            return "noop", current_rev

        def _remove_custom(current: dict[str, Any]) -> None:
            current_servers = current.get("mcp_servers")
            if isinstance(current_servers, dict):
                current_servers.pop(target_id, None)
                if not current_servers:
                    current.pop("mcp_servers", None)

        extension_policy.update_config(
            profile, _remove_custom, preserve_mcp=False, normalize_router=False
        )
        from ..integrations.extension_imports import APPROVAL_KEY

        approvals = state.get(APPROVAL_KEY)
        if isinstance(approvals, dict):
            approvals.pop(target_id, None)
        conn_revs = state.get("custom_mcp_connection_revisions")
        if isinstance(conn_revs, dict):
            conn_revs.pop(target_id, None)
        revs[target_id] = current_rev + 1
        state["revision"] = int(state.get("revision", 1)) + 1
        self._save(profile, state)
        return "applied", revs[target_id]

    def _fence_disabled_target(
        self, profile: Path, collection: str, target_id: str, current_revision: int
    ) -> tuple[str, int]:
        # A delayed enable may still be in flight for the observed revision.
        # Consume it even if already off. Replaying the op_id reads the receipt.
        state = self._state(profile)
        state[collection].setdefault(target_id, {})["revision"] = current_revision + 1
        state["revision"] = int(state.get("revision", 1)) + 1
        self._save(profile, state)
        return "applied", current_revision + 1

    @staticmethod
    def _check_expected_revision(expected_revision: int, exists: bool, current_rev: int) -> None:
        if expected_revision == -1:
            return
        if expected_revision == 0:
            if exists:
                raise ServiceError(
                    "Integration revision conflict",
                    status=409,
                    code="runtime_revision_conflict",
                )
            return
        if not exists or current_rev != expected_revision:
            raise ServiceError(
                "Integration revision conflict",
                status=409,
                code="runtime_revision_conflict",
            )

    @staticmethod
    def _require_revision(record: dict[str, Any], expected: int) -> None:
        if int(record.get("revision", 1)) != expected:
            raise ServiceError(
                "Extension state changed", status=409, code="extension_revision_conflict"
            )


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


class ExtensionOperationWorker:
    """One durable Runtime worker for clone, scan, probe and removal jobs."""

    def __init__(self, service: ExtensionsService):
        self.service = service
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._worker_fd: int | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            if self._worker_fd is not None:
                self.service.store.release_worker(self._worker_fd)
                self._worker_fd = None
            descriptor = self.service.store.acquire_worker()
            if descriptor is None:
                return
            self._worker_fd = descriptor
            try:
                self.service._recover_all_publications()
                self.service.store.reconcile()
                native_provider_packages.prune_cached_packages(
                    self.service.repository.data_dir,
                    referenced_provider=self.service.store.native_package_digests,
                )
            except BaseException:
                self.service.store.release_worker(descriptor)
                self._worker_fd = None
                raise
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name="xnobrain-extension-worker")

    async def shutdown(self) -> None:
        self._stopping = True
        if self._task is not None:
            await self._task
            self._task = None
        if self._worker_fd is not None:
            self.service.store.release_worker(self._worker_fd)
            self._worker_fd = None

    async def _run(self) -> None:
        while not self._stopping:
            operation = self.service.store.claim_next()
            if operation is None:
                await asyncio.sleep(0.5)
                continue
            try:
                await asyncio.to_thread(self._process, operation)
            except Exception as error:
                code = getattr(error, "code", "extension_operation_failed")
                if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
                    code = "extension_operation_failed"
                if self.service.store.cancelled(operation):
                    status = "CANCELLED"
                elif code in {
                    "plugin_scan_incomplete",
                    "plugin_unsafe",
                    "plugin_manifest_invalid",
                    "plugin_kind_unsupported",
                    "plugin_capability_forbidden",
                    "plugin_components_unsupported",
                    "plugin_code_blocked",
                    "plugin_unexpected_entry",
                    "plugin_stdio_mcp_blocked",
                    "plugin_mcp_unsupported",
                    "plugin_mcp_invalid",
                }:
                    status = "BLOCKED"
                else:
                    status = "FAILED"

                # Expected errors carry fixed, public reasons; anything else stays generic.
                message = "Operation failed"
                if isinstance(error, (ServiceError, AgentAPIError)) and str(error):
                    message = str(error)[:200]
                self.service.store.update(
                    operation,
                    status=status,
                    progress=None,
                    error={
                        "code": code,
                        "message": "Operation cancelled" if status == "CANCELLED" else message,
                    },
                )
            finally:
                source = (operation.get("inputs") or {}).get("source") or ""
                upload_id = source.partition(":")[2] if source.startswith("upload:") else ""
                if re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    upload_id,
                ):
                    root = self.service.repository.data_dir / "extension-staging"
                    uploads = root / "uploads"
                    if not root.is_symlink() and not uploads.is_symlink():
                        (uploads / f"{upload_id}.zip").unlink(missing_ok=True)
                native = (operation.get("inputs") or {}).get("native_package")
                if isinstance(native, dict):
                    native_provider_packages.prune_cached_packages(
                        self.service.repository.data_dir,
                        referenced_provider=self.service.store.native_package_digests,
                    )

    def _process(self, operation: dict[str, Any]) -> None:
        inputs = operation.get("inputs") or {}
        agent_id = operation["agent_id"]
        owner = str(operation.get("owner", ""))
        tenant_id, separator, subject = owner.partition("\0")
        if not separator or not tenant_id or not subject:
            self.service.store.update(
                operation,
                status="FAILED",
                error={
                    "code": "operation_identity_invalid",
                    "message": "Operation identity is invalid",
                },
            )
            return
        from ..trusted_context import TrustedRequestContext

        if subject.startswith("organization:"):
            organization_id = subject.partition(":")[2]
            if not organization_id:
                self.service.store.update(
                    operation,
                    status="FAILED",
                    error={
                        "code": "operation_identity_invalid",
                        "message": "Operation identity is invalid",
                    },
                )
                return
            trusted = TrustedRequestContext(
                subject=subject,
                tenant_id=tenant_id,
                organization_id=organization_id,
                channel_manage_agent_id=agent_id,
            )
        else:
            trusted = TrustedRequestContext(subject=subject, tenant_id=tenant_id)
        profile, _ = self.service._profile(agent_id, trusted, recover_publication=False)
        self.service._require_profile_generation(profile, inputs.get("profile_generation"))
        plugin_id = inputs["plugin_id"]
        if operation["kind"] == "probe":
            state = self.service._state(profile)
            record = state["mcp"].get(plugin_id)
            if not record:
                raise ServiceError(
                    "Catalog integration is not configured", status=404, code="not_found"
                )
            result = extension_engine.mcp_probe(profile, plugin_id)
            if self.service.store.cancelled(operation):
                self.service.store.update(operation, status="CANCELLED")
                return
            self.service.store.update(operation, status="COMPLETED", result=result)
            return
        if operation["kind"] == "remove":
            if plugin_id in extension_policy.REQUIRED_PLUGINS:
                self.service.store.update(
                    operation,
                    status="BLOCKED",
                    error={
                        "code": "required_plugin",
                        "message": "Required system plugin cannot be removed",
                    },
                )
                return
            with self.service._lifecycle(agent_id):
                self.service._require_profile_generation(profile, inputs.get("profile_generation"))
                if self.service.store.cancelled(operation):
                    self.service.store.update(operation, status="CANCELLED")
                    return
                artifact = profile / "plugins" / plugin_id
                state = self.service._state(profile)
                has_artifact = artifact.is_dir() and not artifact.is_symlink()
                if not has_artifact and plugin_id in state["mcp"]:
                    # Catalog integrations have no artifact; removing one drops
                    # its managed connection and its catalog record.
                    self.service._detach_catalog(agent_id, profile, plugin_id, remove=True)
                elif not has_artifact and plugin_id not in state["plugins"]:
                    raise ServiceError("Plugin not found", status=404, code="plugin_not_found")
                else:
                    self.service._remove_plugin(agent_id, profile, plugin_id)
            self.service.store.update(
                operation, status="COMPLETED", result={"plugin_id": plugin_id, "removed": True}
            )
            return
        if operation["kind"] == "scan":
            artifact = profile / "plugins" / plugin_id
            with self.service._lifecycle(agent_id):
                self.service._require_profile_generation(profile, inputs.get("profile_generation"))
                if not artifact.is_dir() or artifact.is_symlink():
                    raise ServiceError("Plugin not found", status=404, code="plugin_not_found")
                self.service._snapshot_config(agent_id, profile)
                extension_engine.plugin_set_enabled(profile, plugin_id, False)
                extension_policy.normalize_plugin_bytecode(artifact)
                expected_digest = extension_policy.tree_digest(artifact)
            self.service.store.update(
                operation, status="PROCESSING", progress={"phase": "scanning"}
            )
            if self.service.store.cancelled(operation):
                self.service.store.update(operation, status="CANCELLED")
                return
            scan_result = extension_engine.scan_plugin(artifact)
            if self.service.store.cancelled(operation):
                self.service.store.update(operation, status="CANCELLED")
                return
            with self.service._lifecycle(agent_id):
                self.service._require_profile_generation(profile, inputs.get("profile_generation"))
                extension_policy.normalize_plugin_bytecode(artifact)
                if extension_policy.tree_digest(artifact) != expected_digest:
                    raise ServiceError(
                        f"Plugin '{plugin_id}' changed during scan",
                        status=409,
                        code="plugin_scan_stale",
                    )
                state = self.service._state(profile)
                prior = state["plugins"].get(plugin_id, {})
                prior.update(
                    source=prior.get("source", ""),
                    ref=prior.get("ref", ""),
                    commit=prior.get("commit", ""),
                    artifact_digest=scan_result["artifact_digest"],
                    scan=scan_result["scan"],
                    approval={"approved": False, "artifact_digest": ""},
                    revision=int(prior.get("revision", 0)) + 1,
                )
                state["plugins"][plugin_id] = prior
                state["revision"] = int(state.get("revision", 1)) + 1
                self.service._save(profile, state)
            status = "COMPLETED" if scan_result["scan"]["status"] == "COMPLETED" else "BLOCKED"
            self.service.store.update(
                operation,
                status=status,
                result={
                    "plugin_id": plugin_id,
                    "artifact_digest": scan_result["artifact_digest"],
                    "scan": self.service._public_scan(scan_result["scan"]),
                },
            )
            return
        self._install_or_update(operation, profile, plugin_id, inputs, trusted)

    def _install_or_update(
        self,
        operation: dict[str, Any],
        profile: Path,
        plugin_id: str,
        inputs: dict[str, Any],
        trusted: Any,
    ) -> None:
        if plugin_id in extension_policy.REQUIRED_PLUGINS:
            self.service.store.update(
                operation,
                status="BLOCKED",
                error={"code": "required_plugin", "message": "Required system plugin is protected"},
            )
            return
        stage_root = self.service.repository.data_dir / "extension-staging"
        if stage_root.is_symlink():
            raise ServiceError("Operation staging path is unsafe", status=409, code="invalid_path")
        stage_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        stage = stage_root / operation["operation_id"]
        if stage.exists() or stage.is_symlink():
            raise ServiceError("Operation staging path is unsafe", status=409, code="invalid_path")
        target_root = extension_policy.safe_child(profile, "plugins")
        target_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = target_root / plugin_id
        replacement = target_root / f".{plugin_id}.{operation['operation_id']}.stage"
        rollback = target_root / f".{plugin_id}.{operation['operation_id']}.rollback"
        if target.is_symlink():
            raise ServiceError("Plugin path is unsafe", status=409, code="invalid_path")
        if operation["kind"] == "install" and target.exists():
            raise ServiceError(
                "Plugin is already installed; use update", status=409, code="plugin_exists"
            )
        if operation["kind"] == "update" and not target.is_dir():
            raise ServiceError("Plugin is not installed", status=404, code="plugin_not_found")
        if operation["kind"] == "update" and (inputs.get("source") or "").startswith("upload:"):
            raise ServiceError(
                "Uploaded plugins must be uploaded again to update",
                status=422,
                code="upload_update_requires_reupload",
            )
        native_pin = inputs.get("native_package")
        if native_pin is not None and not isinstance(native_pin, dict):
            raise ServiceError(
                "Native provider package is unavailable",
                status=503,
                code="native_provider_package_unavailable",
            )
        try:
            self.service.store.update(
                operation,
                status="PROCESSING",
                progress={
                    "phase": (
                        "packaging"
                        if native_pin is not None
                        else "extracting"
                        if (inputs.get("source") or "").startswith("upload:")
                        else "cloning"
                    )
                },
            )
            if native_pin is not None:
                digest = str(native_pin.get("package_sha256", ""))
                if (
                    inputs.get("source") != f"bundled:{plugin_id}"
                    or inputs.get("ref")
                    or inputs.get("path")
                ):
                    raise ServiceError(
                        "Bundled source is invalid", status=422, code="invalid_plugin_source"
                    )
                raw = native_provider_packages.load_cached_package(
                    self.service.repository.data_dir, digest
                )
                package = native_provider_packages.parse_package(raw, expected_provider=plugin_id)
                if (
                    package.package_sha256 != digest
                    or package.definition_revision != native_pin.get("definition_revision")
                    or package.package_version != native_pin.get("package_version")
                ):
                    raise ServiceError(
                        "Native provider package changed before installation",
                        status=409,
                        code="native_provider_package_digest_mismatch",
                    )
                native_provider_packages.build_plugin(package, stage)
                commit = package.package_sha256
                package_format = plugin_formats.NATIVE
            elif (inputs.get("source") or "").startswith("bundled:"):
                raise ServiceError(
                    "Native provider package is unavailable",
                    status=503,
                    code="native_provider_package_unavailable",
                )
            elif (inputs.get("source") or "").startswith("upload:"):
                upload_id = inputs["source"].partition(":")[2]
                if not re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", upload_id
                ):
                    raise ServiceError(
                        "Upload reference is invalid", status=422, code="invalid_plugin_archive"
                    )
                uploads = stage_root / "uploads"
                archive = uploads / f"{upload_id}.zip"
                if uploads.is_symlink() or archive.is_symlink() or not archive.is_file():
                    raise ServiceError(
                        "Uploaded archive is unavailable", status=422, code="invalid_plugin_archive"
                    )
                commit = extension_engine.extract_plugin_archive(
                    archive, stage, cancelled=lambda: self.service.store.cancelled(operation)
                )
            else:
                commit = extension_engine.clone_plugin(
                    inputs["source"],
                    inputs["ref"],
                    stage,
                    cancelled=lambda: self.service.store.cancelled(operation),
                    **({"path": inputs["path"]} if inputs.get("path") else {}),
                )
            declared, detected_format = plugin_formats.plugin_identity(stage)
            if native_pin is None:
                package_format = detected_format
            dropped: list[str] | None = None
            if package_format == plugin_formats.CLAUDE:
                # Only skills and remote MCP survive; the rest is reported.
                dropped = plugin_formats.convert_claude_plugin(stage)
            if package_format in {plugin_formats.PORTABLE, plugin_formats.CLAUDE}:
                plugin_formats.strip_secret_placeholders(stage)
            self.service.store.update(
                operation, status="PROCESSING", progress={"phase": "scanning"}
            )
            scan_result = extension_engine.scan_plugin(stage)
            scan = scan_result["scan"]
            if self.service.store.cancelled(operation):
                self.service.store.update(operation, status="CANCELLED")
                return
            if declared != plugin_id:
                raise ServiceError(
                    "Plugin id does not match its manifest", status=422, code="plugin_id_mismatch"
                )
            if scan.get("status") != "COMPLETED" or scan.get("verdict") == "dangerous":
                self.service.store.update(
                    operation,
                    status="BLOCKED",
                    result={
                        "plugin_id": plugin_id,
                        "commit": ("upload:" + commit)
                        if (inputs.get("source") or "").startswith("upload:")
                        else commit,
                        "format": package_format,
                        "dropped_components": dropped or [],
                        "scan": self.service._public_scan(scan),
                    },
                    error={
                        "code": "plugin_scan_incomplete",
                        "message": "Plugin did not pass a complete scan",
                    },
                )
                return

            shutil.copytree(stage, replacement, symlinks=False)
            with self.service._lifecycle(operation["agent_id"]):
                self.service._require_profile_generation(profile, inputs.get("profile_generation"))
                if self.service.store.cancelled(operation):
                    self.service.store.update(operation, status="CANCELLED")
                    return
                if operation["kind"] == "install" and target.exists():
                    raise ServiceError(
                        "Plugin is already installed; use update", status=409, code="plugin_exists"
                    )
                if operation["kind"] == "update" and not target.is_dir():
                    raise ServiceError(
                        "Plugin is not installed", status=404, code="plugin_not_found"
                    )
                self.service._snapshot_config(operation["agent_id"], profile)
                had_old = target.exists()
                if had_old:
                    extension_policy.normalize_plugin_bytecode(target)
                old_digest = extension_policy.tree_digest(target) if had_old else ""
                if had_old:
                    self._backup_plugin(profile, plugin_id, target)
                extension_recovery.write_publication(
                    profile,
                    {
                        "operation_id": operation["operation_id"],
                        "plugin_id": plugin_id,
                        "phase": "prepared",
                        "had_old": had_old,
                        "old_artifact_digest": old_digest,
                        "new_artifact_digest": scan_result["artifact_digest"],
                    },
                )
                try:
                    extension_engine.plugin_set_enabled(profile, plugin_id, False)
                    self.service._sync_plugin_mcp_shadows(profile)
                    if had_old:
                        os.replace(target, rollback)
                        extension_recovery.sync_directory(target_root)
                        extension_recovery.write_publication(
                            profile,
                            {
                                "operation_id": operation["operation_id"],
                                "plugin_id": plugin_id,
                                "phase": "old_moved",
                                "had_old": had_old,
                                "old_artifact_digest": old_digest,
                                "new_artifact_digest": scan_result["artifact_digest"],
                            },
                        )
                    os.replace(replacement, target)
                    self.service._sync_plugin_mcp_shadows(profile)
                    extension_recovery.sync_directory(target_root)
                    extension_recovery.write_publication(
                        profile,
                        {
                            "operation_id": operation["operation_id"],
                            "plugin_id": plugin_id,
                            "phase": "published",
                            "had_old": had_old,
                            "old_artifact_digest": old_digest,
                            "new_artifact_digest": scan_result["artifact_digest"],
                        },
                    )
                    if self.service.store.cancelled(operation):
                        raise ServiceError("Operation cancelled", code="operation_cancelled")
                    state = self.service._state(profile)
                    previous = state["plugins"].get(plugin_id, {})
                    record = {
                        "source": inputs["source"],
                        "ref": inputs["ref"],
                        "path": inputs.get("path") or "",
                        "pinned": bool(re.fullmatch(r"[0-9a-f]{40}", inputs["ref"] or "")),
                        "commit": ("upload:" + commit)
                        if (inputs.get("source") or "").startswith("upload:")
                        else commit,
                        "format": package_format,
                        "dropped_components": dropped,
                        "artifact_digest": scan_result["artifact_digest"],
                        "scan": scan,
                        "approval": {"approved": False, "artifact_digest": ""},
                        "hidden": bool(previous.get("hidden", False)),
                        "revision": int(previous.get("revision", 0)) + 1,
                    }
                    if native_pin is not None:
                        record["native_package"] = {
                            "schema_version": native_provider_packages.SCHEMA_VERSION,
                            "definition_revision": int(native_pin["definition_revision"]),
                            "package_sha256": str(native_pin["package_sha256"]),
                        }
                    state["plugins"][plugin_id] = record
                    state["plugin_mcp"] = {
                        key: value
                        for key, value in (state.get("plugin_mcp") or {}).items()
                        if not key.startswith(f"{plugin_id}/")
                    }
                    state["revision"] = int(state.get("revision", 1)) + 1
                    self.service._save(profile, state)
                    extension_recovery.write_publication(
                        profile,
                        {
                            "operation_id": operation["operation_id"],
                            "plugin_id": plugin_id,
                            "phase": "state_saved",
                            "had_old": had_old,
                            "old_artifact_digest": old_digest,
                            "new_artifact_digest": scan_result["artifact_digest"],
                        },
                    )
                    if rollback.exists():
                        shutil.rmtree(rollback)
                        extension_recovery.sync_directory(target_root)
                    extension_recovery.clear_publication(profile)
                except BaseException:
                    try:
                        extension_recovery.recover_publication(
                            profile,
                            staging_root=self.service.repository.data_dir / "extension-staging",
                        )
                    except Exception as recovery_error:
                        _LOGGER.error(
                            "Plugin publication rollback deferred",
                            extra={
                                "agent_id": operation["agent_id"],
                                "error_code": getattr(
                                    recovery_error, "code", "extension_recovery_required"
                                ),
                            },
                        )
                    raise
            self.service.store.update(
                operation,
                status="COMPLETED",
                result={
                    "plugin_id": plugin_id,
                    "commit": ("upload:" + commit)
                    if (inputs.get("source") or "").startswith("upload:")
                    else commit,
                    "format": package_format,
                    "dropped_components": dropped or [],
                    "artifact_digest": scan_result["artifact_digest"],
                    "scan": self.service._public_scan(scan),
                    **(
                        {
                            "native_package": {
                                "schema_version": native_provider_packages.SCHEMA_VERSION,
                                "definition_revision": int(native_pin["definition_revision"]),
                                "package_sha256": str(native_pin["package_sha256"]),
                            }
                        }
                        if native_pin is not None
                        else {}
                    ),
                },
            )
        finally:
            source = inputs.get("source") or ""
            upload_id = source.partition(":")[2] if source.startswith("upload:") else ""
            uploads = stage_root / "uploads"
            if (
                re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    upload_id,
                )
                and not uploads.is_symlink()
            ):
                (uploads / f"{upload_id}.zip").unlink(missing_ok=True)
            pending_intent = extension_recovery.publication_path(profile).exists()
            if stage.exists() and not pending_intent:
                shutil.rmtree(stage, ignore_errors=True)
            if replacement.exists() and not pending_intent:
                shutil.rmtree(replacement, ignore_errors=True)

    @staticmethod
    def _backup_plugin(profile: Path, plugin_id: str, target: Path) -> None:
        import zipfile

        root = extension_policy.safe_child(profile, ".xnobrain", "extensions", "backups", plugin_id)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        extension_policy.normalize_plugin_bytecode(target)
        digest = extension_policy.tree_digest(target)
        backup = root / f"{digest}.zip"
        if backup.exists():
            return
        fd, temporary = tempfile.mkstemp(prefix=".plugin-backup-", dir=root)
        os.close(fd)
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(target.rglob("*")):
                    if path.is_symlink():
                        raise ServiceError(
                            "Plugin contains a symbolic link", status=409, code="plugin_unsafe"
                        )
                    if (
                        path.is_file()
                        and ".git" not in path.relative_to(target).parts
                        and "__pycache__" not in path.parts
                    ):
                        archive.write(path, path.relative_to(target).as_posix())
            os.chmod(temporary, 0o600)
            with open(temporary, "rb") as archive_file:
                os.fsync(archive_file.fileno())
            os.replace(temporary, backup)
            extension_recovery.sync_directory(root)
        finally:
            Path(temporary).unlink(missing_ok=True)
