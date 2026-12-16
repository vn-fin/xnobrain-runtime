"""Atomic persistence for unified workflow execution events and delivery ledgers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .base import StoreError
from .file_lock import FileLock

_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,160}$")


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_write_json(path: Path, payload: Mapping[str, Any], *, mode: int = 0o640) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


class WorkflowExecutionRepository:
    """Durable, atomic local storage for R2 execution events, run state, and deliveries."""

    def __init__(self, data_dir: Path | str):
        self.root = Path(data_dir) / "workflow-executions"
        self.runs_dir = self.root / "runs"
        self.lineages_dir = self.root / "lineages"
        self.deliveries_dir = self.root / "deliveries"
        self.events_path = self.root / "events.jsonl"
        self._lock = threading.RLock()
        self._event_ids: set[str] = set()
        self._last_sequence = 0
        self._index_loaded = False
        for directory in (self.root, self.runs_dir, self.lineages_dir, self.deliveries_dir):
            if directory.is_symlink():
                raise StoreError("invalid workflow execution storage directory")
            directory.mkdir(parents=True, exist_ok=True, mode=0o750)

    @staticmethod
    def _validate_id(value: Any, label: str) -> str:
        text = str(value or "").strip()
        if not text or not _SAFE_ID.fullmatch(text) or text in {".", ".."} or "/" in text:
            raise StoreError(f"invalid {label}", status=400, code="invalid_identifier")
        return text

    def _ensure_index_locked(self) -> None:
        if self._index_loaded:
            return
        self._event_ids.clear()
        self._last_sequence = 0
        if self.events_path.is_file():
            try:
                with self.events_path.open("r", encoding="utf-8") as handle:
                    for raw_line in handle:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(item, dict):
                            continue
                        event_id = str(item.get("event_id") or "")
                        if event_id:
                            self._event_ids.add(event_id)
                        seq = int(item.get("sequence") or 0)
                        if seq > self._last_sequence:
                            self._last_sequence = seq
            except OSError:
                pass
        self._index_loaded = True

    def append_event(self, event: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        """Append an execution event idempotently.

        Returns ``(persisted_event, inserted)``. Duplicate ``event_id`` values
        are ignored and return the previously persisted event with ``inserted=False``.
        """
        event_id = self._validate_id(event.get("event_id"), "event_id")
        with self._lock:
            self._ensure_index_locked()
            if event_id in self._event_ids:
                existing = self._find_event_locked(event_id)
                return (existing if existing is not None else dict(event)), False
            self._last_sequence += 1
            record = dict(event)
            record["event_id"] = event_id
            record["sequence"] = self._last_sequence
            encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            self.events_path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            self._event_ids.add(event_id)
            return record, True

    def _find_event_locked(self, event_id: str) -> dict[str, Any] | None:
        if not self.events_path.is_file():
            return None
        try:
            with self.events_path.open("r", encoding="utf-8") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and item.get("event_id") == event_id:
                        return item
        except OSError:
            return None
        return None

    def list_events(
        self,
        *,
        after_sequence: int = 0,
        limit: int = 100,
        org_id: str | None = None,
        team_id: str | None = None,
        workflow_id: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        include_test: bool = False,
    ) -> list[dict[str, Any]]:
        """Read durable events in sequence order for Control recovery/reconciliation."""
        clamped_limit = max(1, min(500, int(limit or 100)))
        cursor = max(0, int(after_sequence or 0))
        results: list[dict[str, Any]] = []
        with self._lock:
            if not self.events_path.is_file():
                return []
            with self.events_path.open("r", encoding="utf-8") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    if int(item.get("sequence") or 0) <= cursor:
                        continue
                    if not include_test and item.get("run_kind") == "test":
                        continue
                    event_org_id = item.get("organization_id") or item.get("org_id")
                    if org_id is not None and event_org_id != org_id:
                        continue
                    if team_id is not None and item.get("team_id") != team_id:
                        continue
                    if workflow_id is not None and item.get("workflow_id") != workflow_id:
                        continue
                    if run_id is not None and item.get("run_id") != run_id:
                        continue
                    if task_id is not None and item.get("task_id") != task_id:
                        continue
                    results.append(item)
                    if len(results) >= clamped_limit:
                        break
        return results

    def last_sequence(self) -> int:
        with self._lock:
            self._ensure_index_locked()
            return self._last_sequence

    def get_run_state(self, run_id: str) -> dict[str, Any] | None:
        safe_id = self._validate_id(run_id, "run_id")
        path = self.runs_dir / f"{safe_id}.json"
        with self._lock:
            if not path.is_file():
                return None
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            return item if isinstance(item, dict) else None

    def put_run_state(self, run_id: str, state: Mapping[str, Any]) -> dict[str, Any]:
        safe_id = self._validate_id(run_id, "run_id")
        path = self.runs_dir / f"{safe_id}.json"
        payload = dict(state)
        with self._lock:
            _atomic_write_json(path, payload)
            raw_parent = str(payload.get("parent_run_id") or "").strip()
            effective_root = (
                self._validate_id(raw_parent, "parent_run_id") if raw_parent else safe_id
            )
            lineage_path = self.lineages_dir / f"{effective_root}.json"
            if raw_parent or lineage_path.is_file():
                self._upsert_lineage_from_state_locked(effective_root, safe_id, payload)
        return payload

    @staticmethod
    def _attempt_entry_from_state(run_id: str, state: Mapping[str, Any]) -> dict[str, Any]:
        attempt_no = max(1, int(state.get("attempt_no") or state.get("attempt") or 1))
        timestamps = state.get("timestamps") if isinstance(state.get("timestamps"), Mapping) else {}
        ended_at = (
            timestamps.get("completed_at")
            or timestamps.get("failed_at")
            or timestamps.get("canceled_at")
            or timestamps.get("result_ready_at")
        )
        return {
            "attempt": attempt_no,
            "attempt_no": attempt_no,
            "attempt_id": state.get("attempt_id"),
            "run_id": run_id,
            "runtime_task_id": state.get("runtime_task_id"),
            "status": state.get("status"),
            "started_at": timestamps.get("started_at"),
            "ended_at": ended_at,
            "error_code": state.get("error_code"),
        }

    def _read_lineage_locked(self, safe_root: str) -> dict[str, Any] | None:
        path = self.lineages_dir / f"{safe_root}.json"
        if not path.is_file():
            return None
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return item if isinstance(item, dict) else None

    def _merge_lineage_attempts_locked(
        self, safe_root: str, entries: list[Mapping[str, Any]]
    ) -> dict[str, Any]:
        existing = self._read_lineage_locked(safe_root)
        by_run_id: dict[str, dict[str, Any]] = {}
        if existing is not None:
            for item in existing.get("attempts") or []:
                if isinstance(item, Mapping):
                    rid = str(item.get("run_id") or "").strip()
                    if rid:
                        by_run_id[rid] = dict(item)
        for entry in entries:
            rid = str(entry.get("run_id") or "").strip()
            if not rid:
                continue
            merged = dict(by_run_id.get(rid) or {})
            for key, value in entry.items():
                if value is not None or key not in merged:
                    merged[key] = value
            att_no = max(1, int(merged.get("attempt_no") or merged.get("attempt") or 1))
            merged["attempt"] = att_no
            merged["attempt_no"] = att_no
            merged["run_id"] = rid
            by_run_id[rid] = merged
        ordered = sorted(
            by_run_id.values(),
            key=lambda item: (
                int(item.get("attempt_no") or item.get("attempt") or 1),
                str(item.get("run_id") or ""),
            ),
        )
        payload = {"root_run_id": safe_root, "attempts": ordered}
        _atomic_write_json(self.lineages_dir / f"{safe_root}.json", payload)
        return payload

    def _upsert_lineage_from_state_locked(
        self, safe_root: str, run_id: str, state: Mapping[str, Any]
    ) -> dict[str, Any]:
        entries: list[Mapping[str, Any]] = []
        if safe_root != run_id:
            existing = self._read_lineage_locked(safe_root)
            has_root = existing is not None and any(
                isinstance(item, Mapping) and str(item.get("run_id") or "") == safe_root
                for item in (existing.get("attempts") or [])
            )
            if not has_root:
                root_state = self.get_run_state(safe_root)
                if root_state is not None:
                    entries.append(self._attempt_entry_from_state(safe_root, root_state))
        entries.append(self._attempt_entry_from_state(run_id, state))
        return self._merge_lineage_attempts_locked(safe_root, entries)

    def get_lineage(self, root_run_id: str) -> dict[str, Any] | None:
        safe_root = self._validate_id(root_run_id, "root_run_id")
        with self._lock:
            return self._read_lineage_locked(safe_root)

    def record_lineage_attempt(
        self, root_run_id: str, attempt_entry: Mapping[str, Any]
    ) -> dict[str, Any]:
        safe_root = self._validate_id(root_run_id, "root_run_id")
        self._validate_id(attempt_entry.get("run_id"), "run_id")
        with self._lock:
            entries: list[Mapping[str, Any]] = []
            existing = self._read_lineage_locked(safe_root)
            has_root = existing is not None and any(
                isinstance(item, Mapping) and str(item.get("run_id") or "") == safe_root
                for item in (existing.get("attempts") or [])
            )
            if not has_root and str(attempt_entry.get("run_id") or "") != safe_root:
                root_state = self.get_run_state(safe_root)
                if root_state is not None:
                    entries.append(self._attempt_entry_from_state(safe_root, root_state))
            entries.append(attempt_entry)
            return self._merge_lineage_attempts_locked(safe_root, entries)

    def update_lineage_attempt(
        self,
        root_run_id: str,
        run_id: str,
        *,
        status: str,
        started_at: str | None = None,
        ended_at: str | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any] | None:
        safe_root = self._validate_id(root_run_id, "root_run_id")
        safe_run = self._validate_id(run_id, "run_id")
        with self._lock:
            state = self.get_run_state(safe_run)
            entry: dict[str, Any] = (
                self._attempt_entry_from_state(safe_run, state)
                if state is not None
                else {"run_id": safe_run, "attempt": 1, "attempt_no": 1}
            )
            entry["status"] = status
            if started_at is not None:
                entry["started_at"] = started_at
            if ended_at is not None:
                entry["ended_at"] = ended_at
            if error_code is not None:
                entry["error_code"] = error_code
            return self._merge_lineage_attempts_locked(safe_root, [entry])

    def list_lineage_run_states(self, root_run_id: str) -> list[dict[str, Any]]:
        """Return all persisted run states for ``root_run_id`` beyond any listing cap.

        Uses the durable lineage index when present, and falls back to scanning
        ``runs/`` for backward compatibility with pre-index persisted children.
        """
        safe_root = self._validate_id(root_run_id, "root_run_id")
        with self._lock:
            states_by_id: dict[str, dict[str, Any]] = {}
            lineage = self._read_lineage_locked(safe_root)
            candidate_ids: list[str] = [safe_root]
            if lineage is not None:
                for item in lineage.get("attempts") or []:
                    if isinstance(item, Mapping):
                        rid = str(item.get("run_id") or "").strip()
                        if rid and rid not in candidate_ids:
                            candidate_ids.append(rid)
            root_state = self.get_run_state(safe_root)
            if root_state is not None:
                states_by_id[safe_root] = root_state
                for item in root_state.get("attempts") or []:
                    if isinstance(item, Mapping):
                        rid = str(item.get("run_id") or "").strip()
                        if rid and rid not in candidate_ids:
                            candidate_ids.append(rid)
            for rid in candidate_ids:
                if rid in states_by_id:
                    continue
                try:
                    st = self.get_run_state(rid)
                except StoreError:
                    continue
                if st is not None:
                    states_by_id[rid] = st
            if lineage is None and self.runs_dir.is_dir():
                for path in self.runs_dir.glob("*.json"):
                    try:
                        item = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if not isinstance(item, dict):
                        continue
                    rid = str(item.get("run_id") or path.stem).strip()
                    parent = str(item.get("parent_run_id") or "").strip()
                    if rid == safe_root or parent == safe_root:
                        states_by_id[rid] = item
            return sorted(
                states_by_id.values(),
                key=lambda st: (
                    int(st.get("attempt_no") or st.get("attempt") or 1),
                    str(st.get("run_id") or ""),
                ),
            )

    @staticmethod
    def delivery_key_hash(run_id: str, content_digest: str, action_id: str) -> str:
        raw = f"{run_id}\n{content_digest}\n{action_id}".encode()
        return hashlib.sha256(raw).hexdigest()

    def delivery_lock(self) -> FileLock:
        """Serialize short ledger transactions across workers sharing this workspace."""
        return FileLock(self.deliveries_dir / ".ledger.lock", timeout=3)

    def get_delivery(
        self, run_id: str, content_digest: str, action_id: str
    ) -> dict[str, Any] | None:
        key_hash = self.delivery_key_hash(run_id, content_digest, action_id)
        path = self.deliveries_dir / f"{key_hash}.json"
        with self._lock:
            try:
                if path.is_symlink():
                    raise ValueError("unexpected ledger link")
                item = json.loads(path.read_text(encoding="utf-8"))
                if (
                    not isinstance(item, dict)
                    or item.get("run_id") != run_id
                    or item.get("action_id") != action_id
                    or item.get("content_digest") != content_digest
                    or item.get("delivery_status")
                    not in (
                        "delivered",
                        "failed",
                        "blocked",
                        "unconfirmed",
                        "uncertain",
                        "in_progress",
                        "sending",
                        "reserved",
                    )
                ):
                    raise ValueError("invalid delivery record")
                return item
            except FileNotFoundError:
                return None
            except (OSError, ValueError) as error:
                # An unreadable reservation may represent a successful external send.
                raise StoreError(
                    "Delivery ledger unavailable", status=503, code="delivery_ledger_unavailable"
                ) from error

    def put_delivery(
        self,
        run_id: str,
        content_digest: str,
        action_id: str,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        key_hash = self.delivery_key_hash(run_id, content_digest, action_id)
        path = self.deliveries_dir / f"{key_hash}.json"
        payload = dict(record)
        with self._lock:
            _atomic_write_json(path, payload)
        return payload
