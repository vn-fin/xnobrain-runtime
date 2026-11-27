"""Private, context-partitioned learning storage."""

from __future__ import annotations

import hashlib
import json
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
