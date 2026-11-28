"""Private, context-partitioned learning storage."""

from __future__ import annotations

import fcntl
import hashlib
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Mapping

from .base import StoreError


def digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


class LearningRepository:
    """Use the profile repository's atomic writes and lock for private records."""

    def __init__(self, repository: Any):
        self.repository = repository

    def scope_root(self, agent_id: str, scope: Mapping[str, str], *, create: bool = True) -> Path:
        profile = self.repository.profile_path(agent_id)
        if profile.is_symlink() or not profile.is_dir():
            raise StoreError("agent profile not found", status=404, code="learning_not_found")
        token = digest(dict(scope)).split(":", 1)[1]
        root = profile
        for component in (".xnobrain", "learning", "v1", "contexts", token):
            root = root / component
            if root.is_symlink() or (root.exists() and not root.is_dir()):
                raise StoreError("invalid learning storage", status=409, code="recovery_required")
            if create:
                root.mkdir(mode=0o700, exist_ok=True)
        return root

    def read(self, path: Path, default: Any = None) -> Any:
        if path.is_symlink():
            raise StoreError("invalid learning storage", status=409, code="recovery_required")
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise StoreError(
                "unreadable learning storage", status=409, code="recovery_required"
            ) from error

    def write(self, path: Path, value: Any) -> None:
        parent = path.parent
        missing = []
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        if parent.is_symlink() or not parent.is_dir():
            raise StoreError("invalid learning storage", status=409, code="recovery_required")
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
        if path.is_symlink():
            raise StoreError("invalid learning storage", status=409, code="recovery_required")
        payload = (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode()
        self.repository.atomic_write(path, payload, mode=0o600)

    def usage_path(self, root: Path, day: str, receipt_id: str) -> Path:
        return root / "usage" / day / f"{receipt_id}.json"

    def day_tokens(self, root: Path, day: str) -> int:
        """Tokens already spent or reserved today; a live reservation counts in full."""
        directory = root / "usage" / day
        if directory.is_symlink():
            raise StoreError("invalid learning storage", status=409, code="recovery_required")
        total = 0
        for path in directory.glob("*.json") if directory.is_dir() else ():
            receipt = self.read(path)
            if isinstance(receipt, dict):
                total += int(receipt.get("counted_tokens") or 0)
        return total

    def read_live(self, knowledge: Path, ref: str) -> bytes | None:
        """Bytes of one live knowledge file, None when absent; links are never followed."""
        if knowledge.is_symlink() or any(part in {"", ".", ".."} for part in ref.split("/")):
            raise StoreError("unsafe target", status=403, code="protected_target")
        path = knowledge
        for part in ref.split("/"):
            path = path / part
            if path.is_symlink():
                raise StoreError("unsafe target", status=403, code="protected_target")
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_nlink != 1:
            raise StoreError("unsafe target", status=403, code="protected_target")
        return path.read_bytes()

    def write_live(self, knowledge: Path, ref: str, data: bytes | None) -> None:
        """Atomically replace (or remove, pruning emptied directories) one live file."""
        self.read_live(knowledge, ref)
        path = knowledge / ref
        if data is not None:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.repository.atomic_write(path, data, mode=0o600)
            return
        path.unlink(missing_ok=True)
        parent = path.parent
        while parent != knowledge and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
        self.repository._sync_dir(parent)

    @contextmanager
    def file_locks(self, paths):
        """Hold the Hermes MemoryStore flock of each file, so foreground writes cannot interleave."""
        with ExitStack() as stack:
            for path in sorted(paths):
                lock = path.with_suffix(path.suffix + ".lock")  # MemoryStore._file_lock name
                lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                handle = stack.enter_context(open(lock, "a+", encoding="utf-8"))
                fcntl.flock(handle, fcntl.LOCK_EX)
                stack.callback(fcntl.flock, handle, fcntl.LOCK_UN)
            yield
