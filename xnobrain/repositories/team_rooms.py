"""Personal room state and revision are one atomically written workspace record."""

import json

from .base import StoreError


class TeamRoomRepository:
    def __init__(self, files):
        self.files = files
        self.root = files.data_dir / "team-rooms"

    def path(self, team_id):
        path = self.root / f"{self.files._id(team_id, 'team id')}.json"
        if self.root.is_symlink() or path.is_symlink():
            raise StoreError("Room storage is invalid", status=500, code="invalid_room_storage")
        return path

    def read(self, team_id):
        path = self.path(team_id)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"revision": 0, "messages": [], "turns": {}, "pinned_message_ids": []}
        except (OSError, ValueError) as error:
            raise StoreError(
                "Room state is unavailable", status=500, code="invalid_room_storage"
            ) from error

    def mutate(self, team_id, change):
        """Apply a synchronous change and advance the revision only on a commit."""
        with self.files._lock:
            path = self.path(team_id)
            state = self.read(team_id)
            if change(state):
                state["revision"] += 1
                self.files.atomic_json(path, state)
            return state
