"""Runtime-side maintenance lifecycle for typed workspace updates."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..integrations.runtime import LocalRuntimeManager
from ..integrations.runtime_build_identity import (
    incus_installed_identity,
    source_installed_identity,
)
from ..integrations.runtime_update_storage import (
    RuntimeUpdateStorage,
    RuntimeUpdateStorageError,
)
from ..repositories.base import StoreError
from ..repositories.runtime_update_gate import (
    activity_present,
    checkpoint_gate,
    require_admission,
    update_operation,
)
from ..repositories.runtime_updates import RuntimeUpdateRepository
from .base import ServiceError, iso
from .runtime_update_recovery import accepted_paths

_LOGGER = logging.getLogger(__name__)

_ALLOWED_LAYOUTS = {
    "root_only",
    "incus_custom_volume",
    "docker_volume",
    "native_vm",
}


# Phases before any candidate/source step; later phases need recovery.
_ABORTABLE_PHASES = frozenset({"draining", "drained"})
_SOFT_DRAIN_TTL_SECONDS = 300.0


class RuntimeUpdateService:
    """Quiesce and verify this process; node replacement remains gateway-owned."""

    def __init__(self, platform):
        self.platform = platform
        self.repository = RuntimeUpdateRepository(platform.repository)
        self.storage = RuntimeUpdateStorage(
            platform.repository.data_dir,
            platform.repository.profiles_root,
            platform.config.root_profile,
        )
        self._lock = asyncio.Lock()
        self._condition = asyncio.Condition()
        self._soft_drained = False
        self._soft_drain_expires_at: float | None = None
        self._soft_drain_ttl_seconds = _SOFT_DRAIN_TTL_SECONDS
        self._maintenance = self.repository.maintenance()
        if self._maintenance.get("dispatch_paused"):
            self.platform.organization_connector.dispatch_paused = True
        self._active_organization_commands: set[str] = set()

    def _is_soft_drained(self) -> bool:
        if not self._soft_drained:
            return False
        if (
            self._soft_drain_expires_at is not None
            and time.monotonic() >= self._soft_drain_expires_at
        ):
            self._soft_drained = False
            self._soft_drain_expires_at = None
            persisted_paused = bool(self.repository.maintenance().get("dispatch_paused"))
            self.platform.organization_connector.dispatch_paused = persisted_paused
            return False
        return True

    @property
    def dispatch_paused(self) -> bool:
        return self._is_soft_drained() or bool(
            self.repository.maintenance().get("dispatch_paused")
        )

    def require_dispatch(self, *, storage_growth: bool = True) -> None:
        if storage_growth:
            from .storage_budget import require_storage_growth

            require_storage_growth()
        self.platform.repository.storage_mount.check()
        if self._is_soft_drained():
            raise ServiceError(
                "Runtime is draining for container rollout",
                status=503,
                code="runtime_rollout_draining",
            )
        try:
            require_admission(self.platform.repository.data_dir)
        except StoreError as error:
            raise ServiceError(str(error), status=error.status, code=error.code) from error

    async def soft_drain(self, *, update_token: str | None = None) -> dict[str, Any]:
        """Pause new work in memory for immutable container rebuild if idle."""
        self._authorize(update_token)
        async with self._lock:
            was_drained = self._is_soft_drained()
            prev_expires_at = self._soft_drain_expires_at
            prev_connector_paused = bool(
                getattr(self.platform.organization_connector, "dispatch_paused", False)
            )
            # Close the admission gate before inspecting active work so no new
            # request can slip in between the count check and setting the gate.
            self._soft_drained = True
            self._soft_drain_expires_at = time.monotonic() + self._soft_drain_ttl_seconds
            self.platform.organization_connector.dispatch_paused = True
            try:
                counts = self._active_counts(include_leases=True, business_only=True)
            except Exception:
                self._soft_drained = was_drained
                self._soft_drain_expires_at = prev_expires_at
                self.platform.organization_connector.dispatch_paused = prev_connector_paused
                raise
            active = int(counts.get("total", 0))
            if active > 0:
                self._soft_drained = was_drained
                self._soft_drain_expires_at = prev_expires_at
                self.platform.organization_connector.dispatch_paused = prev_connector_paused
                return {
                    "drained": False,
                    "busy": True,
                    "active_tasks": active,
                    "counts": counts,
                    "dispatch_paused": self.dispatch_paused,
                }
            return {
                "drained": True,
                "busy": False,
                "active_tasks": 0,
                "counts": counts,
                "dispatch_paused": True,
            }

    async def soft_resume(self, *, update_token: str | None = None) -> dict[str, Any]:
        """Release an in-memory soft drain gate."""
        self._authorize(update_token)
        async with self._lock:
            self._soft_drained = False
            self._soft_drain_expires_at = None
            persisted_paused = bool(self.repository.maintenance().get("dispatch_paused"))
            self.platform.organization_connector.dispatch_paused = persisted_paused
            return {
                "resumed": True,
                "dispatch_paused": persisted_paused,
            }

    def register_organization_command(self, command_id: str) -> None:
        self.require_dispatch()
        self._active_organization_commands.add(command_id)

    async def release_organization_command(self, command_id: str) -> None:
        self._active_organization_commands.discard(command_id)
        await self._notify_activity()

    async def _notify_activity(self) -> None:
        async with self._condition:
            self._condition.notify_all()

    @staticmethod
    async def _durable_io(operation, *args):
        # Keep OS command/activity gates while submitted storage work finishes,
        # even after observer cancellation. A late fsync/rename/scan cannot race a
        # new command or release checkpoint exclusivity before its worker exits.
        task = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            raise

    async def preflight(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            self._validate_request(request)
            layout = str(request["expected_layout"])
            if layout not in _ALLOWED_LAYOUTS:
                raise ServiceError(
                    "unknown storage layout blocks Runtime update",
                    status=409,
                    code="runtime_update_layout_unknown",
                )
            try:
                observed = self.storage.layout(str(request["data_path"]))
            except RuntimeUpdateStorageError as error:
                self._storage_error(error)
            if layout == "root_only" and observed["separate_mount"]:
                self._conflict("approved root-only layout no longer matches Runtime storage")
            if (
                layout in {"incus_custom_volume", "docker_volume"}
                and not observed["separate_mount"]
            ):
                self._conflict("approved separate-volume layout no longer matches Runtime storage")
            capacity = LocalRuntimeManager.storage_capacity(
                Path(observed["data_path"]),
                require_quota=(
                    layout == "incus_custom_volume"
                    and LocalRuntimeManager._instance_type() == "container"
                ),
            )
            free_bytes = capacity["free_bytes"]
            required = int(request.get("required_free_bytes") or 0)
            blockers = []
            if not capacity["available"]:
                blockers.append("data_capacity_unavailable")
            elif free_bytes < required:
                blockers.append("insufficient_data_capacity")
            result = {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "ready": not blockers,
                "source_protocol": "runtime_source_safe_v1",
                "layout": layout,
                "data_path": observed["data_path"],
                "separate_mount": observed["separate_mount"],
                "filesystem": observed["filesystem"],
                "free_bytes": free_bytes,
                "capacity_source": capacity["source"],
                "required_free_bytes": required,
                "blockers": blockers,
                "durable_roots": [label for label, _ in self.storage.durable_roots()],
                "checked_at": iso(),
            }
            self._record(request, "preflight", result)
            if blockers:
                raise ServiceError(
                    "Runtime update preflight failed",
                    status=409,
                    code=(
                        "runtime_update_capacity_unavailable"
                        if not capacity["available"]
                        else "runtime_update_insufficient_capacity"
                    ),
                )
            return result

    async def drain(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            self._validate_request(request)
            source = request.get("strategy") == "source_in_place_v1"
            if source and request.get("cancel_active_at_deadline"):
                self._conflict("source updates cannot cancel active work")
            previous = self.repository.operation(str(request["operation_id"]))
            steps = previous.get("steps") or {}
            if steps.get("abort_unchanged"):
                raise ServiceError(
                    "Runtime update was already aborted unchanged",
                    status=409,
                    code="runtime_update_aborted",
                )
            if steps.get("resume"):
                self._conflict("completed Runtime update cannot drain again")
            # A lost response must not replace the original identity or move a
            # checkpointed operation backwards after the installed tree changed.
            if self._maintenance and self._maintenance.get("phase") != "draining":
                completed = steps.get("drain")
                if completed and self._maintenance.get("phase") in {"drained", "checkpointed"}:
                    return completed
                if (
                    source
                    and self._maintenance.get("kind") == "runtime_source"
                    and self._maintenance.get("phase") in {"drained", "checkpointed"}
                ):
                    # A crash can separate the durable phase from its outcome.
                    # Reconstruct only a non-cancelling, still-idle drain; keep
                    # the original installed identity and checkpoint untouched.
                    with checkpoint_gate(self.platform.repository.data_dir):
                        counts = self._active_counts(include_leases=False)
                        if counts["total"]:
                            self._conflict("Runtime is no longer drained")
                        completed = {
                            "operation_id": request["operation_id"],
                            "generation": request["generation"],
                            "drained": True,
                            "dispatch_paused": True,
                            "cancelled_at_deadline": False,
                            "active": counts,
                            "completed_at": self._maintenance["updated_at"],
                        }
                        self._record(request, "drain", completed)
                        return completed
                self._conflict("Runtime update cannot repeat drain in this phase")
            self._maintenance = self._maintenance or {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "target": dict(request["target"]),
                "dispatch_paused": True,
                "phase": "draining",
                # abort-unchanged proves no source change against this identity.
                "installed_before": self._composite_identity(),
                "updated_at": iso(),
            }
            if source:
                self._maintenance["kind"] = "runtime_source"
            await self._durable_io(self.repository.save_maintenance, dict(self._maintenance))
            await self.platform.organization_connector.pause_dispatch()
            deadline = asyncio.get_running_loop().time() + float(
                request.get("deadline_seconds") or 0
            )
            while self._active_counts()["total"]:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                async with self._condition:
                    try:
                        await asyncio.wait_for(self._condition.wait(), timeout=min(0.25, remaining))
                    except TimeoutError:
                        pass
            cancelled = False
            if self._active_counts()["total"] and request.get("cancel_active_at_deadline"):
                await self._cancel_active()
                cancelled = True
            counts = self._active_counts()
            if counts["total"]:
                if not request.get("cancel_active_at_deadline"):
                    # Retain the durable fence while the caller visits other
                    # workspaces. Retry this operation after current work ends;
                    # only an explicit verified abort reopens unchanged code.
                    raise ServiceError(
                        "Runtime is busy; the update is deferred without cancelling work",
                        status=409,
                        code="runtime_update_deferred_busy",
                    )
                raise ServiceError(
                    "Runtime still has active work after the drain deadline",
                    status=409,
                    code="runtime_update_drain_timeout",
                )
            self._maintenance["phase"] = "drained"
            self._maintenance["updated_at"] = iso()
            await self._durable_io(self.repository.save_maintenance, dict(self._maintenance))
            result = {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "drained": True,
                "dispatch_paused": True,
                "cancelled_at_deadline": cancelled,
                "active": counts,
                "completed_at": iso(),
            }
            self._record(request, "drain", result)
            return result

    async def checkpoint(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            self._validate_request(request, require_maintenance=True)
            with checkpoint_gate(self.platform.repository.data_dir):
                if self._active_counts(include_leases=False)["total"]:
                    raise ServiceError(
                        "Runtime must be fully drained before checkpoint",
                        status=409,
                        code="runtime_update_not_drained",
                    )
                existing = self.repository.operation(str(request["operation_id"]))
                completed = (existing.get("steps") or {}).get("checkpoint")
                if isinstance(completed, dict):
                    self._validate_checkpoint(request, completed)
                    return completed
                checkpoint_id = self._maintenance.get("checkpoint_id")
                if checkpoint_id:
                    # The checkpoint and maintenance phase precede the outcome
                    # journal. Never replace that baseline after a lost write.
                    completed = self.repository.checkpoint(str(checkpoint_id))
                    self._validate_checkpoint(request, completed)
                    self._record(request, "checkpoint", completed)
                    return completed
                try:

                    def flush_and_inspect():
                        paths = self.storage.flush_sqlite()
                        return paths, self.storage.manifest()

                    sqlite_paths, manifest = await self._durable_io(flush_and_inspect)
                except RuntimeUpdateStorageError as error:
                    self._storage_error(error, request=request, phase="checkpoint")
                target = dict(request["target"])
                checkpoint_id = (
                    "ckp_"
                    + hashlib.sha256(
                        json.dumps(
                            {
                                "operation_id": request["operation_id"],
                                "generation": request["generation"],
                                "target": target,
                                "manifest": manifest["digest"],
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest()
                )
                checkpoint = {
                    "checkpoint_id": checkpoint_id,
                    "operation_id": request["operation_id"],
                    "generation": request["generation"],
                    "target": target,
                    "manifest": manifest,
                    "sqlite_checkpoints": sqlite_paths,
                    "created_at": iso(),
                    "recovery_mode": "forward_only",
                }
                try:
                    self.repository.save_checkpoint(checkpoint)
                except Exception:
                    existing = self.repository.checkpoint(checkpoint_id)
                    if existing != checkpoint:
                        raise
                self._maintenance["phase"] = "checkpointed"
                self._maintenance["checkpoint_id"] = checkpoint_id
                self._maintenance["updated_at"] = iso()
                await self._durable_io(self.repository.save_maintenance, dict(self._maintenance))
                self._record(request, "checkpoint", checkpoint)
                return checkpoint

    async def readiness(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            self._validate_request(request, require_maintenance=True)
            checkpoint_id = str(request.get("checkpoint_id") or "")
            if checkpoint_id:
                checkpoint = self.repository.checkpoint(checkpoint_id)
                if not checkpoint:
                    self._conflict("approved Runtime update checkpoint was not found")
                self._validate_checkpoint(request, checkpoint)
            current_schema = int(os.getenv("RUNTIME_DATA_SCHEMA", "1"))
            target = self._effective_target(request)
            target_schema = int(target["data_schema"])
            probes = {
                "http": True,
                "profiles": self.platform.repository.profiles_root.is_dir(),
                "data_writable": os.access(self.platform.repository.data_dir, os.W_OK),
                "schema_compatible": current_schema >= target_schema,
                "local_tools": True,
            }
            result = {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "ready": all(probes.values()),
                "probes": probes,
                "installed": self._target_identity(target),
                "profile_count": len(self.platform.repository._profile_dirs()),
                "checked_at": iso(),
            }
            self._record(request, "readiness", result)
            if not result["ready"]:
                raise ServiceError(
                    "candidate Runtime readiness failed",
                    status=503,
                    code="runtime_update_readiness_failed",
                )
            return result

    async def post_verify(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            self._validate_request(request, require_maintenance=True)
            with checkpoint_gate(self.platform.repository.data_dir):
                checkpoint = self.repository.checkpoint(str(request["checkpoint_id"]))
                if not checkpoint:
                    self._conflict("approved Runtime update checkpoint was not found")
                self._validate_checkpoint(request, checkpoint)
                target = self._effective_target(request)
                try:
                    verification = await self._durable_io(
                        self.storage.verify_source
                        if target.get("kind") == "runtime_source_v1"
                        else self.storage.verify,
                        checkpoint["manifest"],
                        accepted_paths(self.repository, checkpoint),
                    )
                except RuntimeUpdateStorageError as error:
                    self._storage_error(error)
                preserved = verification["preserved"]
                if target.get("kind") in {"incus_image", "runtime_source_v1"}:
                    installed = self._target_identity(target)
                    identity_matches = installed == target
                else:
                    installed = self._installed_identity()
                    identity_matches = (
                        installed["version"] == target["version"]
                        and installed["source_commit"] == target["source_commit"]
                        and installed["runtime_digest"] == target["runtime_digest"]
                        and installed["data_schema"] >= target["data_schema"]
                    )
                result = {
                    "operation_id": request["operation_id"],
                    "generation": request["generation"],
                    "verified": preserved and identity_matches,
                    "data_preserved": preserved,
                    "installed_identity_matches": identity_matches,
                    "manifest_digest": verification["manifest_digest"],
                    "data_verification": verification,
                    **(
                        {"data_loss_accepted": True}
                        if verification.get("accepted_removed", 0)
                        else {}
                    ),
                    "installed": installed,
                    "verified_at": iso(),
                }
                self._record(request, "post_verify", result)
                if not result["verified"]:
                    code = (
                        "runtime_update_data_not_preserved"
                        if not preserved
                        else "runtime_update_identity_mismatch"
                    )
                    _LOGGER.warning(
                        "Runtime update verification failed",
                        extra={
                            "event": "runtime_update_verification_failure",
                            "operation_id": request["operation_id"],
                            "fence": request["generation"],
                            "phase": "post_verify",
                            "error": code,
                            "data_preserved": preserved,
                            "installed_identity_matches": identity_matches,
                            **{
                                "data_" + key: value
                                for key, value in verification.get("changes", {}).items()
                                if key in {"added", "removed", "changed"} and isinstance(value, int)
                            },
                        },
                    )
                    raise ServiceError(
                        "Runtime data differs from the pre-update checkpoint"
                        if not preserved
                        else "Installed Runtime does not match the approved target",
                        status=409,
                        code=code,
                    )
                return result

    async def restore_ready(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        """Prove source restoration is safe before the gateway stops this process."""
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            self._validate_request(request, require_maintenance=True)
            with checkpoint_gate(self.platform.repository.data_dir):
                await self._verify_source_restore(request)
                result = {
                    "operation_id": request["operation_id"],
                    "generation": request["generation"],
                    "checkpoint_id": request["checkpoint_id"],
                    "restore_ready": True,
                    "checked_at": iso(),
                }
                self._record(request, "restore_ready", result)
                return result

    async def _verify_source_restore(self, request: Mapping[str, Any]) -> None:
        maintenance = self._maintenance
        steps = self.repository.operation(str(request["operation_id"])).get("steps") or {}
        checkpoint_id = str(maintenance.get("checkpoint_id") or "")
        if (
            maintenance.get("kind") != "runtime_source"
            or maintenance.get("phase") != "checkpointed"
            or not maintenance.get("dispatch_paused")
            or steps.get("resume")
            or not checkpoint_id
            or request.get("checkpoint_id", checkpoint_id) != checkpoint_id
            or self._active_counts(include_leases=False)["total"]
        ):
            self._restore_unsafe()
        checkpoint = self.repository.checkpoint(checkpoint_id)
        self._validate_checkpoint(request, checkpoint)
        try:
            verification = await self._durable_io(
                self.storage.verify_source, checkpoint["manifest"]
            )
        except RuntimeUpdateStorageError as error:
            self._storage_error(error)
        if not verification["preserved"]:
            self._restore_unsafe()

    @staticmethod
    def _restore_unsafe() -> None:
        raise ServiceError(
            "Runtime cannot prove source restoration preserves checkpoint data",
            status=409,
            code="runtime_source_restore_unsafe",
        )

    async def recover(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            self._validate_request(request, require_maintenance=True)
            action = str(request["action"])
            phase = "needs_operator" if action == "needs_operator" else "recovering"
            if action == "approve_newer_target":
                newer = dict(request.get("newer_target") or {})
                current = self._effective_target(request)
                if (
                    self._version_key(str(newer.get("version") or ""))
                    < self._version_key(str(current.get("version") or ""))
                    or int(newer.get("data_schema") or 0) < int(current["data_schema"])
                    or (
                        newer.get("source_commit") == current.get("source_commit")
                        and newer.get("runtime_digest") == current.get("runtime_digest")
                    )
                ):
                    raise ServiceError(
                        "approved recovery target is not a newer compatible target",
                        status=409,
                        code="runtime_update_recovery_target_invalid",
                    )
                self._maintenance["recovery_target"] = newer
            self._maintenance.update(
                {
                    "phase": phase,
                    "dispatch_paused": True,
                    "reason_code": request["reason_code"],
                    "updated_at": iso(),
                }
            )
            await self._durable_io(self.repository.save_maintenance, dict(self._maintenance))
            result = {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "state": phase,
                "dispatch_paused": True,
                "allowed_actions": (
                    ["retry_selected_target", "check_newer_fix", "contact_operator"]
                    if phase == "recovering"
                    else ["check_newer_fix", "contact_operator"]
                ),
                "effective_target": self._effective_target(request),
                "version_rollback_allowed": False,
                "updated_at": iso(),
            }
            self._record(request, "recovery", result)
            return result

    async def resume(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            # A response can be lost after the durable resume completed.
            previous = self.repository.operation(str(request["operation_id"]))
            completed = previous.get("steps", {}).get("resume")
            if completed and not self.repository.maintenance():
                if (
                    previous.get("generation") != request["generation"]
                    or previous.get("target") != request["target"]
                ):
                    self._conflict("Runtime resume identity does not match")
                return completed
            self._validate_request(request, require_maintenance=True)
            operation = self.repository.operation(str(request["operation_id"]))
            verified = operation.get("steps", {}).get("post_verify", {}).get("verified") is True
            if not verified:
                raise ServiceError(
                    "Runtime cannot resume before successful post-verification",
                    status=409,
                    code="runtime_update_not_verified",
                )
            result = {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "resumed": True,
                "dispatch_paused": False,
                "resumed_at": iso(),
            }
            # Persist the authorized outcome first. If clearing maintenance or
            # returning the response is interrupted, the same fenced request
            # can finish safely without dispatching work twice.
            self._record(request, "resume", result)
            await self._durable_io(self.repository.clear_maintenance)
            self._maintenance = {}
            self.platform.organization_connector.resume_dispatch()
            return result

    async def abort_unchanged(
        self, request: Mapping[str, Any], *, update_token: str | None = None
    ) -> dict[str, Any]:
        """Reopen dispatch after a deferred drain, only if nothing was changed."""
        self._authorize(update_token)
        async with self._lock, _UpdateCommand(self.platform.repository.data_dir):
            previous = self.repository.operation(str(request["operation_id"]))
            completed = previous.get("steps", {}).get("abort_unchanged")
            if completed and not self.repository.maintenance():
                if (
                    previous.get("generation") != request["generation"]
                    or previous.get("target") != request["target"]
                ):
                    self._conflict("Runtime abort identity does not match")
                return completed
            self._validate_request(request, require_maintenance=True)
            maintenance = self._maintenance
            abortable = _ABORTABLE_PHASES
            if maintenance.get("kind") == "runtime_source":
                # Checkpoint never mutates source; after a restore the installed
                # identity below must equal the pre-drain identity exactly.
                abortable = abortable | {"checkpointed"}
            if maintenance.get("phase") not in abortable:
                raise ServiceError(
                    "Runtime maintenance can no longer be aborted unchanged",
                    status=409,
                    code="runtime_update_abort_unsafe",
                )
            if maintenance.get("installed_before") != self._composite_identity():
                raise ServiceError(
                    "Runtime source changed during maintenance; recovery is required",
                    status=409,
                    code="runtime_update_abort_unsafe",
                )
            if maintenance.get("phase") == "checkpointed":
                with checkpoint_gate(self.platform.repository.data_dir):
                    await self._verify_source_restore(request)
            result = {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "aborted_unchanged": True,
                "dispatch_paused": False,
                "aborted_at": iso(),
            }
            # Persist the outcome before reopening dispatch so a lost reply is
            # replayed instead of repeating the release.
            self._record(request, "abort_unchanged", result)
            await self._durable_io(self.repository.clear_maintenance)
            self._maintenance = {}
            self.platform.organization_connector.resume_dispatch()
            return result

    @staticmethod
    def _authorize(supplied: str | None) -> None:
        expected = (
            os.getenv("RUNTIME_UPDATE_SERVICE_TOKEN", "").strip()
            or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "").strip()
        )
        if not expected or not supplied or not hmac.compare_digest(supplied, expected):
            raise ServiceError(
                "Runtime update service identity is required",
                status=401,
                code="runtime_update_unauthorized",
            )

    def _composite_identity(self) -> dict[str, Any]:
        """Every identity an update could change: process, image and source."""
        return {
            "process": self._installed_identity(),
            "image": incus_installed_identity(),
            "source": source_installed_identity(),
        }

    def _target_identity(self, target: Mapping[str, Any]) -> dict[str, Any]:
        """Installed identity of the same kind as the requested target."""
        kind = target.get("kind")
        if kind == "incus_image":
            return incus_installed_identity()
        if kind == "runtime_source_v1":
            return source_installed_identity()
        return self._installed_identity()

    def _effective_target(self, request: Mapping[str, Any]) -> dict[str, Any]:
        recovery = self._maintenance.get("recovery_target")
        return dict(recovery) if isinstance(recovery, Mapping) else dict(request["target"])

    @staticmethod
    def _version_key(value: str) -> tuple[int, int, int, str]:
        match = __import__("re").fullmatch(
            r"v?(\d+)\.(\d+)\.(\d+)(?:[-+]([A-Za-z0-9.-]+))?",
            value,
        )
        if match is None:
            raise ServiceError(
                "Runtime update target version is invalid",
                status=409,
                code="runtime_update_recovery_target_invalid",
            )
        major, minor, patch = (int(match.group(index)) for index in range(1, 4))
        return major, minor, patch, str(match.group(4) or "")

    def _validate_request(
        self, request: Mapping[str, Any], *, require_maintenance: bool = False
    ) -> None:
        existing = self.repository.operation(str(request["operation_id"]))
        if existing:
            if int(request["generation"]) < int(existing.get("generation") or 0):
                raise ServiceError(
                    "stale Runtime update generation",
                    status=409,
                    code="runtime_update_stale_generation",
                )
            if existing.get("target") != request["target"]:
                self._conflict("Runtime update target is immutable after preparation")
        self._maintenance = self.repository.maintenance()
        maintenance = self._maintenance
        if require_maintenance and not maintenance:
            self._conflict("Runtime update maintenance fence is not active")
        if maintenance:
            if maintenance.get("operation_id") != request["operation_id"]:
                self._conflict("another Runtime update owns the maintenance fence")
            if int(maintenance.get("generation") or 0) != int(request["generation"]):
                raise ServiceError(
                    "Runtime update maintenance generation does not match",
                    status=409,
                    code="runtime_update_stale_generation",
                )
            if maintenance.get("target") != request["target"]:
                self._conflict("Runtime update maintenance target does not match")

    def _record(self, request: Mapping[str, Any], step: str, result: Mapping[str, Any]) -> None:
        existing = self.repository.operation(str(request["operation_id"]))
        steps = dict(existing.get("steps") or {})
        steps[step] = dict(result)
        self.repository.save_operation(
            {
                "operation_id": request["operation_id"],
                "generation": request["generation"],
                "target": dict(request["target"]),
                "steps": steps,
                "updated_at": iso(),
            }
        )

    def _validate_checkpoint(
        self, request: Mapping[str, Any], checkpoint: Mapping[str, Any]
    ) -> None:
        if (
            checkpoint.get("operation_id") != request["operation_id"]
            or int(checkpoint.get("generation") or 0) != int(request["generation"])
            or checkpoint.get("target") != request["target"]
        ):
            self._conflict("Runtime update checkpoint does not match the selected target")

    def _active_counts(self, *, include_leases=True, business_only=False) -> dict[str, int]:
        try:
            kanban_workers = len(self.platform.kanban.active_agent_ids())
        except ServiceError as error:
            raise ServiceError(
                "Runtime cannot verify active Kanban work",
                status=503,
                code="runtime_update_activity_unavailable",
            ) from error
        counts = {
            "conversations": sum(
                1
                for entry in self.platform.conversation_runs._active.values()
                if entry.task is not None and not entry.task.done()
            ),
            "teams": sum(
                1
                for entry in self.platform.team_runs._active.values()
                if entry.task is not None and not entry.task.done()
            ),
            "organization_commands": len(self._active_organization_commands),
            "cron_executions": self.platform.cron.active_execution_count,
            "kanban_workers": kanban_workers,
        }
        try:
            counts["workspace_activity"] = int(
                include_leases
                and activity_present(
                    self.platform.repository.data_dir,
                    business_only=business_only,
                )
            )
        except StoreError as error:
            raise ServiceError(
                "Runtime cannot verify workspace activity",
                status=503,
                code="runtime_update_activity_unavailable",
            ) from error
        counts["total"] = sum(counts.values())
        return counts

    async def _cancel_active(self) -> None:
        if getattr(self.platform, "team_rooms", None) is not None:
            await self.platform.team_rooms.shutdown()
        await self.platform.conversation_runs.shutdown()
        if getattr(self.platform, "organization_team_executions", None) is not None:
            await self.platform.organization_team_executions.shutdown()
        if getattr(self.platform, "personal_delegated_executions", None) is not None:
            await self.platform.personal_delegated_executions.shutdown()
        await self.platform.team_runs.shutdown()
        self.platform.kanban.cancel_active_tasks_for_update()
        await self.platform.organization_connector.cancel_active_commands()

    @staticmethod
    def _installed_identity() -> dict[str, Any]:
        return {
            "version": os.getenv("XNOBRAIN_VERSION", "dev"),
            "source_commit": os.getenv("XNOBRAIN_SOURCE_COMMIT", ""),
            "runtime_digest": os.getenv("XNOBRAIN_RUNTIME_DIGEST", ""),
            "data_schema": int(os.getenv("RUNTIME_DATA_SCHEMA", "1")),
        }

    @staticmethod
    def _conflict(message: str) -> None:
        raise ServiceError(message, status=409, code="runtime_update_fence_conflict")

    @staticmethod
    def _storage_error(
        error: RuntimeUpdateStorageError,
        *,
        request: Mapping[str, Any] | None = None,
        phase: str = "",
    ) -> None:
        if request is not None:
            _LOGGER.warning(
                "Runtime update storage validation failed",
                extra={
                    "event": "runtime_update_storage_failure",
                    "operation_id": request["operation_id"],
                    "fence": request["generation"],
                    "phase": phase,
                    "error": error.code,
                    "error_type": type(error).__name__,
                    **{
                        key: value
                        for key, value in error.diagnostics.items()
                        if key in {"storage_check", "storage_root", "relative_path"}
                    },
                },
            )
        raise ServiceError(str(error), status=409, code=error.code) from error


class _UpdateCommand:
    """Hold the cross-process command lock across awaits and translate gate errors."""

    def __init__(self, root):
        self.context = update_operation(root)

    async def __aenter__(self):
        try:
            self.context.__enter__()
        except StoreError as error:
            raise ServiceError(
                "Another update command is active or storage is unavailable",
                status=409,
                code="runtime_update_fence_conflict",
            ) from error
        return self

    async def __aexit__(self, kind, error, traceback):
        self.context.__exit__(kind, error, traceback)
        if isinstance(error, StoreError) and error.code == "custom_page_jobs_active":
            raise ServiceError(
                "Runtime must be fully drained before storage verification",
                status=409,
                code="runtime_update_not_drained",
            ) from error
