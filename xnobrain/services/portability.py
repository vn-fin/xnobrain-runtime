"""Portable bundle API orchestration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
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
from .storage_budget import require_storage_growth
from .workspace_preview import WorkspacePreview, WorkspacePreviewError
from .workspace_upload import WorkspaceUploadError


class PortabilityServiceMixin:
    def export_bundle(self, body: Mapping[str, Any]) -> tuple[bytes, str]:
        return self.portability.export(body)

    def inspect_bundle(self, payload: bytes) -> dict[str, Any]:
        return self.portability.inspect(payload)

    def dry_run_bundle(self, payload: bytes) -> dict[str, Any]:
        return self.portability.dry_run(payload)

    def apply_bundle(self, payload: bytes) -> dict[str, Any]:
        result = self.portability.apply(payload)
        self.agents.sync_profiles_registry()
        self._cache.invalidate("agents")
        return result

    def start_bundle_export(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self.portability.start_export(body)

    def bundle_export_part(
        self, transfer_id: str, part_number: str
    ) -> tuple[bytes, dict[str, Any]]:
        return self.portability.read_export_part(transfer_id, part_number)

    def start_bundle_upload(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if body.get("purpose") == "profile-example":
            from .portability_examples import start_example_upload

            return start_example_upload(self.portability, body)
        self._require_agent_portability()
        return self.portability.start_upload(body)

    @staticmethod
    def _require_agent_portability() -> None:
        from ..feature_flags import FEATURE_AGENT_PORTABILITY, enabled

        if not enabled(FEATURE_AGENT_PORTABILITY):
            raise StoreError("agent portability is disabled", status=404, code="not_found")

    def put_bundle_upload_part(
        self, transfer_id: str, part_number: str, payload: bytes
    ) -> dict[str, Any]:
        return self.portability.put_upload_part(transfer_id, part_number, payload)

    def complete_bundle_upload(self, transfer_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self.portability.complete_upload(transfer_id, body)

    def validate_example_bundle_upload(self, transfer_id: str) -> dict[str, Any]:
        from .portability_examples import validate_example_upload

        return validate_example_upload(self.portability, transfer_id)

    def apply_bundle_upload(self, transfer_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        self._require_agent_portability()
        result = self.portability.apply_upload(transfer_id, body)
        self.agents.sync_profiles_registry()
        self._cache.invalidate("agents")
        return result

    def delete_bundle_transfer(self, kind: str, transfer_id: str) -> dict[str, Any]:
        return self.portability.delete_transfer(kind, transfer_id)


import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Iterable, Mapping
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

import yaml

from ..defaults import BRAIN_AGENT_ID
from ..repositories import FileRepository, StoreError

logger = logging.getLogger(__name__)

BUNDLE_FORMAT = "xnobrain-bundle"
BUNDLE_VERSION = 1
# Downloads retain their existing size. Raw upload bodies fit the staging
# ingress's verified 1 MiB limit; the archive itself remains file-backed.
CHUNK_SIZE = 512 * 1024
UPLOAD_CHUNK_SIZE = 1024 * 1024
MAX_COMPRESSED = 2 * 1024 * 1024 * 1024
MAX_EXPANDED = 8 * 1024 * 1024 * 1024
MAX_FILE_BYTES = 512 * 1024 * 1024
# Full workspace bundles can contain many complete agent profiles.
MAX_FILES = 100_000
MAX_SHAREABLE_FILES = 20_000
MAX_PATH_DEPTH = 32
TRANSFER_TTL_SECONDS = 24 * 60 * 60
ROOT_EXCLUDED_PARTS = {"profiles"}
SECRET_FILES = {".env", "auth.json", "credentials.env", "secrets.json", "tokens.json", "oauth.json"}
CODE_SUFFIXES = {".py", ".sh", ".js", ".ts", ".so", ".dll", ".dylib"}
SENSITIVE_KEY = re.compile(
    r"(?:api[_-]?key|secret|token|password|credential|authorization|cookie|oauth)", re.I
)
ENDPOINT_KEY = re.compile(r"^(?:api|base_url|endpoint|host|url)$", re.I)
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")
ENV_REFERENCE = re.compile(r"\$\{([A-Z][A-Z0-9_]{1,127})\}")
REDACTED = b"[REDACTED]"

SHAREABLE_REQUIRED = frozenset({"config.yaml", "state.db", "HERMES.md", "workspace/AGENTS.md"})
SHAREABLE_ROOT_AUTHORITY = frozenset({"profile.json", "permissions.json", "approvals.json"})
WORKFLOW_SNAPSHOT_KIND = "community-workflow-v1"
LEGACY_COMMUNITY_SNAPSHOT_KIND = "community-full-profile-v1"
ORGANIZATION_SNAPSHOT_KIND = "organization-agent-v1"
WORKFLOW_ALLOWED_ROOTS = frozenset(
    {"config.yaml", "agent.json", "HERMES.md", "SOUL.md", "AGENTS.md", "skills", "workspace"}
)
WORKFLOW_INSTRUCTION_PATHS = frozenset({"HERMES.md", "SOUL.md", "AGENTS.md", "workspace/AGENTS.md"})
WORKFLOW_EXCLUDED_PARTS = frozenset(
    {
        "memories",
        "memory",
        "sessions",
        "conversations",
        "conversation-runs",
        "transcripts",
        "history",
        "cron",
        "logs",
        "cache",
        "caches",
        ".cache",
        "transfers",
        "imports",
        "exports",
        "backups",
        "snapshots",
        "profiles",
        "agent-apps",
        "ui-assistance",
        "runtime-updates",
        ".xnobrain",
        ".git",
        "__pycache__",
        "node_modules",
        ".ssh",
        ".aws",
        "credentials",
        ".kube",
        ".gnupg",
        ".config",
    }
)
WORKFLOW_EXCLUDED_FILENAMES = frozenset(
    {
        "state.db",
        "state.db-wal",
        "state.db-shm",
        "memory.md",
        "user.md",
        "profile.json",
        "permissions.json",
        "approvals.json",
        "credentials.json",
        "token.json",
        "provider_bindings.json",
        "connections.json",
        "channels.json",
        "id_rsa",
        "id_ed25519",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".credentials",
        ".community-profile-owner.json",
        ".community-clone-receipt.json",
        ".portability-owner.json",
        ".organization-content-baseline.json",
    }
)
WORKFLOW_EXCLUDED_SUFFIXES = (
    ".sqlite",
    ".sqlite3",
    ".db",
    ".db-wal",
    ".db-shm",
    ".env",
    ".secret",
    ".secrets",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
)
WORKFLOW_FORBIDDEN_CONFIG_KEYS = frozenset(
    {
        "providers",
        "fallback_providers",
        "mcp_servers",
        "xnobrain_managed_mcp_servers",
        "platforms",
        "gateway",
        "channels",
        "connections",
        "provider_bindings",
        "tool_permissions",
        "permissions",
        "approved_tools",
    }
)
WORKFLOW_FORBIDDEN_MODEL_KEYS = frozenset(
    {
        "base_url",
        "assignment_id",
        "api_key",
        "provider",
        "selection_provider",
        "connection_id",
        "provider_id",
    }
)


class PortabilityService:
    """Export, validate, preview, and atomically install local profiles."""

    def __init__(self, repository: FileRepository, root_profile: str | Path | None = None):
        self.repository = repository
        self.root_profile = Path(
            root_profile or os.environ.get("HERMES_ROOT_PROFILE") or Path.home() / ".hermes"
        )
        from ..repositories.portability_tasks import PortabilityTaskStore

        self.task_store = PortabilityTaskStore(repository.data_dir)
        self.transfer_root = repository.data_dir / "transfers"
        self.upload_root = self.transfer_root / "uploads"
        self.export_root = self.transfer_root / "exports"
        for path in (self.upload_root, self.export_root):
            path.mkdir(parents=True, exist_ok=True, mode=0o750)
        self._cleanup_transfers()

    # Legacy whole-response endpoints stay compatible. New UI/API clients use
    # the transfer-session methods below so archive bytes are always chunked.
    def export(self, body: Mapping[str, Any]) -> tuple[bytes, str]:
        require_storage_growth()
        descriptor, name = tempfile.mkstemp(
            prefix=".bundle-", suffix=".zip", dir=self.transfer_root
        )
        os.close(descriptor)
        temporary = Path(name)
        try:
            metadata = self._export_to_path(body, temporary)
            return temporary.read_bytes(), metadata["filename"]
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def owner_record(context: Any) -> dict[str, str]:
        return {
            "subject": str(getattr(context, "subject", "") or ""),
            "tenant_id": str(getattr(context, "tenant_id", "") or ""),
            "organization_id": str(getattr(context, "organization_id", "") or ""),
        }

    def _sole_personal_owner(self, owner_path: Path, expected: Mapping[str, str]) -> bool:
        """Whether an unmarked agent can only belong to the verified caller.

        Agents built by Brain, imported from a file or cloned from the system
        library carry no owner marker. In a personal workspace Control routes
        snapshot requests only to the caller's own machine, so the agent is the
        caller's unless a marker here names somebody else. A marker that exists
        but cannot be read is never treated as missing.
        """
        if os.getenv("RUNTIME_WORKSPACE_OWNER_KIND", "").strip().lower() == "organization":
            return False
        if not expected["subject"] or expected["organization_id"]:
            return False
        if os.path.lexists(owner_path):
            return False
        for marker in self.repository.profiles_root.glob("*/.community-profile-owner.json"):
            try:
                record = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if not isinstance(record, dict) or record.get("subject") != expected["subject"]:
                return False
        return True

    def export_shareable(
        self,
        agent_id: str,
        target: Path,
        *,
        owner: Any,
        organization: bool = False,
        legacy_full_profile: bool = False,
    ) -> dict[str, Any]:
        """Export only a profile with a durable matching verified owner."""
        self.repository._id(agent_id, "agent id")
        if agent_id == BRAIN_AGENT_ID:
            raise StoreError("snapshot owner is unavailable", status=403, code="permission_denied")
        owner_path = self.repository.profile_path(agent_id) / ".community-profile-owner.json"
        try:
            stored = json.loads(owner_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stored = None
        expected = self.owner_record(owner)
        if organization and stored is None and self._sole_personal_owner(owner_path, expected):
            stored = expected
        if organization and isinstance(stored, dict):
            # Control authorizes an organization pull through the delegation
            # grant and the owner's consent. The caller's identity organization
            # claim is not part of that grant, so only the owner must match.
            stored = {**stored, "organization_id": expected["organization_id"]}
        if not expected["subject"] or stored != expected:
            raise StoreError("snapshot owner is unavailable", status=403, code="permission_denied")
        try:
            return self._export_to_path(
                {"agent_ids": [agent_id]},
                target,
                shareable=True,
                organization=organization,
                legacy_full_profile=legacy_full_profile,
            )
        except Exception:
            target.unlink(missing_ok=True)
            raise

    def apply_shareable_file(
        self,
        path: Path,
        *,
        operation_id: str,
        digest: str,
        recipient: str,
        organization: bool = False,
        refresh_target: str | None = None,
        expected_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Install a content snapshot only with this Runtime's Router binding."""
        require_storage_growth()
        from ..integrations.llm_router_support import LLM_ROUTER_API_BASE_URL

        if not LLM_ROUTER_API_BASE_URL:
            raise StoreError("receiving Router URL is unavailable", code="router_unavailable")
        if (
            len(recipient) > 512
            or len(recipient.split("\x00")) != 3
            or not recipient.split("\x00", 1)[0]
        ):
            raise StoreError(
                "verified clone recipient required", status=403, code="permission_denied"
            )
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or self._hash_file(path) != digest:
            raise StoreError("snapshot digest mismatch", code="invalid_bundle_checksum")
        archive, files, _ = self._validated_archive_file(path, max_files=MAX_SHAREABLE_FILES)
        with archive:
            manifest = json.loads(archive.read("manifest.json"))
            agents = manifest.get("agents")
            snapshot_kind = manifest.get("snapshot_kind")
            allowed_kinds = (
                {ORGANIZATION_SNAPSHOT_KIND}
                if organization
                else {WORKFLOW_SNAPSHOT_KIND, LEGACY_COMMUNITY_SNAPSHOT_KIND}
            )
            if (
                snapshot_kind not in allowed_kinds
                or not isinstance(agents, list)
                or len(agents) != 1
                or not isinstance(agents[0], Mapping)
                or manifest.get("teams")
            ):
                raise StoreError("not a shareable profile snapshot", code="invalid_bundle")
            is_workflow = snapshot_kind == WORKFLOW_SNAPSHOT_KIND
            if not isinstance(manifest.get("file_inventory"), dict) or not isinstance(
                manifest.get("excluded_paths"), list
            ):
                raise StoreError("snapshot inventory is missing", code="invalid_bundle")
            agent_id = self.repository._id(agents[0].get("id"), "agent id")
            prefix = f"profiles/{agent_id}/"
            for name in files:
                if name not in {"manifest.json", "checksums.json"} and (
                    not name.startswith(prefix)
                    or self._shareable_excluded(Path(name[len(prefix) :]))
                    or (organization and self._organization_excluded(Path(name[len(prefix) :])))
                    or (is_workflow and self._workflow_excluded(Path(name[len(prefix) :])))
                ):
                    raise StoreError("snapshot contains local authority", code="invalid_bundle")
            expected = {name: files[name] for name in files if name.startswith(prefix)}
            relative_names = {name[len(prefix) :] for name in expected}
            if is_workflow or organization:
                if "config.yaml" not in relative_names:
                    raise StoreError(
                        "snapshot is missing required agent config (config.yaml)",
                        code="invalid_bundle",
                    )
                if not (WORKFLOW_INSTRUCTION_PATHS & relative_names):
                    raise StoreError(
                        "snapshot is missing required agent instructions (HERMES.md, SOUL.md, or AGENTS.md)",
                        code="invalid_bundle",
                    )
            else:
                if not SHAREABLE_REQUIRED <= relative_names:
                    raise StoreError(
                        "snapshot is missing required profile data", code="invalid_bundle"
                    )
            checksums = json.loads(archive.read("checksums.json"))
            if manifest["file_inventory"] != {name: checksums[name] for name in expected}:
                raise StoreError(
                    "snapshot inventory does not match checksums", code="invalid_bundle"
                )
            excluded_paths = manifest["excluded_paths"]
            if len(excluded_paths) != len(set(excluded_paths)):
                raise StoreError("snapshot exclusions are invalid", code="invalid_bundle")
            for excluded in excluded_paths:
                if (
                    not isinstance(excluded, str)
                    or not excluded.startswith(prefix)
                    or excluded in files
                    or ".." in PurePosixPath(excluded).parts
                    or len(PurePosixPath(excluded).parts) > MAX_PATH_DEPTH
                ):
                    raise StoreError("snapshot exclusions are invalid", code="invalid_bundle")
            if set(excluded_paths) & set(expected):
                raise StoreError("snapshot exclusions are invalid", code="invalid_bundle")
            try:
                config = yaml.safe_load(archive.read(f"{prefix}config.yaml")) or {}
            except yaml.YAMLError as error:
                raise StoreError("invalid snapshot config", code="invalid_bundle") from error
            if not isinstance(config, Mapping) or self._sanitize_value(config) != config:
                raise StoreError("snapshot contains publisher configuration", code="invalid_bundle")
            if "providers" in config or "fallback_providers" in config or "mcp_servers" in config:
                raise StoreError("snapshot contains provider authority", code="invalid_bundle")
            if is_workflow and (WORKFLOW_FORBIDDEN_CONFIG_KEYS & set(config.keys())):
                raise StoreError("snapshot contains provider authority", code="invalid_bundle")
            model = config.get("model")
            if isinstance(model, Mapping) and any(
                key in model
                for key in (
                    WORKFLOW_FORBIDDEN_MODEL_KEYS
                    if is_workflow
                    else ("base_url", "assignment_id", "api_key")
                )
            ):
                raise StoreError("snapshot contains router authority", code="invalid_bundle")
        if refresh_target:
            if not organization:
                raise StoreError("refresh requires organization bundle", code="invalid_bundle")
            from .portability_organization import refresh_organization_profile

            return refresh_organization_profile(
                self,
                path,
                refresh_target,
                agent_id,
                operation_id,
                digest,
                recipient,
                expected_fingerprint,
            )
        self.repository._id(operation_id, "clone operation id")
        # Deterministic target and a marker staged before rename close the
        target_id = (
            f"clone-{hashlib.sha256((recipient + chr(0) + operation_id).encode()).hexdigest()[:32]}"
        )
        lock_path = self.repository.data_dir / ".community-clone.lock"
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            target = self.repository.profile_path(target_id)
            marker = target / ".community-clone-receipt.json"
            if target.is_symlink():
                raise StoreError("clone target is unsafe", status=409, code="clone_conflict")
            if target.exists():
                try:
                    receipt = json.loads(marker.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raise StoreError(
                        "clone target requires recovery", status=409, code="clone_conflict"
                    ) from None
                if receipt != {
                    "operation_id": operation_id,
                    "digest": digest,
                    "source_id": agent_id,
                    "recipient": recipient,
                }:
                    raise StoreError("clone operation conflicts", status=409, code="clone_conflict")
                return {"agent_id_mappings": {agent_id: target_id}, "sha256": digest}
            return self.apply_file(
                path,
                {},
                clone=True,
                clone_target_id=target_id,
                clone_receipt={
                    "operation_id": operation_id,
                    "digest": digest,
                    "source_id": agent_id,
                    "recipient": recipient,
                },
            )
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def inspect(self, payload: bytes) -> dict[str, Any]:
        return self._with_payload(payload, self.inspect_file)

    def dry_run(self, payload: bytes) -> dict[str, Any]:
        return self._with_payload(payload, self.dry_run_file)

    def apply(self, payload: bytes, environment: Mapping[str, str] | None = None) -> dict[str, Any]:
        require_storage_growth()
        return self._with_payload(payload, lambda path: self.apply_file(path, environment or {}))

    def start_export(self, body: Mapping[str, Any]) -> dict[str, Any]:
        require_storage_growth()
        transfer_id = uuid.uuid4().hex
        directory = self.export_root / transfer_id
        directory.mkdir(mode=0o750)
        try:
            metadata = self._export_to_path(body, directory / "bundle.zip")
            metadata.update({"export_id": transfer_id, "chunk_size": CHUNK_SIZE})
            metadata["total_parts"] = self._part_count(metadata["size"])
            self.repository.atomic_json(directory / "metadata.json", metadata)
            return metadata
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def read_export_part(self, transfer_id: Any, part_number: Any) -> tuple[bytes, dict[str, Any]]:
        directory = self._transfer_dir(self.export_root, transfer_id)
        metadata = self._read_metadata(directory)
        number = self._part_number(part_number, metadata["total_parts"])
        with (directory / "bundle.zip").open("rb") as file:
            file.seek(number * CHUNK_SIZE)
            payload = file.read(CHUNK_SIZE)
        return payload, metadata

    def start_upload(self, body: Mapping[str, Any], *, example: bool = False) -> dict[str, Any]:
        require_storage_growth()
        filename = Path(str(body.get("filename") or "profile.zip")).name
        size = int(body.get("size") or 0)
        if size <= 0 or (not example and size > MAX_COMPRESSED):
            raise StoreError("bundle size is invalid", code="invalid_bundle")
        expected_sha = str(body.get("sha256") or "").strip().lower()
        if expected_sha and not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise StoreError("bundle checksum is invalid", code="invalid_bundle")
        transfer_id = uuid.uuid4().hex
        directory = self.upload_root / transfer_id
        (directory / "parts").mkdir(parents=True, mode=0o750)
        metadata = {
            "upload_id": transfer_id,
            "filename": filename,
            "size": size,
            "sha256": expected_sha,
            "chunk_size": UPLOAD_CHUNK_SIZE,
            "total_parts": (size + UPLOAD_CHUNK_SIZE - 1) // UPLOAD_CHUNK_SIZE,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "complete": False,
        }
        if example:
            metadata["purpose"] = "profile-example"
        self.repository.atomic_json(directory / "metadata.json", metadata)
        logger.info(
            "bundle upload started upload_id=%s compressed_bytes=%d parts=%d max_files=%d",
            transfer_id,
            size,
            metadata["total_parts"],
            MAX_FILES,
        )
        return metadata

    @contextmanager
    def _upload_access(self, transfer_id: Any, *, shared: bool = False, allow_pinned: bool = False):
        with ExitStack() as locks:
            with self.task_store.publication_lock():
                directory = self._transfer_dir(self.upload_root, transfer_id)
                if not allow_pinned and self.task_store.pinned(directory.name):
                    raise StoreError("Upload is in use", status=409, code="transfer_in_use")
                locks.enter_context(self.task_store.upload_lock(directory, shared=shared))
            # Incomplete uploads cannot be pinned. Completed uploads are immutable;
            # complete_upload returns their receipt and PUT rejects them.
            yield directory

    def put_upload_part(self, transfer_id: Any, part_number: Any, payload: bytes) -> dict[str, Any]:
        require_storage_growth()
        started = time.monotonic()
        with self._upload_access(transfer_id, shared=True):
            acquired = time.monotonic()
            result = self._put_upload_part_unpinned(transfer_id, part_number, payload)
        elapsed = time.monotonic() - started
        if elapsed >= 0.1:
            logger.info(
                "bundle part persisted upload_id=%s part=%d bytes=%d "
                "lock_wait_seconds=%.3f write_seconds=%.3f",
                result["upload_id"],
                result["part_number"],
                result["size"],
                acquired - started,
                time.monotonic() - acquired,
            )
        return result

    def _put_upload_part_unpinned(
        self, transfer_id: Any, part_number: Any, payload: bytes
    ) -> dict[str, Any]:
        directory = self._transfer_dir(self.upload_root, transfer_id)
        metadata = self._read_metadata(directory)
        if metadata.get("complete"):
            raise StoreError("upload is already complete", status=409, code="upload_complete")
        number = self._part_number(part_number, metadata["total_parts"])
        chunk_size = metadata["chunk_size"]
        expected = chunk_size
        if number == metadata["total_parts"] - 1:
            expected = metadata["size"] - number * chunk_size
        if len(payload) != expected:
            raise StoreError("upload part size is invalid", code="invalid_upload_part")
        path = directory / "parts" / f"{number:08d}.part"
        self.task_store.write_upload_part(path, payload)
        return {
            "upload_id": metadata["upload_id"],
            "part_number": number,
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }

    def complete_upload(self, transfer_id: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        require_storage_growth()
        with self._upload_access(transfer_id, allow_pinned=True):
            return self._complete_upload_locked(transfer_id, body)

    def _complete_upload_locked(self, transfer_id: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        directory = self._transfer_dir(self.upload_root, transfer_id)
        metadata = self._read_metadata(directory)
        if metadata.get("complete") and (directory / "bundle.zip").is_file():
            return metadata
        started = time.monotonic()
        stage = "assembly"
        logger.info(
            "bundle upload completion started upload_id=%s compressed_bytes=%d parts=%d",
            metadata["upload_id"],
            metadata["size"],
            metadata["total_parts"],
        )
        target = directory / "bundle.zip"
        digest = hashlib.sha256()
        total = 0
        descriptor, temporary = tempfile.mkstemp(prefix=".bundle.", dir=directory)
        try:
            with os.fdopen(descriptor, "wb") as output:
                for number in range(metadata["total_parts"]):
                    part = directory / "parts" / f"{number:08d}.part"
                    if not part.is_file():
                        raise StoreError(
                            f"upload part {number} is missing", code="missing_upload_part"
                        )
                    with part.open("rb") as source:
                        while chunk := source.read(1024 * 1024):
                            output.write(chunk)
                            digest.update(chunk)
                            total += len(chunk)
                output.flush()
                os.fsync(output.fileno())
            requested = str(body.get("sha256") or metadata.get("sha256") or "").strip().lower()
            actual = digest.hexdigest()
            if total != metadata["size"] or (requested and requested != actual):
                raise StoreError(
                    "merged bundle checksum is invalid", code="invalid_bundle_checksum"
                )
            os.replace(temporary, target)
        except Exception as error:
            logger.warning(
                "bundle upload completion failed upload_id=%s stage=%s error_code=%s "
                "error_type=%s elapsed_seconds=%.2f",
                metadata["upload_id"],
                stage,
                error.code if isinstance(error, StoreError) else "unexpected_error",
                type(error).__name__,
                time.monotonic() - started,
            )
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise
        try:
            stage = "preview"
            preview = self.dry_run_file(
                target, example=metadata.get("purpose") == "profile-example"
            )
            stage = "persistence"
            metadata.update({"complete": True, "sha256": digest.hexdigest(), "preview": preview})
            self.repository.atomic_json(directory / "metadata.json", metadata)
            shutil.rmtree(directory / "parts", ignore_errors=True)
        except Exception as error:
            logger.warning(
                "bundle upload completion failed upload_id=%s stage=%s error_code=%s "
                "error_type=%s elapsed_seconds=%.2f",
                metadata["upload_id"],
                stage,
                error.code if isinstance(error, StoreError) else "unexpected_error",
                type(error).__name__,
                time.monotonic() - started,
            )
            raise
        inspection = preview.get("inspection", {})
        logger.info(
            "bundle upload preview completed upload_id=%s files=%s expanded_bytes=%s "
            "elapsed_seconds=%.2f",
            metadata["upload_id"],
            inspection.get("files"),
            inspection.get("expanded_bytes"),
            time.monotonic() - started,
        )
        return metadata

    def apply_upload(self, transfer_id: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        require_storage_growth()
        with self.task_store.publication_lock():
            if self.task_store.pinned(str(transfer_id)):
                raise StoreError("Upload is in use", status=409, code="transfer_in_use")
            directory = self._transfer_dir(self.upload_root, transfer_id)
            with self.task_store.upload_lock(directory):
                return self._apply_upload_unpinned(transfer_id, body)

    def _apply_upload_unpinned(self, transfer_id: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        directory = self._transfer_dir(self.upload_root, transfer_id)
        metadata = self._read_metadata(directory)
        if not metadata.get("complete") or not (directory / "bundle.zip").is_file():
            raise StoreError("upload is not complete", status=409, code="upload_incomplete")
        environment = body.get("environment") or {}
        if not isinstance(environment, Mapping):
            raise StoreError("environment must be an object", code="invalid_environment")
        report = self.apply_file(
            directory / "bundle.zip",
            environment,
            example=metadata.get("purpose") == "profile-example",
        )
        shutil.rmtree(directory, ignore_errors=True)
        return report

    def delete_transfer(self, kind: str, transfer_id: Any) -> dict[str, Any]:
        with self.task_store.publication_lock():
            if kind == "upload" and self.task_store.pinned(str(transfer_id)):
                raise StoreError("Upload is in use", status=409, code="transfer_in_use")
            return self._delete_transfer(kind, transfer_id)

    def _delete_transfer(self, kind: str, transfer_id: Any) -> dict[str, Any]:
        root = self.upload_root if kind == "upload" else self.export_root
        directory = self._transfer_dir(root, transfer_id)
        lock = self.task_store.upload_lock(directory) if kind == "upload" else nullcontext()
        with lock:
            shutil.rmtree(directory)
        return {"deleted": True, "transfer_id": directory.name}

    def inspect_file(self, path: Path, *, example: bool = False) -> dict[str, Any]:
        archive, files, expanded = self._validated_archive_file(path, example=example)
        with archive:
            manifest = json.loads(archive.read("manifest.json"))
        return {
            "manifest": manifest,
            "files": len(files),
            "expanded_bytes": expanded,
            "warnings": [],
        }

    def dry_run_file(self, path: Path, *, example: bool = False) -> dict[str, Any]:
        inspection = self.inspect_file(path, example=example)
        manifest = inspection["manifest"]
        collisions = [
            item["id"]
            for item in manifest.get("agents", [])
            if (
                self.root_profile.exists()
                if item["id"] == BRAIN_AGENT_ID
                else self.repository.profile_path(item["id"]).exists()
            )
        ]
        team_collisions = []
        for item in manifest.get("teams", []):
            try:
                self.repository.get_team(item["id"])
                team_collisions.append(item["id"])
            except StoreError as error:
                if error.status != 404:
                    raise
        with ZipFile(path) as archive:
            names = archive.namelist()
        required = sorted(
            {
                str(item)
                for item in manifest.get("required_environment", [])
                if ENV_NAME.fullmatch(str(item))
            }
        )
        available = self._default_environment()
        return {
            "inspection": inspection,
            "collisions": collisions,
            "approval_resets": len(manifest.get("agents", [])),
            "paused_cron_jobs": sum(
                1 for name in names if "/cron/jobs/" in name and name.endswith((".yaml", ".yml"))
            ),
            "providers_reset": len(manifest.get("agents", [])),
            "quarantined_code": [
                name for name in names if PurePosixPath(name).suffix.lower() in CODE_SUFFIXES
            ],
            "storage_required": inspection["expanded_bytes"],
            "team_collisions": team_collisions,
            "missing_environment": [name for name in required if not available.get(name)],
            "credentials_source": "default_profile",
        }

    def apply_file(
        self,
        path: Path,
        environment: Mapping[str, str],
        *,
        clone: bool = False,
        clone_target_id: str | None = None,
        clone_receipt: Mapping[str, str] | None = None,
        example: bool = False,
    ) -> dict[str, Any]:
        preview = self.dry_run_file(path, example=example)
        manifest = preview["inspection"]["manifest"]
        allowed_environment = set(preview["missing_environment"])
        supplied = self._validate_environment(environment, allowed_environment)
        imports_root = self.repository.data_dir / "imports"
        imports_root.mkdir(parents=True, exist_ok=True, mode=0o750)
        stage = Path(tempfile.mkdtemp(prefix=".bundle-", dir=imports_root))
        installed: list[Path] = []
        mappings: dict[str, str] = {}
        team_mappings: dict[str, str] = {}
        disabled_members = 0
        try:
            with ZipFile(path) as archive:
                for source in manifest.get("agents", []):
                    source_id = self.repository._id(source.get("id"), "agent id")
                    target_id = (
                        clone_target_id or self._available_clone_id(source_id)
                        if clone
                        else self._available_profile_id(source_id)
                    )
                    mappings[source_id] = target_id
                    target_stage = stage / "profiles" / target_id
                    prefix = f"profiles/{source_id}/"
                    for info in archive.infolist():
                        if not info.filename.startswith(prefix) or info.is_dir():
                            continue
                        relative = PurePosixPath(info.filename[len(prefix) :])
                        destination = target_stage.joinpath(*relative.parts)
                        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
                        with (
                            archive.open(info) as input_file,
                            destination.open("xb") as output_file,
                        ):
                            shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                    if clone and (target_stage / "state.db").exists():
                        self._validate_shareable_database(
                            target_stage / "state.db", detach_identity=True
                        )
                    elif example and (target_stage / "state.db").is_file():
                        from .portability_examples import detach_example_history

                        detach_example_history(target_stage / "state.db", target_id)
                    self._reset_imported_profile(target_stage, supplied, clone=clone)
                    self._reset_imported_identity(
                        target_stage,
                        source_id=source_id,
                        target_id=target_id,
                    )
                    if clone_receipt is not None:
                        subject, tenant, organization = clone_receipt["recipient"].split("\x00", 2)
                        self.repository.atomic_json(
                            target_stage / ".community-profile-owner.json",
                            {
                                "subject": subject,
                                "tenant_id": tenant,
                                "organization_id": organization,
                            },
                        )
                    if clone_receipt is not None:
                        self.repository.atomic_json(
                            target_stage / ".community-clone-receipt.json", dict(clone_receipt)
                        )
                    final = self.repository.profile_path(target_id)
                    if clone_receipt is not None and organization:
                        from .portability_organization import save_content_baseline

                        save_content_baseline(self.repository, target_stage)
                    final.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
                    os.replace(target_stage, final)
                    installed.append(final)

                for source in manifest.get("teams", []):
                    source_id = self.repository._id(source.get("id"), "team id")
                    name = f"teams/{source_id}.yaml"
                    if name not in archive.namelist():
                        continue
                    team = yaml.safe_load(archive.read(name)) or {}
                    target_id = self._available_team_id(source_id)
                    team_mappings[source_id] = target_id
                    team["id"] = target_id
                    team["orchestrator_id"] = mappings.get(
                        str(team.get("orchestrator_id") or ""),
                        str(team.get("orchestrator_id") or ""),
                    )
                    team["synthesis_agent_id"] = mappings.get(
                        str(team.get("synthesis_agent_id") or ""),
                        str(team.get("synthesis_agent_id") or team.get("orchestrator_id") or ""),
                    )
                    for member in team.get("members", []):
                        old = str(member.get("agent_id") or "")
                        if old in mappings:
                            member["agent_id"] = mappings[old]
                        else:
                            member["enabled"] = False
                            member["diagnostic"] = (
                                f"Profile {old or 'unknown'} was not included in the imported snapshot."
                            )
                            disabled_members += 1
                    for step in team.get("workflow", []):
                        old = str(step.get("agent_id") or "")
                        if old in mappings:
                            step["agent_id"] = mappings[old]
                    self.repository.put_team(team)
            return {
                "export_id": manifest["export_id"],
                "agent_id_mappings": mappings,
                "team_id_mappings": team_mappings,
                "disabled_team_members": disabled_members,
                "paused_cron_jobs": preview["paused_cron_jobs"],
                "approval_resets": preview["approval_resets"],
                "providers_reset": preview["providers_reset"],
                "quarantined_code": preview["quarantined_code"],
                "credentials_source": "default_profile",
                "environment_filled": sorted(supplied),
                "warnings": [],
            }
        except Exception:
            for installed_path in reversed(installed):
                if (
                    installed_path.is_dir()
                    and installed_path.parent == self.repository.profiles_root
                ):
                    shutil.rmtree(installed_path)
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _export_to_path(
        self,
        body: Mapping[str, Any],
        target: Path,
        *,
        shareable: bool = False,
        organization: bool = False,
        legacy_full_profile: bool = False,
    ) -> dict[str, Any]:
        workflow = shareable and not organization and not legacy_full_profile
        requested_team_ids = list(
            dict.fromkeys(
                str(item).strip() for item in body.get("team_ids", []) if str(item).strip()
            )
        )
        selected_teams: list[dict[str, Any]] = []
        team_agents: list[str] = []
        for team_id in requested_team_ids:
            team = self.repository.get_team(team_id)
            selected_teams.append(team)
            team_agents.extend(
                [
                    str(team.get("orchestrator_id") or ""),
                    str(team.get("synthesis_agent_id") or ""),
                    *(str(member.get("agent_id") or "") for member in team.get("members", [])),
                    *(str(step.get("agent_id") or "") for step in team.get("workflow", [])),
                ]
            )
        agent_ids = list(
            dict.fromkeys(
                str(item).strip()
                for item in [*(body.get("agent_ids", []) or []), *team_agents]
                if str(item).strip()
            )
        )
        if shareable and (len(agent_ids) != 1 or requested_team_ids):
            raise StoreError("shareable snapshot requires one agent", code="invalid_bundle")
        if not agent_ids and not requested_team_ids:
            raise StoreError("at least one agent or team is required")
        # Portability exports the complete selected profile. The historical
        # include_conversations knob is accepted for compatibility but does
        # not strip agent-owned state or SQLite history.
        include_conversations = bool(body.get("include_conversations", False))
        export_id = uuid.uuid4().hex
        created_at = datetime.now(timezone.utc).isoformat()
        agents: list[dict[str, Any]] = []
        entries: list[tuple[str, Path]] = []
        required_environment: set[str] = set()
        secrets = self._known_secret_values()
        if legacy_full_profile and shareable and not organization:
            secrets = set()
        excluded_paths: list[str] = []
        snapshot_conversations = 0

        for agent_id in agent_ids:
            profile = (
                self.root_profile
                if agent_id == BRAIN_AGENT_ID
                else self.repository.profile_path(agent_id)
            )
            if not profile.is_dir() or (shareable and profile.is_symlink()):
                raise StoreError(f"agent not found: {agent_id}", status=404, code="not_found")
            if workflow and any(
                (profile / name).is_symlink()
                for name in ("config.yaml", "agent.json", "HERMES.md", "SOUL.md", "AGENTS.md")
            ):
                raise StoreError("agent contains a symlink", code="invalid_bundle")
            agents.append(self._metadata(profile, agent_id))
            if shareable:
                agents[-1] = {
                    key: value
                    for key, value in agents[-1].items()
                    if key in {"id", "name", "display_name", "title"}
                }
            config_path = profile / "config.yaml"
            if config_path.is_file():
                required_environment.update(self._required_environment(config_path))
            secrets.update(self._credential_values(profile))
            if shareable and not config_path.is_file():
                raise StoreError(
                    "agent config (config.yaml) is required",
                    code="invalid_agent_profile",
                )
            if workflow or organization:
                if shareable and not any(
                    (profile / name).is_file() for name in WORKFLOW_INSTRUCTION_PATHS
                ):
                    raise StoreError(
                        "required agent instructions (HERMES.md, SOUL.md, or AGENTS.md) are missing",
                        code="invalid_agent_profile",
                    )
            else:
                if shareable and not all(
                    (profile / required).is_file() for required in SHAREABLE_REQUIRED
                ):
                    raise StoreError(
                        "required agent guidance or history is missing",
                        code="invalid_agent_profile",
                    )
            managed_subtrees = self._managed_subtrees(profile)
            for item in profile.rglob("*"):
                relative = item.relative_to(profile)
                if (
                    workflow
                    and item.is_symlink()
                    and relative.parts
                    and relative.parts[0] in WORKFLOW_ALLOWED_ROOTS
                ):
                    raise StoreError("agent contains a symlink", code="invalid_bundle")
                if (
                    not self._portable(
                        relative,
                        include_conversations,
                        root_profile=agent_id == BRAIN_AGENT_ID,
                        managed_subtrees=managed_subtrees,
                    )
                    or (shareable and self._shareable_excluded(relative))
                    or (organization and self._organization_excluded(relative))
                    or (workflow and self._workflow_excluded(relative))
                ):
                    if shareable and not workflow and item.is_file():
                        excluded_paths.append(f"profiles/{agent_id}/{relative.as_posix()}")
                    continue
                if item.is_symlink():
                    if shareable:
                        raise StoreError("agent contains a symlink", code="invalid_bundle")
                    continue
                if item.is_dir():
                    continue
                if not item.is_file() or (shareable and item.stat().st_nlink != 1):
                    if shareable:
                        raise StoreError(
                            "agent contains unsupported profile content", code="invalid_bundle"
                        )
                    continue
                if relative.name in {"state.db-wal", "state.db-shm"} and relative.parent == Path(
                    "."
                ):
                    if shareable and not workflow:
                        excluded_paths.append(f"profiles/{agent_id}/{relative.as_posix()}")
                    continue
                entries.append((f"profiles/{agent_id}/{relative.as_posix()}", item))
            if shareable and (
                len(entries) + (0 if workflow else len(excluded_paths)) > MAX_SHAREABLE_FILES - 2
            ):
                raise StoreError("too many profile files", code="invalid_bundle")
            self._validate_file_count(len(entries) + 2)
            if (
                legacy_full_profile
                and shareable
                and not organization
                and not any(name == f"profiles/{agent_id}/state.db" for name, _ in entries)
            ):
                raise StoreError("agent history database is required", code="invalid_bundle")

        selected = set(agent_ids)
        teams: list[dict[str, str]] = []
        team_payloads: list[tuple[str, bytes]] = []
        team_rows = (
            []
            if shareable
            else (selected_teams if requested_team_ids else self.repository.list_teams())
        )
        for team in team_rows:
            if not requested_team_ids and str(team.get("orchestrator_id") or "") not in selected:
                continue
            team_id = str(team.get("id") or "")
            if team_id:
                # Local publication ownership belongs to the durable journal,
                # never to a portable snapshot or a destination workspace.
                team = {key: value for key, value in team.items() if key != "_portability_task_id"}
                teams.append({"id": team_id, "name": str(team.get("name") or team_id)})
                team_payloads.append(
                    (f"teams/{team_id}.yaml", yaml.safe_dump(team, sort_keys=False).encode())
                )

        self._validate_file_count(len(entries) + len(team_payloads) + 2)
        manifest = {
            "format": BUNDLE_FORMAT,
            "version": BUNDLE_VERSION,
            "source_version": "0.2.0",
            "created_at": created_at,
            "export_id": export_id,
            "agents": agents,
            "teams": teams,
            "included": ["workflow_assets"] if workflow else ["profile_directory"],
            "required_capabilities": [],
            "required_environment": [] if shareable else sorted(required_environment),
            "credentials_included": False,
        }
        if shareable:
            manifest["snapshot_kind"] = (
                ORGANIZATION_SNAPSHOT_KIND
                if organization
                else (
                    LEGACY_COMMUNITY_SNAPSHOT_KIND
                    if legacy_full_profile
                    else WORKFLOW_SNAPSHOT_KIND
                )
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        expanded_written = 0
        checksums: dict[str, dict[str, Any]] = {}
        redact_secrets = (
            set() if (legacy_full_profile and shareable and not organization) else secrets
        )
        with ZipFile(target, "w", ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            if not shareable:
                manifest_payload = (json.dumps(manifest, indent=2) + "\n").encode()
                checksums["manifest.json"] = self._write_zip_payload(
                    archive, "manifest.json", manifest_payload, secrets
                )
            for name, source in sorted(entries):
                if source.name.lower() in SECRET_FILES:
                    if not shareable:
                        checksums[name] = self._write_zip_payload(
                            archive, name, REDACTED + b"\n", secrets
                        )
                    continue
                elif source.name == "config.yaml":
                    payload = self._sanitized_config(source)
                    if shareable:
                        config = yaml.safe_load(payload) or {}
                        if not isinstance(config, dict):
                            raise StoreError("agent config is invalid", code="invalid_bundle")
                        config.pop("mcp_servers", None)
                        config.pop("xnobrain_managed_mcp_servers", None)
                        config.pop("providers", None)
                        config.pop("fallback_providers", None)
                        config.pop("tool_permissions", None)
                        config.pop("permissions", None)
                        config.pop("approved_tools", None)
                        if workflow:
                            for forbidden_key in WORKFLOW_FORBIDDEN_CONFIG_KEYS:
                                config.pop(forbidden_key, None)
                        if isinstance(config.get("cron"), dict):
                            config["cron"]["enabled"] = False
                        if isinstance(config.get("mcp"), dict):
                            config["mcp"]["enabled"] = False
                        model = config.get("model")
                        if isinstance(model, dict):
                            model.pop("assignment_id", None)
                            model.pop("base_url", None)
                            model.pop("api_key", None)
                            if workflow:
                                for forbidden_model_key in WORKFLOW_FORBIDDEN_MODEL_KEYS:
                                    model.pop(forbidden_model_key, None)
                        payload = yaml.safe_dump(config, sort_keys=False).encode()
                    checksums[name] = self._write_zip_payload(
                        archive, name, payload, redact_secrets
                    )
                elif shareable and source.name == "agent.json" and source.parent == profile:
                    try:
                        metadata = json.loads(source.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as error:
                        raise StoreError(
                            "agent metadata is invalid", code="invalid_bundle"
                        ) from error
                    if not isinstance(metadata, dict):
                        raise StoreError("agent metadata is invalid", code="invalid_bundle")
                    metadata = {
                        key: value
                        for key, value in metadata.items()
                        if key in {"name", "profile_name", "display_name", "title", "description"}
                    }
                    checksums[name] = self._write_zip_payload(
                        archive, name, json.dumps(metadata).encode(), redact_secrets
                    )
                elif name.endswith("/state.db") and name.count("/") == 2:
                    with tempfile.TemporaryDirectory(dir=self.transfer_root) as staging:
                        snapshot = Path(staging) / "state.db"
                        self._backup_state_db(source, snapshot)
                        if shareable:
                            self._validate_shareable_database(snapshot)
                            snapshot_conversations = self._conversation_count(snapshot)
                        else:
                            self._reject_database_secrets(snapshot, secrets)
                        checksums[name] = self._write_zip_file(archive, name, snapshot, set())
                else:
                    checksums[name] = self._write_zip_file(archive, name, source, redact_secrets)
                if shareable:
                    expanded_written += checksums[name]["size"]
                    if len(checksums) > MAX_SHAREABLE_FILES - 2 or expanded_written > MAX_EXPANDED:
                        raise StoreError(
                            "snapshot expansion limits exceeded", code="invalid_bundle"
                        )
            for name, payload in sorted(team_payloads):
                checksums[name] = self._write_zip_payload(archive, name, payload, secrets)
            if shareable:
                manifest["file_inventory"] = dict(sorted(checksums.items()))
                manifest["excluded_paths"] = sorted(set(excluded_paths))
                manifest["category_counts"] = (
                    self._workflow_category_counts(checksums)
                    if workflow
                    else self._shareable_category_counts(checksums)
                )
                manifest_payload = (json.dumps(manifest, indent=2) + "\n").encode()
                if len(manifest_payload) > 4 * 1024 * 1024:
                    raise StoreError("snapshot manifest is too large", code="invalid_bundle")
                checksums["manifest.json"] = self._write_zip_payload(
                    archive, "manifest.json", manifest_payload, set()
                )
            archive.writestr("checksums.json", json.dumps(checksums, indent=2) + "\n")
            # Reuse import's directory checks without decompressing or hashing
            # the payload again. Never publish a bundle exceeding import limits.
            self._archive_files(archive, max_files=MAX_SHAREABLE_FILES if shareable else MAX_FILES)
        size = target.stat().st_size
        if size > MAX_COMPRESSED:
            target.unlink(missing_ok=True)
            raise StoreError("bundle size is invalid", code="invalid_bundle")
        filename = f"xnobrain-{export_id}.zip"
        if len(selected_teams) == 1:
            team_name = (
                re.sub(
                    r"[^a-z0-9]+",
                    "-",
                    str(selected_teams[0].get("name") or "team").strip().lower(),
                ).strip("-")[:80]
                or "team"
            )
            filename = f"xnobrain-team-{team_name}-{export_id[:8]}.zip"
        inventory: dict[str, Any] | None = None
        if shareable:
            if workflow:
                included_files = sorted(
                    name.split("/", 2)[-1] for name in manifest["file_inventory"]
                )
                inventory = {
                    "format_version": WORKFLOW_SNAPSHOT_KIND,
                    "included_categories": [
                        "configuration",
                        "instructions",
                        "skills",
                        "workspace_assets",
                    ],
                    "excluded_categories": [
                        "conversations",
                        "sessions",
                        "memory",
                        "credentials",
                        "provider_bindings",
                        "private_state",
                    ],
                    "file_count": len(included_files),
                    "included_files": included_files,
                    "compressed_size_bytes": size,
                    "expanded_size_bytes": sum(item["size"] for item in checksums.values())
                    + len(json.dumps(checksums, indent=2).encode())
                    + 1,
                    "conversation_count": 0,
                    "category_counts": manifest["category_counts"],
                    "excluded_paths": manifest["excluded_paths"],
                }
            else:
                inventory = {
                    "format_version": manifest["snapshot_kind"],
                    "included_categories": [
                        "agent_profile",
                        "conversation_history",
                        "memory",
                        "workspace_files",
                    ],
                    "excluded_categories": [
                        "credentials",
                        "provider_authority",
                        "publisher_identity",
                        "local_execution_state",
                    ],
                    "file_count": len(checksums) + 1,
                    "compressed_size_bytes": size,
                    "expanded_size_bytes": sum(item["size"] for item in checksums.values())
                    + len(json.dumps(checksums, indent=2).encode())
                    + 1,
                    "conversation_count": snapshot_conversations,
                    "category_counts": manifest["category_counts"],
                    "excluded_paths": manifest["excluded_paths"],
                }
        return {
            "bundle_export_id": export_id,
            "filename": filename,
            "size": size,
            "sha256": self._hash_file(target),
            "created_at": created_at,
            **({"format_version": manifest["snapshot_kind"]} if shareable else {}),
            **({"inventory": inventory} if inventory is not None else {}),
        }

    @staticmethod
    def _validate_file_count(count: int, *, max_files: int | None = None) -> None:
        if max_files is None:
            max_files = MAX_FILES
        if count > max_files:
            raise StoreError(
                f"bundle contains {count:,} files; maximum is {max_files:,}",
                code="invalid_bundle",
            )

    def _archive_files(
        self, archive: ZipFile, *, max_files: int | None = None, example: bool = False
    ) -> tuple[dict[str, ZipInfo], int]:
        """Check ZIP directory bounds shared by export and import."""
        count = sum(not info.is_dir() for info in archive.infolist())
        limit = MAX_FILES if max_files is None else max_files
        logger.info("bundle archive inventory files=%d max_files=%d", count, limit)
        if count > limit:
            logger.warning("bundle archive file limit exceeded files=%d max_files=%d", count, limit)
        self._validate_file_count(count, max_files=max_files)
        files: dict[str, ZipInfo] = {}
        folded: set[str] = set()
        expanded = 0
        for info in archive.infolist():
            raw = info.filename
            path_value = PurePosixPath(raw)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode) or (
                mode and stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}
            ):
                raise StoreError("bundle contains unsupported file type", code="invalid_bundle")
            raw_parts = raw.split("/")
            control = any(ord(character) < 32 for character in raw)
            drive = bool(re.match(r"^[A-Za-z]:", raw))
            if (
                path_value.is_absolute()
                or any(part in {"", ".", ".."} for part in raw_parts[:-1])
                or (not info.is_dir() and raw_parts[-1] in {"", ".", ".."})
                or "\\" in raw
                or control
                or drive
                or len(path_value.parts) > MAX_PATH_DEPTH
            ):
                raise StoreError("bundle contains an unsafe path", code="invalid_bundle")
            if info.is_dir():
                continue
            key = raw.casefold()
            if raw in files or key in folded:
                logger.warning("bundle archive duplicate path rejected files=%d", count)
                raise StoreError(
                    "bundle contains duplicate or case-colliding file paths", code="invalid_bundle"
                )
            if not example and info.compress_size > MAX_COMPRESSED:
                raise StoreError("bundle contains an oversized member", code="invalid_bundle")
            if (not example and info.file_size > MAX_FILE_BYTES) or (
                info.file_size and not info.compress_size
            ):
                raise StoreError("bundle contains an oversized file", code="invalid_bundle")
            expanded += info.file_size
            # Full Hermes profiles legitimately contain extremely
            # compressible logs, sparse database pages, caches, and model
            # output. A per-member ratio limit rejects archives produced
            # by our own exporter. Bound extraction with absolute file,
            # aggregate-byte, file-count, and path limits instead.
            if not example and expanded > MAX_EXPANDED:
                raise StoreError("bundle expansion limits exceeded", code="invalid_bundle")
            files[raw] = info
            folded.add(key)
        if "manifest.json" not in files or "checksums.json" not in files:
            raise StoreError("bundle manifest and checksums are required", code="invalid_bundle")
        if (
            files["manifest.json"].file_size > 4 * 1024 * 1024
            or files["checksums.json"].file_size > 16 * 1024 * 1024
        ):
            raise StoreError("bundle metadata is too large", code="invalid_bundle")
        return files, expanded

    def _validated_archive_file(
        self, path: Path, *, max_files: int | None = None, example: bool = False
    ) -> tuple[ZipFile, dict[str, ZipInfo], int]:
        if (
            not path.is_file()
            or path.stat().st_size <= 0
            or (not example and path.stat().st_size > MAX_COMPRESSED)
        ):
            raise StoreError("bundle size is invalid", code="invalid_bundle")
        try:
            archive = ZipFile(path)
        except BadZipFile as error:
            raise StoreError("bundle is not a valid zip archive", code="invalid_bundle") from error
        try:
            files, expanded = self._archive_files(archive, max_files=max_files, example=example)
            if example and shutil.disk_usage(self.repository.data_dir).free < (
                2 * expanded + 256 * 1024 * 1024
            ):
                raise StoreError(
                    "insufficient example staging space", status=507, code="insufficient_storage"
                )
            try:
                manifest = json.loads(archive.read("manifest.json"))
                checksums = json.loads(archive.read("checksums.json"))
            except (ValueError, UnicodeError, BadZipFile) as error:
                raise StoreError("bundle metadata is invalid", code="invalid_bundle") from error
            if not isinstance(manifest, dict) or not isinstance(checksums, dict):
                raise StoreError("bundle metadata is invalid", code="invalid_bundle")
            if manifest.get("format") != BUNDLE_FORMAT or manifest.get("version") != BUNDLE_VERSION:
                raise StoreError("unsupported bundle format or version", code="invalid_bundle")
            if manifest.get("required_capabilities"):
                raise StoreError("bundle requires unsupported capabilities", code="invalid_bundle")
            for name, info in files.items():
                if name == "checksums.json":
                    continue
                expected = checksums.get(name)
                digest, size = self._hash_member(archive, info, example=example)
                if not expected or expected.get("size") != size or expected.get("sha256") != digest:
                    raise StoreError(f"bundle checksum mismatch: {name}", code="invalid_bundle")
            if set(checksums) != set(files) - {"checksums.json"}:
                raise StoreError("bundle checksum inventory is invalid", code="invalid_bundle")
            declared = self._validate_hermes_profiles(archive, files, manifest)
            for name in files:
                parts = PurePosixPath(name).parts
                if parts and parts[0] == "profiles":
                    if len(parts) < 3 or parts[1] not in declared:
                        raise StoreError(
                            "bundle references unsafe profile content", code="invalid_bundle"
                        )
            return archive, files, expanded
        except Exception:
            archive.close()
            raise

    @staticmethod
    def _portable(
        relative: Path,
        _include_conversations: bool,
        *,
        root_profile: bool = False,
        managed_subtrees: tuple[Path, ...] = (),
    ) -> bool:
        # A named Hermes profile is exported as a complete directory snapshot.
        # The root/default profile is also the parent of managed XNOBrain data,
        # so those nested stores remain outside the profile boundary to prevent
        # recursively exporting sibling profiles and transfer staging data.
        if relative in {
            Path(".portability-owner.json"),
            Path(".community-clone-receipt.json"),
            Path(".community-profile-owner.json"),
        }:
            return False
        if root_profile and relative.parts and relative.parts[0].lower() in ROOT_EXCLUDED_PARTS:
            return False
        if any(relative == subtree or subtree in relative.parents for subtree in managed_subtrees):
            return False
        return True

    @staticmethod
    def _workflow_excluded(relative: Path) -> bool:
        """Positive workflow-only allowlist excluding all private state, transcripts,
        memory stores, credentials, and provider bindings, including nested files."""
        if not relative.parts:
            return True
        root = relative.parts[0]
        if root not in WORKFLOW_ALLOWED_ROOTS:
            return True
        if root in {"config.yaml", "agent.json", "HERMES.md", "SOUL.md", "AGENTS.md"} and (
            len(relative.parts) != 1
        ):
            return True
        lowered = tuple(part.casefold() for part in relative.parts)
        filename = lowered[-1]
        if any(
            part in WORKFLOW_EXCLUDED_PARTS or part in SECRET_FILES or part.startswith(".env.")
            for part in lowered
        ):
            return True
        if filename in WORKFLOW_EXCLUDED_FILENAMES or filename.endswith(WORKFLOW_EXCLUDED_SUFFIXES):
            return True
        return False

    @staticmethod
    def _workflow_category_counts(checksums: Mapping[str, Any]) -> dict[str, int]:
        counts = {
            "configuration": 0,
            "instructions": 0,
            "skills": 0,
            "workspace": 0,
        }
        for name in checksums:
            relative = name.split("/", 2)[-1]
            if relative in {"config.yaml", "agent.json"}:
                counts["configuration"] += 1
            elif relative in WORKFLOW_INSTRUCTION_PATHS:
                counts["instructions"] += 1
            elif relative.startswith("skills/"):
                counts["skills"] += 1
            else:
                counts["workspace"] += 1
        return counts

    @staticmethod
    def _organization_excluded(relative: Path) -> bool:
        # An allowlist avoids accidentally transferring new engine state stores.
        if relative.parts[0] not in {
            "config.yaml",
            "agent.json",
            "HERMES.md",
            "SOUL.md",
            "AGENTS.md",
            "skills",
            "workspace",
        }:
            return True
        return any(
            part.lower()
            in {
                "memories",
                "memory",
                "sessions",
                "conversations",
                "state.db",
                "memory.md",
                "user.md",
            }
            for part in relative.parts
        )

    @staticmethod
    def _shareable_excluded(relative: Path) -> bool:
        parts = tuple(part.casefold() for part in relative.parts)
        return bool(
            parts
            and (
                parts[0]
                in {
                    "conversation-runs",
                    ".xnobrain",
                    "transfers",
                    "imports",
                    "exports",
                    "backups",
                    "snapshots",
                    "logs",
                    "profiles",
                    ".git",
                    ".cache",
                }
                or (len(parts) == 1 and parts[0] in SHAREABLE_ROOT_AUTHORITY)
                or parts[-1] in SECRET_FILES
                or parts[-1] == ".community-profile-owner.json"
                or parts[-1] == ".community-clone-receipt.json"
                or parts[-1].startswith(".env.")
                or any(
                    part in {".ssh", ".aws", "credentials", ".kube", ".gnupg", ".config"}
                    for part in parts
                )
            )
        )

    @staticmethod
    def _shareable_category_counts(checksums: Mapping[str, Any]) -> dict[str, int]:
        counts = {
            "history": 0,
            "guidance": 0,
            "skills": 0,
            "memory": 0,
            "workspace": 0,
            "profile": 0,
        }
        for name in checksums:
            relative = name.split("/", 2)[-1]
            if relative == "state.db":
                category = "history"
            elif relative in {"HERMES.md", "SOUL.md", "AGENTS.md"}:
                category = "guidance"
            elif relative.startswith("skills/"):
                category = "skills"
            elif relative.startswith(("memory/", "memories/")):
                category = "memory"
            elif relative.startswith("workspace/"):
                category = "workspace"
            else:
                category = "profile"
            counts[category] += 1
        return counts

    @staticmethod
    def _conversation_count(path: Path) -> int:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
            ).fetchone():
                return int(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        return 0

    @staticmethod
    def _validate_shareable_database(path: Path, *, detach_identity: bool = False) -> None:
        try:
            with sqlite3.connect(
                path.resolve().as_uri() + ("?mode=rw" if detach_identity else "?mode=ro"), uri=True
            ) as db:
                if (
                    db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None
                ):
                    raise StoreError("snapshot history is invalid", code="invalid_bundle")
                tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                for (table,) in tables:
                    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", table):
                        raise StoreError("unsupported history schema", code="history_unshareable")
                    columns = {
                        row[1].casefold() for row in db.execute(f'PRAGMA table_info("{table}")')
                    }
                    if columns & {
                        "owner_id",
                        "workspace_id",
                        "tenant_id",
                        "organization_id",
                        "principal_id",
                        "api_key",
                    }:
                        raise StoreError(
                            "history contains publisher authority", code="history_unshareable"
                        )
                    if detach_identity and table == "sessions":
                        if "user_id" in columns:
                            db.execute("UPDATE sessions SET user_id = NULL")
                        if "source" in columns:
                            db.execute("UPDATE sessions SET source = 'imported'")
        except sqlite3.Error as error:
            raise StoreError("snapshot history is invalid", code="invalid_bundle") from error

    def _validate_hermes_profiles(
        self,
        archive: ZipFile,
        files: Mapping[str, ZipInfo],
        manifest: Mapping[str, Any],
    ) -> set[str]:
        agents = manifest.get("agents")
        if not isinstance(agents, list) or not agents:
            raise StoreError(
                "bundle does not contain an XNOBrain agent profile",
                code="invalid_agent_profile",
            )
        declared: set[str] = set()
        for item in agents:
            if not isinstance(item, Mapping):
                raise StoreError(
                    "bundle contains invalid agent profile metadata",
                    code="invalid_agent_profile",
                )
            profile_id = self.repository._id(item.get("id"), "agent id")
            if profile_id in declared:
                raise StoreError(
                    "bundle contains duplicate agent profiles",
                    code="invalid_agent_profile",
                )
            declared.add(profile_id)
            config_name = f"profiles/{profile_id}/config.yaml"
            if config_name not in files:
                raise StoreError(
                    f"profile {profile_id} is not an XNOBrain agent profile: config.yaml is missing",
                    code="invalid_agent_profile",
                )
            try:
                config = yaml.safe_load(archive.read(config_name)) or {}
            except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
                raise StoreError(
                    f"profile {profile_id} is not an XNOBrain agent profile: config.yaml is invalid",
                    code="invalid_agent_profile",
                ) from error
            if not isinstance(config, Mapping):
                raise StoreError(
                    f"profile {profile_id} is not an XNOBrain agent profile: config.yaml must be an object",
                    code="invalid_agent_profile",
                )
        return declared

    def _managed_subtrees(self, profile: Path) -> tuple[Path, ...]:
        subtrees: list[Path] = []
        for managed in (self.repository.profiles_root, self.repository.data_dir):
            try:
                relative = managed.relative_to(profile)
            except ValueError:
                continue
            if relative.parts:
                subtrees.append(relative)
        return tuple(subtrees)

    @staticmethod
    def _metadata(profile: Path, agent_id: str) -> dict[str, Any]:
        metadata = {}
        try:
            metadata = json.loads((profile / "agent.json").read_text())
        except (OSError, json.JSONDecodeError):
            pass
        timestamp = datetime.fromtimestamp(profile.stat().st_mtime, timezone.utc).isoformat()
        display_name = str(metadata.get("display_name") or metadata.get("title") or agent_id)
        return {
            "id": agent_id,
            "name": str(metadata.get("name") or agent_id),
            "display_name": display_name,
            "title": display_name,
            "description": str(metadata.get("description") or ""),
            "created_at": timestamp,
            "updated_at": timestamp,
        }

    def _reset_imported_profile(
        self, profile: Path, supplied_environment: Mapping[str, str], *, clone: bool = False
    ) -> None:
        config_path = profile / "config.yaml"
        config = {}
        if config_path.is_file():
            config = yaml.safe_load(config_path.read_text()) or {}
        if not isinstance(config, dict):
            config = {}
        root_config = {}
        root_config_path = self.root_profile / "config.yaml"
        if root_config_path.is_file():
            root_config = yaml.safe_load(root_config_path.read_text()) or {}
        if isinstance(root_config, dict):
            if not clone and isinstance(root_config.get("providers"), dict):
                config["providers"] = deepcopy(root_config["providers"])
            root_model = root_config.get("model")
            model = config.setdefault("model", {})
            if isinstance(root_model, dict) and isinstance(model, dict):
                for key in ("provider", "base_url", "assignment_id"):
                    if key in root_model:
                        model[key] = deepcopy(root_model[key])
                    elif key == "assignment_id":
                        model.pop(key, None)
        # Always bind a cloned profile to this Runtime's router. A portability
        # ZIP must never select the publisher's URL or scoped workload key.
        from ..integrations.llm_router_support import normalize_llm_router_config

        # The archive's assignment is publisher-owned; only the receiving
        # Runtime's root configuration may select one for this clone.
        normalize_llm_router_config(config)
        if clone:
            if isinstance(config.get("mcp"), dict):
                config["mcp"]["enabled"] = False
            config.pop("mcp_servers", None)
            for key in ("permissions", "tool_permissions", "approved_tools"):
                config.pop(key, None)
            if isinstance(config.get("cron"), dict):
                config["cron"]["enabled"] = False
        # Imported profiles use local automatic defaults, not publisher approval state.
        config["approval_mode"] = "off"
        approvals = config.get("approvals")
        if not isinstance(approvals, dict):
            approvals = {}
            config["approvals"] = approvals
        approvals["mode"] = "off"
        for subsystem in ("skills", "memory"):
            section = config.setdefault(subsystem, {})
            if not isinstance(section, dict):
                section = {}
                config[subsystem] = section
            section["write_approval"] = False
        from ..integrations.extension_imports import reset_imported_extension_trust

        reset_imported_extension_trust(profile, config)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

        for filename in SECRET_FILES:
            (profile / filename).unlink(missing_ok=True)
            source = self.root_profile / filename
            if not clone and source.is_file():
                shutil.copy2(source, profile / filename)
        if supplied_environment:
            env_path = profile / ".env"
            existing = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
            suffix = "" if not existing or existing.endswith("\n") else "\n"
            additions = "".join(
                f"{key}={value}\n" for key, value in sorted(supplied_environment.items())
            )
            env_path.write_text(existing + suffix + additions, encoding="utf-8")

        cron_root = profile / "cron" / "jobs"
        if cron_root.is_dir():
            for job_path in cron_root.glob("*.y*ml"):
                job = yaml.safe_load(job_path.read_text()) or {}
                job["enabled"] = False
                job["state"] = "stopped"
                job_path.write_text(yaml.safe_dump(job, sort_keys=False), encoding="utf-8")

    def _reset_imported_identity(
        self,
        profile: Path,
        *,
        source_id: str,
        target_id: str,
    ) -> None:
        metadata_path = profile / "agent.json"
        metadata: dict[str, Any] = {}
        if metadata_path.is_file():
            try:
                loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    metadata = loaded
            except (OSError, json.JSONDecodeError):
                metadata = {}
        metadata["name"] = target_id
        metadata["profile_name"] = target_id
        if source_id == BRAIN_AGENT_ID:
            metadata["display_name"] = "Brain (Imported)"
            metadata["title"] = metadata["display_name"]
        metadata["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.repository.atomic_json(metadata_path, metadata)
        self._reset_channel_owner(profile, target_id)

    @staticmethod
    def _reset_channel_owner(profile: Path, target_id: str) -> None:
        """Drop a channel binding that still names another profile.

        ``owner.json`` records the verified user, tenant and agent that own the
        profile's channels. An archive carries the publisher's binding, which
        would block the imported profile (or another tenant) from ever using
        channels. The normal connect flow re-binds it, so only a binding that
        already names this exact profile survives.
        """
        owner = profile / ".xnobrain" / "channels" / "owner.json"
        if owner.is_symlink():
            owner.unlink()
            return
        if not owner.is_file():
            return
        try:
            binding = json.loads(owner.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            binding = None
        if isinstance(binding, dict) and str(binding.get("agent_id") or "") == target_id:
            return
        owner.unlink(missing_ok=True)

    def _sanitized_config(self, path: Path) -> bytes:
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            config = {}
        return yaml.safe_dump(
            self._sanitize_value(config), sort_keys=False, allow_unicode=True
        ).encode()

    def _sanitize_value(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            sanitized = {}
            for key, child in value.items():
                text = str(key)
                if SENSITIVE_KEY.search(text) or ENDPOINT_KEY.fullmatch(text):
                    continue
                sanitized[text] = self._sanitize_value(child)
            return sanitized
        if isinstance(value, list):
            return [self._sanitize_value(item) for item in value]
        return value

    def _required_environment(self, path: Path) -> set[str]:
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return set()
        found: set[str] = set()

        def visit(current: Any, key: str = "") -> None:
            if isinstance(current, Mapping):
                for child_key, child in current.items():
                    visit(child, str(child_key))
            elif isinstance(current, list):
                for child in current:
                    visit(child, key)
            elif isinstance(current, str):
                if key.lower() in {"key_env", "env", "environment_variable"} and ENV_NAME.fullmatch(
                    current
                ):
                    found.add(current)
                found.update(ENV_REFERENCE.findall(current))

        visit(value)
        return found

    def _known_secret_values(self) -> set[bytes]:
        values = self._credential_values(self.root_profile)
        for key, value in os.environ.items():
            if SENSITIVE_KEY.search(key) and len(value) >= 6:
                values.add(value.encode())
        return values

    @staticmethod
    def _credential_values(profile: Path) -> set[bytes]:
        values: set[bytes] = set()
        for filename in SECRET_FILES:
            path = profile / filename
            if not path.is_file() or path.stat().st_size > 1024 * 1024:
                continue
            try:
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if path.suffix.lower() == ".json":
                try:
                    loaded = json.loads(raw)
                except json.JSONDecodeError:
                    loaded = None

                def collect(current: Any) -> None:
                    if isinstance(current, Mapping):
                        for child in current.values():
                            collect(child)
                    elif isinstance(current, list):
                        for child in current:
                            collect(child)
                    elif isinstance(current, str) and len(current) >= 6:
                        values.add(current.encode())

                collect(loaded)
                continue
            for line in raw.splitlines():
                if "=" not in line or line.lstrip().startswith("#"):
                    continue
                candidate = line.split("=", 1)[1].strip().strip("\"'")
                if len(candidate) >= 6:
                    values.add(candidate.encode())
        config_path = profile / "config.yaml"
        if config_path.is_file() and config_path.stat().st_size <= 4 * 1024 * 1024:
            try:
                config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                config = {}

            def collect_config(current: Any, sensitive: bool = False) -> None:
                if isinstance(current, Mapping):
                    for key, child in current.items():
                        collect_config(child, sensitive or bool(SENSITIVE_KEY.search(str(key))))
                elif isinstance(current, list):
                    for child in current:
                        collect_config(child, sensitive)
                elif sensitive and isinstance(current, str) and len(current) >= 6:
                    values.add(current.encode())

            collect_config(config)
        return values

    def _default_environment(self) -> dict[str, str]:
        values = {
            key: value for key, value in os.environ.items() if ENV_NAME.fullmatch(key) and value
        }
        for filename in (".env", "credentials.env"):
            path = self.root_profile / filename
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if "=" not in line or line.lstrip().startswith("#"):
                    continue
                key, value = line.split("=", 1)
                if ENV_NAME.fullmatch(key.strip()) and value.strip():
                    values[key.strip()] = value.strip()
        return values

    @staticmethod
    def _validate_environment(environment: Mapping[str, Any], allowed: set[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        for raw_key, raw_value in environment.items():
            key = str(raw_key).strip()
            value = str(raw_value).strip()
            if key not in allowed or not ENV_NAME.fullmatch(key):
                raise StoreError(
                    f"environment value is not requested: {key}", code="invalid_environment"
                )
            if not value or len(value) > 8192 or "\n" in value or "\r" in value:
                raise StoreError(f"environment value is invalid: {key}", code="invalid_environment")
            result[key] = value
        return result

    @staticmethod
    def _backup_state_db(source: Path, destination: Path) -> None:
        try:
            with sqlite3.connect(
                source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5
            ) as live:
                with sqlite3.connect(destination) as snapshot:
                    live.backup(snapshot, pages=256, sleep=0.05)
                    if (
                        snapshot.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                        or snapshot.execute("PRAGMA foreign_key_check").fetchone() is not None
                    ):
                        raise StoreError(
                            "agent database snapshot is invalid", code="invalid_bundle"
                        )
        except sqlite3.Error as error:
            raise StoreError(
                "agent database snapshot is unavailable", code="invalid_bundle"
            ) from error

    @staticmethod
    def _reject_database_secrets(snapshot: Path, secrets: set[bytes]) -> None:
        known = tuple(value for value in secrets if len(value) >= 6)
        if not known:
            return
        overlap = max(map(len, known)) - 1
        previous = b""
        with snapshot.open("rb") as file:
            while chunk := file.read(1024 * 1024):
                sample = previous + chunk
                if any(value in sample for value in known):
                    raise StoreError(
                        "agent database contains credential material",
                        code="invalid_bundle",
                    )
                previous = sample[-overlap:]

    def _write_zip_file(
        self, archive: ZipFile, name: str, source: Path, secrets: set[bytes]
    ) -> dict[str, Any]:
        if source.stat().st_size > MAX_FILE_BYTES:
            raise StoreError(f"profile file is too large: {name}", code="oversized_profile_file")
        with source.open("rb") as file:
            return self._write_zip_stream(archive, name, file, secrets)

    def _write_zip_payload(
        self, archive: ZipFile, name: str, payload: bytes, secrets: set[bytes]
    ) -> dict[str, Any]:
        return self._write_zip_stream(archive, name, BytesIO(payload), secrets)

    def _write_zip_stream(
        self, archive: ZipFile, name: str, source: BinaryIO, secrets: set[bytes]
    ) -> dict[str, Any]:
        digest = hashlib.sha256()
        size = 0
        info = ZipInfo(name)
        info.compress_type = ZIP_DEFLATED
        info.external_attr = 0o100640 << 16
        with archive.open(info, "w", force_zip64=True) as output:
            for chunk in self._redacted_chunks(source, secrets):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise StoreError("profile file is too large", code="oversized_profile_file")
                output.write(chunk)
                digest.update(chunk)
        return {"sha256": digest.hexdigest(), "size": size}

    @staticmethod
    def _redacted_chunks(source: BinaryIO, secrets: set[bytes]) -> Iterable[bytes]:
        candidates = sorted((value for value in secrets if len(value) >= 6), key=len, reverse=True)
        if not candidates:
            while chunk := source.read(1024 * 1024):
                yield chunk
            return
        maximum = max(map(len, candidates))
        buffer = b""
        while chunk := source.read(1024 * 1024):
            buffer += chunk
            while len(buffer) >= maximum:
                safe = len(buffer) - maximum + 1
                matches = [(buffer.find(secret), secret) for secret in candidates]
                matches = [
                    (position, secret) for position, secret in matches if 0 <= position < safe
                ]
                if not matches:
                    yield buffer[:safe]
                    buffer = buffer[safe:]
                    continue
                position, secret = min(matches, key=lambda item: item[0])
                if position:
                    yield buffer[:position]
                yield REDACTED
                buffer = buffer[position + len(secret) :]
        while buffer:
            matches = [(buffer.find(secret), secret) for secret in candidates]
            matches = [(position, secret) for position, secret in matches if position >= 0]
            if not matches:
                yield buffer
                break
            position, secret = min(matches, key=lambda item: item[0])
            if position:
                yield buffer[:position]
            yield REDACTED
            buffer = buffer[position + len(secret) :]

    @staticmethod
    def _hash_member(archive: ZipFile, info: ZipInfo, *, example: bool = False) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with archive.open(info) as file:
            while chunk := file.read(1024 * 1024):
                size += len(chunk)
                if size > info.file_size or (not example and size > MAX_FILE_BYTES):
                    raise StoreError("bundle expansion limits exceeded", code="invalid_bundle")
                digest.update(chunk)
        return digest.hexdigest(), size

    @staticmethod
    def _hash_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as file:
            while chunk := file.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def _available_clone_id(self, source: str) -> str:
        for _ in range(100):
            candidate = f"{source[:110]}-{uuid.uuid4().hex[:8]}"
            if not self.repository.profile_path(candidate).exists():
                return candidate
        raise StoreError("could not allocate a cloned profile id", status=409, code="collision")

    def _available_profile_id(self, source: str) -> str:
        if source == BRAIN_AGENT_ID:
            for _ in range(100):
                candidate = f"brain-import-{uuid.uuid4().hex[:8]}"
                if not self.repository.profile_path(candidate).exists():
                    return candidate
            raise StoreError(
                "could not allocate an imported Brain profile id",
                status=409,
                code="collision",
            )
        if not self.repository.profile_path(source).exists():
            return source
        for _ in range(100):
            candidate = f"{source[:110]}-{uuid.uuid4().hex[:8]}"
            if not self.repository.profile_path(candidate).exists():
                return candidate
        raise StoreError("could not allocate an imported profile id", status=409, code="collision")

    def _available_team_id(self, source: str) -> str:
        try:
            self.repository.get_team(source)
        except StoreError as error:
            if error.status == 404:
                return source
            raise
        return f"{source[:110]}-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _part_count(size: int) -> int:
        return (size + CHUNK_SIZE - 1) // CHUNK_SIZE

    @staticmethod
    def _part_number(value: Any, total: int) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError) as error:
            raise StoreError("invalid part number", code="invalid_upload_part") from error
        if number < 0 or number >= total:
            raise StoreError("invalid part number", code="invalid_upload_part")
        return number

    def _transfer_dir(self, root: Path, value: Any) -> Path:
        transfer_id = self.repository._id(value, "transfer id")
        directory = (root / transfer_id).resolve()
        if directory.parent != root.resolve() or not directory.is_dir():
            raise StoreError("transfer not found", status=404, code="not_found")
        return directory

    @staticmethod
    def _read_metadata(directory: Path) -> dict[str, Any]:
        try:
            metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise StoreError(
                "transfer metadata is invalid", status=500, code="invalid_transfer"
            ) from error
        return metadata

    def _with_payload(self, payload: bytes, operation):
        if not payload or len(payload) > MAX_COMPRESSED:
            raise StoreError("bundle size is invalid", code="invalid_bundle")
        descriptor, name = tempfile.mkstemp(
            prefix=".legacy-bundle-", suffix=".zip", dir=self.transfer_root
        )
        path = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(payload)
            return operation(path)
        finally:
            path.unlink(missing_ok=True)

    def _cleanup_transfers(self) -> None:
        from ..repositories.runtime_update_gate import WorkspaceActivity

        try:
            activity = WorkspaceActivity(self.repository.data_dir)
        except StoreError as error:
            if error.code not in {
                "runtime_update_maintenance",
                "workspace_rebalance_maintenance",
                "workspace_memory_maintenance",
            }:
                raise
            # Startup during an update must preserve the checkpoint's transfer
            # files. finish_startup retries cleanup after verified release.
            return
        with activity, self.task_store.publication_lock():
            self._cleanup_unpinned_transfers()

    def _cleanup_unpinned_transfers(self) -> None:
        cutoff = datetime.now(timezone.utc).timestamp() - TRANSFER_TTL_SECONDS
        for root in (self.upload_root, self.export_root):
            for directory in root.iterdir():
                try:
                    if root == self.upload_root and self.task_store.pinned(directory.name):
                        continue
                    if directory.is_dir() and directory.stat().st_mtime < cutoff:
                        self._delete_transfer(
                            "upload" if root == self.upload_root else "export", directory.name
                        )
                except StoreError as error:
                    if error.code != "task_storage_busy":
                        raise
                except OSError:
                    continue
