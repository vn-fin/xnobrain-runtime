"""Team definition and team-run persistence."""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .base import TEAM_RUN_RETENTION, StoreError

_ROOM_DEFINITION_REVISION = "_room_definition_revision"


class TeamRepositoryMixin:
    """Team definition and execution record operations."""

    def list_teams(self) -> list[dict[str, Any]]:
        result = []
        for path in sorted(self.teams_root.glob("*.yaml")):
            store = getattr(self, "portability_task_store", None)
            if store is not None and not store.resource_visible("TEAM", path.stem):
                continue
            try:
                item = self._read_yaml(path)
                if isinstance(item, dict):
                    item.pop(_ROOM_DEFINITION_REVISION, None)
                    result.append(item)
            except (OSError, yaml.YAMLError):
                continue
        return result

    def get_team(self, team_id: Any) -> dict[str, Any]:
        return self.get_team_with_room_revision(team_id)[0]

    def get_team_with_room_revision(self, team_id: Any) -> tuple[dict[str, Any], int]:
        team_id = self._id(team_id, "team id")
        store = getattr(self, "portability_task_store", None)
        if store is not None and not store.resource_visible("TEAM", str(team_id)):
            raise StoreError("team not found", status=404, code="not_found")
        path = self.teams_root / f"{self._id(team_id, 'team id')}.yaml"
        if not path.is_file():
            raise StoreError("team not found", status=404, code="not_found")
        item = self._read_yaml(path)
        if not isinstance(item, dict):
            raise StoreError("team is invalid", status=500, code="invalid_team")
        revision = item.pop(_ROOM_DEFINITION_REVISION, 0)
        return item, revision

    def put_team(
        self, item: Mapping[str, Any], *, track_room_revision: bool = False
    ) -> dict[str, Any]:
        team = dict(item)
        team.pop(_ROOM_DEFINITION_REVISION, None)
        team["id"] = self._id(team.get("id"), "team id")
        store = getattr(self, "portability_task_store", None)
        if store is not None and not store.resource_visible("TEAM", str(team.get("id"))):
            raise StoreError("team is reserved", status=409, code="transfer_in_use")
        path = self.teams_root / f"{self._id(team.get('id'), 'team id')}.yaml"
        with self._lock:
            persisted = dict(team)
            if track_room_revision and path.is_file():
                previous, revision = self.get_team_with_room_revision(team["id"])
                previous.pop("updated_at", None)
                definition = {key: value for key, value in team.items() if key != "updated_at"}
                if previous != definition:
                    revision += 1
                # Commit the definition and its revision in the same file, including for empty rooms.
                persisted[_ROOM_DEFINITION_REVISION] = revision
            self.atomic_yaml(path, persisted)
        return team

    def delete_team(self, team_id: Any) -> bool:
        team_id = self._id(team_id, "team id")
        store = getattr(self, "portability_task_store", None)
        if store is not None and not store.resource_visible("TEAM", team_id):
            raise StoreError("team not found", status=404, code="not_found")
        path = self.teams_root / f"{self._id(team_id, 'team id')}.yaml"
        with self._lock:
            if not path.is_file():
                return False
            path.unlink()
            self._sync_dir(path.parent)
            return True

    def _team_run_dir(self, team_id: Any) -> Path:
        return self.team_runs_root / self._id(team_id, "team id")

    def list_team_runs(self, team_id: Any, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(100, int(limit or 20)))
        directory = self._team_run_dir(team_id)
        if not directory.is_dir():
            return []
        result: list[dict[str, Any]] = []
        for path in directory.glob("*.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(item, dict):
                result.append(item)
        result.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return result[:limit]

    def list_team_runs_by_root(self, team_id: Any, root_run_id: Any) -> list[dict[str, Any]]:
        """Return all persisted team run records belonging to ``root_run_id`` without a cap."""
        target_root = self._id(root_run_id, "run id")
        directory = self._team_run_dir(team_id)
        if not directory.is_dir():
            return []
        result: list[dict[str, Any]] = []
        for path in directory.glob("*.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or "").strip()
            parent = str(item.get("parent_run_id") or "").strip()
            if rid == target_root or parent == target_root:
                result.append(item)
        result.sort(
            key=lambda item: (
                int(item.get("attempt") or 1),
                str(item.get("created_at") or ""),
                str(item.get("id") or ""),
            )
        )
        return result

    def get_team_run(self, team_id: Any, run_id: Any) -> dict[str, Any]:
        path = self._team_run_dir(team_id) / f"{self._id(run_id, 'run id')}.json"
        if not path.is_file():
            raise StoreError("team run not found", status=404, code="run_not_found")
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise StoreError("team run is invalid", status=500, code="invalid_team_run") from error
        if not isinstance(item, dict):
            raise StoreError("team run is invalid", status=500, code="invalid_team_run")
        return item

    def put_team_run(self, record: Mapping[str, Any]) -> dict[str, Any]:
        run = dict(record)
        team_id = self._id(run.get("team_id"), "team id")
        run_id = self._id(run.get("id"), "run id")
        path = self._team_run_dir(team_id) / f"{run_id}.json"
        self.atomic_json(path, run)
        self.prune_team_runs(team_id)
        return run

    def delete_team_run(self, team_id: Any, run_id: Any) -> bool:
        path = self._team_run_dir(team_id) / f"{self._id(run_id, 'run id')}.json"
        with self._lock:
            if not path.is_file():
                return False
            path.unlink()
            self._sync_dir(path.parent)
            return True

    def prune_team_runs(self, team_id: Any, keep: int = TEAM_RUN_RETENTION) -> int:
        directory = self._team_run_dir(team_id)
        if not directory.is_dir():
            return 0
        removed = 0
        with self._lock:
            files = list(directory.glob("*.json"))

            def _created_at(path: Path) -> str:
                try:
                    item = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(item, dict) and item.get("created_at"):
                        return str(item["created_at"])
                except (OSError, json.JSONDecodeError):
                    pass
                return ""

            files.sort(
                key=lambda path: (
                    _created_at(path) or "",
                    path.stat().st_mtime if path.exists() else 0.0,
                ),
                reverse=True,
            )
            for path in files[max(0, int(keep)) :]:
                try:
                    path.unlink()
                    removed += 1
                except FileNotFoundError:
                    pass
            if removed:
                self._sync_dir(directory)
        return removed

    def delete_team_runs(self, team_id: Any) -> bool:
        directory = self._team_run_dir(team_id)
        with self._lock:
            existed = directory.is_dir()
            if existed:
                shutil.rmtree(directory, ignore_errors=False)
                self._sync_dir(self.team_runs_root)
            return existed
