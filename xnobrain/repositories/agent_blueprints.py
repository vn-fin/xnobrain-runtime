"""Atomic, creator-profile-local Agent Maker blueprint persistence."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .base import StoreError


class AgentBlueprintRepositoryMixin:
    """Persist blueprint records below the owning profile without symlink escapes."""

    def _agent_blueprints_root(self, profile_root: Path) -> Path:
        profile_root = Path(profile_root)
        if profile_root.is_symlink() or not profile_root.is_dir():
            raise StoreError("creator profile not found", status=404, code="not_found")
        resolved_profile = profile_root.resolve()
        metadata_root = profile_root / ".xnobrain"
        blueprints_root = metadata_root / "agent-blueprints"
        for path in (metadata_root, blueprints_root):
            if path.is_symlink():
                raise StoreError(
                    "blueprint storage must not be a symlink",
                    code="unsafe_blueprint_store",
                )
        blueprints_root.mkdir(parents=True, exist_ok=True, mode=0o750)
        resolved_blueprints = blueprints_root.resolve()
        if resolved_profile not in resolved_blueprints.parents:
            raise StoreError(
                "blueprint storage escapes creator profile",
                code="unsafe_blueprint_store",
            )
        return resolved_blueprints

    def _agent_blueprint_path(self, profile_root: Path, blueprint_id: Any) -> Path:
        blueprint_id = self._id(blueprint_id, "blueprint id")
        root = self._agent_blueprints_root(profile_root)
        path = root / f"{blueprint_id}.json"
        if path.is_symlink() or path.resolve().parent != root:
            raise StoreError("invalid blueprint path", code="unsafe_blueprint_store")
        return path

    @staticmethod
    def _decode_agent_blueprint(path: Path) -> dict[str, Any]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise StoreError("blueprint not found", status=404, code="not_found") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise StoreError(
                "blueprint record is unreadable",
                status=500,
                code="invalid_blueprint_store",
            ) from exc
        if not isinstance(value, dict):
            raise StoreError(
                "blueprint record is invalid",
                status=500,
                code="invalid_blueprint_store",
            )
        return value

    def create_agent_blueprint(
        self,
        profile_root: Path,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        path = self._agent_blueprint_path(profile_root, record.get("id"))
        with self._lock:
            if path.exists():
                raise StoreError(
                    "blueprint already exists",
                    status=409,
                    code="blueprint_exists",
                )
            payload = (json.dumps(dict(record), ensure_ascii=False, indent=2) + "\n").encode()
            self.atomic_write(path, payload, mode=0o640, replace=False)
        return dict(record)

    def get_agent_blueprint(
        self,
        profile_root: Path,
        blueprint_id: Any,
    ) -> dict[str, Any]:
        path = self._agent_blueprint_path(profile_root, blueprint_id)
        with self._lock:
            return self._decode_agent_blueprint(path)

    def list_agent_blueprints(
        self,
        profile_root: Path,
    ) -> list[dict[str, Any]]:
        root = self._agent_blueprints_root(profile_root)
        with self._lock:
            records = [
                self._decode_agent_blueprint(path)
                for path in root.glob("abp_*.json")
                if path.is_file() and not path.is_symlink()
            ]
        return sorted(
            records,
            key=lambda item: (
                str(item.get("updated_at") or ""),
                str(item.get("id") or ""),
            ),
            reverse=True,
        )

    def update_agent_blueprint(
        self,
        profile_root: Path,
        blueprint_id: Any,
        expected_revision: int,
        record: Mapping[str, Any],
        *,
        expected_record: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        path = self._agent_blueprint_path(profile_root, blueprint_id)
        with self._lock:
            current = self._decode_agent_blueprint(path)
            if int(current.get("revision") or 0) != expected_revision:
                raise StoreError(
                    "blueprint revision conflict",
                    status=409,
                    code="blueprint_revision_conflict",
                )
            if expected_record is not None and current != dict(expected_record):
                raise StoreError(
                    "blueprint state conflict",
                    status=409,
                    code="blueprint_state_conflict",
                )
            next_record = dict(record)
            next_revision = int(next_record.get("revision") or 0)
            if next_revision not in {expected_revision, expected_revision + 1}:
                raise StoreError("invalid next blueprint revision")
            self.atomic_json(path, next_record)
        return next_record

    def _agent_maker_launch_path(self, profile_root: Path, key_hash: str) -> Path:
        if len(key_hash) != 64 or any(char not in "0123456789abcdef" for char in key_hash):
            raise StoreError("invalid agent maker launch key")
        root = self._agent_blueprints_root(profile_root) / "launches"
        path = root / f"{key_hash}.json"
        if path.is_symlink() or path.resolve(strict=False).parent != root.resolve(strict=False):
            raise StoreError("invalid agent maker launch path")
        return path

    def get_agent_maker_launch(self, profile_root: Path, key_hash: str) -> dict[str, Any] | None:
        path = self._agent_maker_launch_path(profile_root, key_hash)
        if not path.is_file():
            return None
        return self._decode_agent_blueprint(path)

    def create_agent_maker_launch(
        self,
        profile_root: Path,
        key_hash: str,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        path = self._agent_maker_launch_path(profile_root, key_hash)
        with self._lock:
            if path.exists():
                current = self._decode_agent_blueprint(path)
                if current != dict(record):
                    raise StoreError(
                        "agent maker launch key conflict",
                        status=409,
                        code="agent_maker_launch_conflict",
                    )
                return current
            self.atomic_json(path, dict(record))
        return dict(record)

    def find_agent_maker_launch_by_session(
        self, profile_root: Path, session_id: str
    ) -> tuple[str, dict[str, Any]] | None:
        root = self._agent_blueprints_root(profile_root) / "launches"
        if not root.is_dir():
            return None
        for path in sorted(root.glob("*.json")):
            if path.is_file() and not path.is_symlink():
                record = self._decode_agent_blueprint(path)
                if record.get("session_id") == session_id:
                    return path.stem, record
        return None

    def _agent_blueprint_checkpoint_path(
        self, profile_root: Path, blueprint_id: Any, checkpoint_id: Any
    ) -> Path:
        blueprint = self._id(blueprint_id, "blueprint id")
        checkpoint = self._id(checkpoint_id, "checkpoint id")
        root = self._agent_blueprints_root(profile_root) / "checkpoints" / blueprint
        path = root / f"{checkpoint}.json"
        if path.is_symlink() or path.resolve(strict=False).parent != root.resolve(strict=False):
            raise StoreError("invalid agent blueprint checkpoint path")
        return path

    def write_agent_blueprint_checkpoint(
        self,
        profile_root: Path,
        blueprint_id: Any,
        checkpoint_id: Any,
        checkpoint: Mapping[str, Any],
    ) -> None:
        path = self._agent_blueprint_checkpoint_path(profile_root, blueprint_id, checkpoint_id)
        payload = dict(checkpoint)
        with self._lock:
            if path.is_file():
                if path.is_symlink() or self._decode_agent_blueprint(path) != payload:
                    raise StoreError(
                        "agent blueprint checkpoint conflict",
                        status=409,
                        code="blueprint_checkpoint_conflict",
                    )
                return
            self.atomic_write(
                path,
                (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(),
                mode=0o440,
                replace=False,
            )

    def read_agent_blueprint_checkpoint(
        self, profile_root: Path, blueprint_id: Any, checkpoint_id: Any
    ) -> dict[str, Any]:
        path = self._agent_blueprint_checkpoint_path(profile_root, blueprint_id, checkpoint_id)
        try:
            return self._decode_agent_blueprint(path)
        except StoreError as exc:
            if exc.code == "not_found":
                exc.code = "blueprint_checkpoint_missing"
            raise

    def _agent_draft_key_path(self, profile_root: Path, key_hash: str) -> Path:
        if len(key_hash) != 64 or any(char not in "0123456789abcdef" for char in key_hash):
            raise StoreError("invalid agent draft idempotency key")
        root = self._agent_blueprints_root(profile_root) / "draft-keys"
        path = root / f"{key_hash}.json"
        if path.is_symlink() or path.resolve(strict=False).parent != root.resolve(strict=False):
            raise StoreError("invalid agent draft idempotency path")
        return path

    def get_agent_draft_idempotency(
        self, profile_root: Path, key_hash: str
    ) -> dict[str, Any] | None:
        path = self._agent_draft_key_path(profile_root, key_hash)
        with self._lock:
            if not path.is_file():
                return None
            return self._decode_agent_blueprint(path)

    def reserve_agent_draft_idempotency(
        self, profile_root: Path, key_hash: str, record: Mapping[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        path = self._agent_draft_key_path(profile_root, key_hash)
        payload = dict(record)
        with self._lock:
            if path.is_file():
                current = self._decode_agent_blueprint(path)
                if current.get("fingerprint") != payload.get("fingerprint"):
                    raise StoreError(
                        "agent draft idempotency key conflict",
                        status=409,
                        code="draft_idempotency_conflict",
                    )
                return ("existing", current)
            self.atomic_write(
                path,
                (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(),
                mode=0o640,
                replace=False,
            )
        return ("reserved", payload)

    def update_agent_draft_idempotency(
        self,
        profile_root: Path,
        key_hash: str,
        record: Mapping[str, Any],
        *,
        expected_reservation_id: str | None = None,
    ) -> dict[str, Any]:
        path = self._agent_draft_key_path(profile_root, key_hash)
        payload = dict(record)
        with self._lock:
            if path.is_file():
                current = self._decode_agent_blueprint(path)
                if current.get("fingerprint") != payload.get("fingerprint"):
                    raise StoreError(
                        "agent draft idempotency key conflict",
                        status=409,
                        code="draft_idempotency_conflict",
                    )
                if (
                    expected_reservation_id is not None
                    and current.get("reservation_id") != expected_reservation_id
                ):
                    return current
            self.atomic_json(path, payload)
        return payload

    def release_agent_draft_idempotency(
        self,
        profile_root: Path,
        key_hash: str,
        *,
        reservation_id: str,
    ) -> None:
        path = self._agent_draft_key_path(profile_root, key_hash)
        with self._lock:
            if not path.is_file():
                return
            current = self._decode_agent_blueprint(path)
            if (
                current.get("status") == "pending"
                and current.get("reservation_id") == reservation_id
            ):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass

    def find_agent_blueprint_by_draft_key(
        self, profile_root: Path, key_hash: str
    ) -> dict[str, Any] | None:
        root = self._agent_blueprints_root(profile_root)
        with self._lock:
            for path in sorted(root.glob("abp_*.json")):
                if not path.is_file() or path.is_symlink():
                    continue
                record = self._decode_agent_blueprint(path)
                draft_state = record.get("draft_state")
                if (
                    isinstance(draft_state, Mapping)
                    and draft_state.get("idempotency_key_hash") == key_hash
                ):
                    return record
        return None

    def put_agent_draft_idempotency(
        self, profile_root: Path, key_hash: str, record: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = self._agent_draft_key_path(profile_root, key_hash)
        payload = dict(record)
        with self._lock:
            if path.is_file():
                current = self._decode_agent_blueprint(path)
                if current.get("fingerprint") != payload.get("fingerprint"):
                    raise StoreError(
                        "agent draft idempotency key conflict",
                        status=409,
                        code="draft_idempotency_conflict",
                    )
                if current.get("status") == "completed" and current.get("draft_id") != payload.get(
                    "draft_id"
                ):
                    raise StoreError(
                        "agent draft idempotency key conflict",
                        status=409,
                        code="draft_idempotency_conflict",
                    )
            self.atomic_json(path, payload)
        return payload

    def _agent_test_run_path(self, profile_root: Path, run_id: Any) -> Path:
        identifier = self._id(run_id, "test run id")
        root = self._agent_blueprints_root(profile_root) / "test-runs"
        path = root / f"{identifier}.json"
        if path.is_symlink() or path.resolve(strict=False).parent != root.resolve(strict=False):
            raise StoreError("invalid agent test run path")
        return path

    def _agent_test_run_key_path(self, profile_root: Path, key_hash: str) -> Path:
        if len(key_hash) != 64 or any(char not in "0123456789abcdef" for char in key_hash):
            raise StoreError("invalid agent test idempotency key")
        root = self._agent_blueprints_root(profile_root) / "test-runs" / "keys"
        path = root / f"{key_hash}.json"
        if path.is_symlink() or path.resolve(strict=False).parent != root.resolve(strict=False):
            raise StoreError("invalid agent test idempotency path")
        return path

    def get_agent_test_run(self, profile_root: Path, run_id: Any) -> dict[str, Any]:
        path = self._agent_test_run_path(profile_root, run_id)
        with self._lock:
            return self._decode_agent_blueprint(path)

    def write_agent_test_run(
        self, profile_root: Path, run_id: Any, record: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = self._agent_test_run_path(profile_root, run_id)
        payload = dict(record)
        with self._lock:
            self.atomic_json(path, payload)
        return payload

    def get_agent_test_run_by_key(
        self, profile_root: Path, key_hash: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        key_path = self._agent_test_run_key_path(profile_root, key_hash)
        with self._lock:
            if not key_path.is_file():
                return None
            index = self._decode_agent_blueprint(key_path)
            run_id = index.get("run_id")
            if not run_id:
                return None
            run_record = self._decode_agent_blueprint(
                self._agent_test_run_path(profile_root, run_id)
            )
            return index, run_record

    def create_agent_test_run_index(
        self,
        profile_root: Path,
        key_hash: str,
        index_record: Mapping[str, Any],
        run_record: Mapping[str, Any],
    ) -> dict[str, Any]:
        key_path = self._agent_test_run_key_path(profile_root, key_hash)
        run_path = self._agent_test_run_path(profile_root, run_record.get("run_id"))
        index_payload = dict(index_record)
        run_payload = dict(run_record)
        with self._lock:
            if key_path.is_file():
                existing = self._decode_agent_blueprint(key_path)
                if existing.get("fingerprint") != index_payload.get("fingerprint"):
                    raise StoreError(
                        "test idempotency key was reused for another request",
                        status=409,
                        code="test_idempotency_conflict",
                    )
                return self._decode_agent_blueprint(
                    self._agent_test_run_path(profile_root, existing["run_id"])
                )
            self.atomic_json(run_path, run_payload)
            self.atomic_json(key_path, index_payload)
        return run_payload

    def _agent_snapshot_path(self, profile_root: Path, snapshot_id: Any) -> Path:
        identifier = self._id(snapshot_id, "snapshot id")
        root = self._agent_blueprints_root(profile_root) / "snapshots"
        path = root / f"{identifier}.json"
        if path.is_symlink() or path.resolve(strict=False).parent != root.resolve(strict=False):
            raise StoreError("invalid agent snapshot path")
        return path

    def write_agent_snapshot(
        self, profile_root: Path, snapshot_id: Any, record: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = self._agent_snapshot_path(profile_root, snapshot_id)
        payload = dict(record)
        with self._lock:
            if path.is_file():
                if path.is_symlink() or self._decode_agent_blueprint(path) != payload:
                    raise StoreError(
                        "agent snapshot already exists with different content",
                        status=409,
                        code="agent_snapshot_conflict",
                    )
                return payload
            self.atomic_write(
                path,
                (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(),
                mode=0o440,
                replace=False,
            )
        return payload

    def get_agent_snapshot(self, profile_root: Path, snapshot_id: Any) -> dict[str, Any]:
        path = self._agent_snapshot_path(profile_root, snapshot_id)
        with self._lock:
            return self._decode_agent_blueprint(path)
