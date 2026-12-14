"""Personal task-folder authorization and team ungrouping coordination."""

from __future__ import annotations

from collections import Counter
from typing import Any, Mapping

from pydantic import ValidationError

from ..models.task_folders import TaskFolderCreate, TaskFolderUpdate
from ..repositories.task_folders import TaskFoldersRepository, fail
from .base import iso


class TaskFoldersService:
    def __init__(self, platform: Any) -> None:
        self.platform = platform
        self.repository = TaskFoldersRepository(platform.repository)

    @staticmethod
    def scope(trusted: Any) -> tuple[str, str]:
        if not trusted or not getattr(trusted, "subject", ""):
            return "local", "local"
        context = trusted.ownership_context or {}
        tenant_id = str(getattr(trusted, "tenant_id", "") or trusted.subject)
        if getattr(trusted, "organization_id", ""):
            if tenant_id != f"organization-{trusted.organization_id}":
                fail("task_folders_workspace_mismatch", 403)
        elif context.get("owner_kind") == "organization":
            fail("task_folders_workspace_mismatch", 403)
        if context.get("state", "active") != "active":
            fail("task_folders_authority_revoked", 403)
        return tenant_id, str(trusted.subject)

    def _task_counts(self) -> Counter[str]:
        counts: Counter[str] = Counter()
        for team in self.platform.repository.list_teams():
            folder_id = str(team.get("folder_id") or "").strip()
            if folder_id:
                counts[folder_id] += 1
        return counts

    def list_folders(self, trusted: Any) -> dict[str, Any]:
        scope = self.scope(trusted)
        counts = self._task_counts()
        folders = [
            {**folder, "task_count": counts.get(str(folder["id"]), 0)}
            for folder in self.repository.list_folders(scope)
        ]
        return {"folders": folders}

    def create_folder(self, trusted: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        scope = self.scope(trusted)
        try:
            payload = TaskFolderCreate.model_validate(body)
        except ValidationError:
            fail("task_folders_invalid_input", 422)
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()
        folder = self.repository.create_folder(
            scope, name=payload.name, sort_order=payload.sort_order
        )
        return {"folder": {**folder, "task_count": 0}}

    def update_folder(
        self, trusted: Any, folder_id: str, body: Mapping[str, Any]
    ) -> dict[str, Any]:
        scope = self.scope(trusted)
        try:
            payload = TaskFolderUpdate.model_validate(body)
        except ValidationError:
            fail("task_folders_invalid_input", 422)
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()
        folder = self.repository.update_folder(
            scope,
            folder_id,
            name=payload.name,
            sort_order=payload.sort_order,
        )
        counts = self._task_counts()
        return {"folder": {**folder, "task_count": counts.get(str(folder["id"]), 0)}}

    def delete_folder(self, trusted: Any, folder_id: str) -> dict[str, Any]:
        scope = self.scope(trusted)
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()
        removed_id = self.repository.delete_folder(scope, folder_id)
        for team in self.platform.repository.list_teams():
            if team.get("folder_id") == removed_id:
                updated = dict(team)
                updated.pop("folder_id", None)
                updated["updated_at"] = iso()
                self.platform.repository.put_team(updated, track_room_revision=True)
        return {"deleted": True, "id": removed_id}
