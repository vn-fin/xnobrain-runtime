"""Personal room state and revision are one atomically written workspace record."""

import json

from .base import StoreError
from .team_room_workspace import TeamRoomWorkspace

LEGACY_CONVERSATION_ID = "rc_legacy"


def _derive_title(messages, fallback=""):
    for row in messages:
        if row.get("role") == "user":
            collapsed = " ".join(str(row.get("text") or "").split())
            if collapsed:
                return collapsed[:80]
            attachments = row.get("attachments") or []
            if attachments and isinstance(attachments[0], dict):
                name = str(attachments[0].get("name") or "").strip()
                if name:
                    return name[:80]
    return fallback


def normalize_room_state(raw):
    """Upgrade legacy flat room state into multi-conversation layout idempotently."""
    if not isinstance(raw, dict):
        return {"revision": 0, "default_conversation_id": None, "conversations": {}}
    if isinstance(raw.get("conversations"), dict):
        conversations = {}
        for conv_id, conv in raw["conversations"].items():
            if not isinstance(conv, dict):
                continue
            item = dict(conv)
            item.setdefault("id", conv_id)
            item.setdefault("title", "")
            item.setdefault("title_customized", False)
            item.setdefault("created_at", "1970-01-01T00:00:00Z")
            item.setdefault("updated_at", item["created_at"])
            item.setdefault("last_activity_at", item["updated_at"])
            item.setdefault("is_legacy", conv_id == LEGACY_CONVERSATION_ID)
            item.setdefault("messages", [])
            item.setdefault("turns", {})
            item.setdefault("pinned_message_ids", [])
            item.setdefault("attachments", {})
            conversations[conv_id] = item
        return {
            "revision": int(raw.get("revision") or 0),
            "default_conversation_id": raw.get("default_conversation_id"),
            "conversations": conversations,
        }
    messages = list(raw.get("messages") or [])
    turns = dict(raw.get("turns") or {})
    pins = list(raw.get("pinned_message_ids") or [])
    revision = int(raw.get("revision") or 0)
    if not messages and not turns:
        return {"revision": revision, "default_conversation_id": None, "conversations": {}}
    created_at = next(
        (str(row.get("created_at")) for row in messages if row.get("created_at")),
        "1970-01-01T00:00:00Z",
    )
    last_activity_at = next(
        (str(row.get("created_at")) for row in reversed(messages) if row.get("created_at")),
        created_at,
    )
    for row in messages:
        row.setdefault("conversation_id", LEGACY_CONVERSATION_ID)
    for turn in turns.values():
        if isinstance(turn, dict):
            turn.setdefault("conversation_id", LEGACY_CONVERSATION_ID)
    return {
        "revision": revision,
        "default_conversation_id": LEGACY_CONVERSATION_ID,
        "conversations": {
            LEGACY_CONVERSATION_ID: {
                "id": LEGACY_CONVERSATION_ID,
                "title": _derive_title(messages),
                "title_customized": False,
                "created_at": created_at,
                "updated_at": last_activity_at,
                "last_activity_at": last_activity_at,
                "is_legacy": True,
                "messages": messages,
                "turns": turns,
                "pinned_message_ids": pins,
                "attachments": {},
            }
        },
    }


class TeamRoomRepository:
    def __init__(self, files):
        self.files = files
        self.root = files.data_dir / "team-rooms"

    def path(self, team_id):
        path = self.root / f"{self.files._id(team_id, 'team id')}.json"
        if self.root.is_symlink() or path.is_symlink():
            raise StoreError("Room storage is invalid", status=500, code="invalid_room_storage")
        return path

    def attachment_store(self, team_id, conversation_id):
        clean_team = self.files._id(team_id, "team id")
        clean_conv = self.files._id(conversation_id, "conversation id")
        return TeamRoomWorkspace(
            self.files.data_dir.resolve(),
            f"team-room-attachments/{clean_team}/{clean_conv}",
        )

    def read(self, team_id):
        path = self.path(team_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"revision": 0, "default_conversation_id": None, "conversations": {}}
        except (OSError, ValueError) as error:
            raise StoreError(
                "Room state is unavailable", status=500, code="invalid_room_storage"
            ) from error
        return normalize_room_state(raw)

    def mutate(self, team_id, change):
        """Apply a synchronous change and advance the revision only on a commit."""
        with self.files._lock:
            path = self.path(team_id)
            state = self.read(team_id)
            if change(state):
                state["revision"] += 1
                self.files.atomic_json(path, state)
            return state
