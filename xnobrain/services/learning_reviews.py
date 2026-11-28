"""Learning review registry: one active review per namespace, leases and fences.

Admission reuses the Agent execution lease (workspace activity + shared Agent
execution lock), so maintenance, Runtime update/rebalance drains and Agent
deletion treat a review like any other admitted run. The fence is a per-
namespace generation stored on disk: every cancel or reclaim bumps it, so a
worker holding an older token can never stage or finish.
"""

from __future__ import annotations

import shutil
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from ..feature_flags import FEATURE_AUTO_SELF_LEARNING
from ..feature_flags import enabled as feature_enabled
from ..repositories.base import StoreError
from ..repositories.custom_page_locks import ExecutionLease
from .base import ServiceError, iso

LEASE_SECONDS = 120.0
LIVE = {"queued", "running", "cancelling"}
_TRIGGERS = {"memory", "skills", "both"}


@dataclass
class _Active:
    lease: ExecutionLease
    task: Any = None


class LearningReviews:
    def __init__(self, learning):
        self.learning = learning
        self.clock = time.time
        self.active: dict[str, _Active] = {}

    @property
    def _lock(self):
        return self.learning.platform.repository._lock

    # -- persistence -------------------------------------------------------
    def _registry(self, root):
        value = self.learning.store.read(root / "registry.json", {})
        return {"generation": 0, "active": None, "deferred": None, "source_watermarks": {}, **value}

    def source_watermark(self, root, session_id, subsystem):
        return self._registry(root)["source_watermarks"].get(session_id, {}).get(subsystem, 0)

    def _save_registry(self, root, registry):
        self.learning.store.write(root / "registry.json", registry)

    def _path(self, root, review_id):
        return root / "reviews" / review_id / "record.json"

    def _read(self, root, review_id):
        record = self.learning.store.read(self._path(root, review_id))
        if not isinstance(record, dict):
            raise ServiceError("learning record not found", status=404, code="learning_not_found")
        return record

    def _put(self, root, record, status=None, reason=None):
        if status:
            record["status"] = status
            record["reason_code"] = reason
            if status not in LIVE:
                record["completed_at"] = iso()
        record["updated_at"] = iso()
        self.learning.store.write(self._path(root, record["id"]), record)
        if status == "no_op":
            self.learning.history.emit(root, record, "no_op")

    def _discard_partial(self, root):
        """Partial staging is never applied; publication is by atomic rename."""
        for child in root.glob(".proposal-*"):
            shutil.rmtree(child, ignore_errors=True)

    # -- admission ---------------------------------------------------------
    def trigger(self, agent_id: str, scope: dict, source: dict) -> dict:
        """Admit, coalesce or no-op a trigger; reviewing itself spends no model calls here.

        `source` holds only ids, a digest and a high-water mark, never a transcript.
        """
        kind = source.get("trigger")
        if kind not in _TRIGGERS or not feature_enabled(FEATURE_AUTO_SELF_LEARNING):
            return {"status": "skipped", "reason_code": "learning_unavailable"}
        root = self.learning.store.scope_root(agent_id, scope)
        with self._lock:
            self.learning._recover_settings(root)
            settings = self.learning.store.read(root / "settings.json", {})
            wanted = ("memory", "skills") if kind == "both" else (kind,)
            if not settings.get("enabled") or not any(
                settings.get(name, {}).get("enabled") for name in wanted
            ):
                return {"status": "skipped", "reason_code": "learning_disabled"}
            registry = self._registry(root)
            if registry["active"]:
                active = self._read(root, registry["active"])
                if active["status"] in LIVE and active.get("lease_expires_at", 0) < self.clock():
                    self._cancel_root(root, "lease_expired")
                    registry = self._registry(root)
            high_water = source.get("high_water")
            session = source.get("session_id")
            watermarks = registry["source_watermarks"].get(session, {})
            if not isinstance(high_water, int) or all(
                high_water <= watermarks.get(name, 0) for name in wanted
            ):
                return self._no_op(agent_id, scope, root, source, "nothing_eligible")
            if registry["active"]:
                # Bounded: one deferred slot, keeping only the newest high-water mark.
                deferred = registry["deferred"]
                if (
                    not deferred
                    or deferred["session_id"] != session
                    or deferred["high_water"] < high_water
                ):
                    keys = ("trigger", "session_id", "run_id", "high_water", "snapshot_digest")
                    registry["deferred"] = {key: source.get(key) for key in keys}
                    self._save_registry(root, registry)
                return {"status": "deferred", "reason_code": "review_active"}
            # Maintenance and Agent deletion refuse here exactly like other runs.
            lease = ExecutionLease(self.learning.platform.repository.data_dir, agent_id)
            try:
                registry["generation"] += 1
                record = {
                    "id": "lr_" + uuid.uuid4().hex,
                    "schema_version": 1,
                    "revision": 1,
                    "agent_id": agent_id,
                    "context_id": scope["context_id"],
                    "trigger": kind,
                    "created_at": iso(),
                    "source_session_id": source.get("session_id"),
                    "source_run_id": source.get("run_id"),
                    "source_high_water": high_water,
                    "snapshot_digest": source.get("snapshot_digest"),
                    "fence": registry["generation"],
                    "lease_expires_at": self.clock() + LEASE_SECONDS,
                }
                self._put(root, record, "running")
                registry["active"] = record["id"]
                self._save_registry(root, registry)
            except BaseException:
                lease.close()
                raise
            self.active[record["id"]] = _Active(lease)
            return dict(record)

    def _no_op(self, agent_id, scope, root, source, reason):
        record = {
            "id": "lr_" + uuid.uuid4().hex,
            "schema_version": 1,
            "revision": 1,
            "agent_id": agent_id,
            "context_id": scope["context_id"],
            "trigger": source["trigger"],
            "created_at": iso(),
            "source_session_id": source.get("session_id"),
            "source_run_id": source.get("run_id"),
        }
        self._put(root, record, "no_op", reason)
        return dict(record)

    def attach(self, review_id: str, task) -> None:
        """Keep the lease until the worker task really ends."""
        entry = self.active.get(review_id)
        if entry is None:
            return
        entry.task = task
        task.add_done_callback(lambda _task: self._release(review_id))

    def _release(self, review_id):
        entry = self.active.pop(review_id, None)
        if entry is not None:
            entry.lease.close()

    # -- fence -------------------------------------------------------------
    def require_fence(self, agent_id: str, scope: dict, review: dict) -> dict:
        """Raise unless this review is still the live, unexpired, enabled owner."""
        root = self.learning.store.scope_root(agent_id, scope, create=False)
        with self._lock:
            registry = self._registry(root)
            record = self._read(root, review.get("id", "lr_missing"))
            settings = self.learning.store.read(root / "settings.json", {})
            if (
                registry["generation"] != review.get("fence")
                or registry["active"] != record["id"]
                or record["fence"] != review.get("fence")
                or record["status"] != "running"
                or record["lease_expires_at"] < self.clock()
                or not settings.get("enabled")
            ):
                raise ServiceError("review was fenced", status=409, code="review_fenced")
            return record

    def heartbeat(self, agent_id: str, scope: dict, review: dict) -> None:
        with self._lock:
            record = self.require_fence(agent_id, scope, review)
            record["lease_expires_at"] = self.clock() + LEASE_SECONDS
            root = self.learning.store.scope_root(agent_id, scope, create=False)
            self._put(root, record)

    def finish(
        self, agent_id: str, scope: dict, review: dict, status: str, reason: str | None = None
    ):
        """End a review; return the coalesced trigger (if any) for the caller to re-submit."""
        root = self.learning.store.scope_root(agent_id, scope, create=False)
        deferred = None
        with self._lock:
            registry = self._registry(root)
            record = self._read(root, review["id"])
            if registry["generation"] == review.get("fence") and record["status"] == "running":
                self._put(root, record, status, reason)
                if status in {"completed", "no_op"}:
                    watermarks = registry["source_watermarks"]
                    session = record["source_session_id"]
                    previous = watermarks.pop(session, {})
                    kinds = (
                        ("memory", "skills")
                        if record["trigger"] == "both"
                        else (record["trigger"],)
                    )
                    for kind in kinds:
                        previous[kind] = max(previous.get(kind, 0), record["source_high_water"])
                    watermarks[session] = previous
                    if len(watermarks) > 256:
                        del watermarks[next(iter(watermarks))]
                deferred, registry["deferred"] = registry["deferred"], None
            elif record["status"] == "cancelling":
                # The fence was bumped by cancel; only the lease was waiting for us.
                self._put(root, record, "cancelled", record.get("reason_code"))
            if registry["active"] == record["id"]:
                registry["active"] = None
            self._save_registry(root, registry)
        self._release(record["id"])
        return self._read(root, record["id"]), deferred

    # -- cancel and recovery ----------------------------------------------
    def cancel(self, agent_id: str, scope: dict, review_id: str, reason: str = "user_stop") -> dict:
        root = self.learning.store.scope_root(agent_id, scope, create=False)
        with self._lock:
            self._cancel_root(root, reason, review_id=review_id)
            return self._read(root, review_id)

    def cancel_agent(self, agent_id: str, reason: str, *, run_id: str | None = None) -> None:
        """Cancel every namespace's review for an Agent (new turn, stop, delete)."""
        try:
            profile = self.learning.platform.repository.profile_path(agent_id)
        except StoreError:
            return
        contexts = profile / ".xnobrain" / "learning" / "v1" / "contexts"
        if contexts.is_symlink() or not contexts.is_dir():
            return
        with self._lock:
            for root in contexts.iterdir():
                if not root.is_symlink() and root.is_dir():
                    self._cancel_root(root, reason, run_id=run_id)

    def cancel_root(self, root, reason: str) -> None:
        with self._lock:
            self._cancel_root(root, reason)

    def _cancel_root(self, root, reason, *, run_id=None, review_id=None):
        registry = self._registry(root)
        if not registry["active"] or review_id not in {None, registry["active"]}:
            return
        record = self._read(root, registry["active"])
        if run_id and record.get("source_run_id") != run_id:
            return
        registry["generation"] += 1
        registry["deferred"] = None
        entry = self.active.get(record["id"])
        running = entry is not None and entry.task is not None and not entry.task.done()
        if running:
            # The worker may be mid-model-call: keep the lease until it ends.
            self._put(root, record, "cancelling", reason)
            entry.task.cancel()
        else:
            self._put(root, record, "cancelled", reason)
            registry["active"] = None
            self._release(record["id"])
        self._discard_partial(root)
        self._save_registry(root, registry)

    def recover(self) -> int:
        """Startup: fence and fail every review this process does not own; never replay."""
        count = 0
        profiles = self.learning.platform.repository.profiles_root
        if profiles.is_symlink() or not profiles.is_dir():
            return 0
        with self._lock:
            for profile in profiles.iterdir():
                contexts = profile / ".xnobrain" / "learning" / "v1" / "contexts"
                if profile.is_symlink() or contexts.is_symlink() or not contexts.is_dir():
                    continue
                for root in contexts.iterdir():
                    if root.is_symlink() or not root.is_dir():
                        continue
                    with suppress(StoreError, ServiceError):
                        count += self._recover_root(root)
        return count

    def _recover_root(self, root) -> int:
        registry = self._registry(root)
        changed = 0
        reviews = root / "reviews"
        for child in reviews.iterdir() if reviews.is_dir() and not reviews.is_symlink() else ():
            record = self.learning.store.read(child / "record.json")
            if (
                isinstance(record, dict)
                and record.get("status") in LIVE
                and record["id"] not in self.active
            ):
                self._put(root, record, "failed", "runtime_restarted")
                changed += 1
        if changed or registry["active"] or registry["deferred"]:
            registry["generation"] += 1
            registry["active"] = registry["deferred"] = None
            self._save_registry(root, registry)
        self._discard_partial(root)
        return changed
