"""Durable learning history events and retention (metadata only, never content)."""

from __future__ import annotations

import shutil
import time
import uuid
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..repositories.base import StoreError
from .base import ServiceError, iso, utc_now

# record status -> event action
ACTIONS = {
    "applied": "applied",
    "conflict": "conflict",
    "undone": "undone",
    "rejected": "rejected",
    "expired": "expired",
    "blocked": "safety_blocked",
    "failed": "failed",
    "recovery_required": "recovery_required",
}
OPEN = {"staged", "checking", "pending_review", "ready", "applying", "undoing", "recovery_required"}
PAYLOADS = ("candidate.json", "checkpoint.json", "undo-checkpoint.json")
FLOOR_DAYS = 90  # receipts and history outlive payloads (contract: at least 90 days)
THROTTLE_SECONDS = 60


def parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


class LearningHistory:
    def __init__(self, learning):
        self.learning = learning
        self.store = learning.store
        self._swept: dict[str, float] = {}

    # -- events ------------------------------------------------------------
    def emit(self, root: Path, record: dict, action: str) -> None:
        """Persist one safe summary event; the record's content never enters it."""
        now = iso()
        is_proposal = str(record.get("id", "")).startswith("lp_")
        decision = record.get("decision") if isinstance(record.get("decision"), dict) else {}
        event = {
            "id": "le_" + f"{time.time_ns():020d}" + uuid.uuid4().hex[:8],
            "created_at": now,
            "review_id": record.get("review_id") if is_proposal else record.get("id"),
            "proposal_id": record.get("id") if is_proposal else None,
            "revision": record.get("revision"),
            "subsystem": record.get("subsystem"),
            "action": action,
            "outcome": record.get("status"),
            "decision_kind": decision.get("kind"),
            "reason_code": record.get("reason_code"),
            "checks": [
                {k: c.get(k) for k in ("check_id", "result", "reason_code")}
                for c in record.get("checks", [])
            ],
            "undo_available": bool(record.get("undo_available")),
            "undo_expires_at": record.get("undo_expires_at"),
        }
        self.store.write(root / "history" / now[:10] / f"{event['id']}.json", event)

    def events(self, root: Path) -> list[dict]:
        directory = root / "history"
        if directory.is_symlink():
            raise StoreError("invalid learning storage", status=409, code="recovery_required")
        found = []
        for day in directory.iterdir() if directory.is_dir() else ():
            if day.is_symlink() or not day.is_dir():
                continue
            for path in day.glob("*.json"):
                event = self.store.read(path)
                if isinstance(event, dict):
                    found.append(event)
        return found

    # -- retention ---------------------------------------------------------
    def sweep(self, agent_id: str, root: Path, *, force: bool = False) -> None:
        """Expire pending proposals and prune payloads/history; lazy, throttled per scope."""
        key = str(root)
        if not force and time.monotonic() - self._swept.get(key, -THROTTLE_SECONDS) < (
            THROTTLE_SECONDS
        ):
            return
        self._swept[key] = time.monotonic()
        if not root.is_dir():
            return
        settings = self.store.read(root / "settings.json", {})
        days = int(settings.get("retention_days", 90))
        now = utc_now()
        work = []  # nothing to change means no lock is taken
        proposals = root / "proposals"
        if proposals.is_dir() and not proposals.is_symlink():
            for directory in proposals.iterdir():
                if directory.is_dir() and not directory.is_symlink():
                    record = self.store.read(directory / "record.json")
                    if isinstance(record, dict) and self._due(directory, record, days, now):
                        work.append(directory)
        if work:
            with suppress(ServiceError, StoreError, OSError):
                with self.learning.platform.skill_optimizations.writer_lock(agent_id):
                    for directory in work:
                        self._prune(root, directory, days, now)
        self._prune_receipts(root, max(days, FLOOR_DAYS), now)

    @staticmethod
    def _stamp(record, *names):
        for name in names:
            if parse_time(record.get(name)):
                return parse_time(record[name])
        return None

    def _state(self, record, days, now):
        """Return 'expire' | 'payload' | 'remove' | None for one proposal record."""
        status = record.get("status")
        if status in {"pending_review", "ready"}:
            created = self._stamp(record, "created_at")
            return "expire" if created and created + timedelta(days=days) < now else None
        if status in OPEN:
            return None
        undo_until = self._stamp(record, "undo_expires_at")
        if record.get("undo_available") and (not undo_until or undo_until > now):
            return None
        changed = self._stamp(record, "updated_at", "created_at")
        if not changed:
            return None
        if changed + timedelta(days=max(days, FLOOR_DAYS)) < now:
            return "remove"
        if changed + timedelta(days=days) < now and not record.get("payload_pruned"):
            return "payload"
        return None

    def _due(self, directory, record, days, now):
        return self._state(record, days, now) is not None

    def _prune(self, root, directory, days, now):
        record = self.store.read(directory / "record.json")
        if not isinstance(record, dict) or (directory / "journal.json").exists():
            return
        state = self._state(record, days, now)
        if state == "expire":
            self.learning.commits._put(root, record, "expired", "retention_expired")
            for name in PAYLOADS:
                (directory / name).unlink(missing_ok=True)
        elif state == "remove":
            shutil.rmtree(directory, ignore_errors=True)
        elif state == "payload":
            for name in PAYLOADS:
                (directory / name).unlink(missing_ok=True)
            record["payload_pruned"] = True
            self.store.write(directory / "record.json", record)

    def _prune_receipts(self, root, days, now):
        cutoff = now - timedelta(days=days)
        history = root / "history"
        for day in history.iterdir() if history.is_dir() and not history.is_symlink() else ():
            if not day.is_symlink() and day.is_dir() and day.name < cutoff.date().isoformat():
                shutil.rmtree(day, ignore_errors=True)
        for name in ("receipts", "settings-receipts", "settings-snapshots"):
            directory = root / name
            for path in directory.glob("*.json") if directory.is_dir() else ():
                if not path.is_symlink() and path.stat().st_mtime < cutoff.timestamp():
                    path.unlink(missing_ok=True)

    def sweep_all(self) -> None:
        """Startup: every Agent namespace."""
        profiles = self.learning.platform.repository.profiles_root
        if profiles.is_symlink() or not profiles.is_dir():
            return
        for profile in profiles.iterdir():
            contexts = profile / ".xnobrain" / "learning" / "v1" / "contexts"
            if profile.is_symlink() or contexts.is_symlink() or not contexts.is_dir():
                continue
            for root in contexts.iterdir():
                if not root.is_symlink() and root.is_dir():
                    with suppress(StoreError, ServiceError, OSError, ValueError):
                        self.sweep(profile.name, root, force=True)
