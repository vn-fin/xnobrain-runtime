"""Use the native Team Room tree for the Personal workspace API."""

from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from ..feature_flags import FEATURE_TEAM_ROOM_CONVERSATIONS, enabled
from ..repositories.base import StoreError
from ..repositories.team_room_workspace import TeamRoomWorkspace, room_path, room_text
from .storage_budget import require_storage_growth
from .team_rooms import not_found
from .workspace_preview import MAX_PREVIEW_SOURCE_BYTES, WorkspacePreviewError
from .workspace_upload import WorkspaceUploadError, WorkspaceUploadService


class TeamRoomWorkspaceService:
    def __init__(self, platform):
        self.platform = platform
        self.uploads = WorkspaceUploadService(
            platform.repository.data_dir / "room-workspace-uploads"
        )

    def workspace(self, team_id, principal):
        if not enabled(FEATURE_TEAM_ROOM_CONVERSATIONS):
            raise not_found()
        room = self.platform.team_rooms
        room.authorize(principal)
        team, _ = room._team(team_id)
        return TeamRoomWorkspace(
            self.platform.repository.data_dir.resolve(), f"team-rooms/{team['id']}"
        )

    def list(self, team_id, principal, path):
        workspace = self.workspace(team_id, principal)
        path = room_path(path, root=True)
        return {
            "team_id": team_id,
            "path": path,
            "can_write": True,
            "entries": workspace.list(path),
        }

    def resolve_file(self, team_id, principal, candidates):
        """Return the only named file readable in this Team, if there is one."""
        candidates = dict.fromkeys(candidates)
        if not candidates:
            return None
        workspace = self.workspace(team_id, principal)
        selected = None
        for path in candidates:
            try:
                source, _ = workspace.open_file(path)
            except StoreError as error:
                if error.status not in {400, 403, 404}:
                    raise
                continue
            source.close()
            if selected is not None:
                return None
            selected = path
        return selected

    def create(self, team_id, principal, body):
        workspace = self.workspace(team_id, principal)
        require_storage_growth()
        path, kind = body["path"], body["type"]
        if kind == "directory":
            workspace.mkdir(path)
            size = 0
        else:
            raw = room_text(body.get("content") or "")
            workspace.write(path, lambda output: output.write(raw), create_only=True)
            size = len(raw)
        return {"team_id": team_id, "path": path, "type": kind, "size_bytes": size}

    def write(self, team_id, principal, body):
        workspace = self.workspace(team_id, principal)
        require_storage_growth()
        raw = room_text(body["content"])
        path = body["path"]
        workspace.write(path, lambda output: output.write(raw))
        return {"team_id": team_id, "path": path, "type": "file", "size_bytes": len(raw)}

    def rename(self, team_id, principal, body):
        workspace = self.workspace(team_id, principal)
        path, kind = workspace.rename(body["path"], body["new_name"])
        return {"team_id": team_id, "path": path, "type": kind}

    def delete(self, team_id, principal, body):
        workspace = self.workspace(team_id, principal)
        workspace.delete(body["path"])
        return {"team_id": team_id, "path": body["path"], "deleted": True}

    def upload_chunk(self, team_id, principal, *, path, file_name, **chunk):
        workspace = self.workspace(team_id, principal)
        require_storage_growth()
        name = room_path(file_name)
        if "/" in name:
            raise WorkspaceUploadError("file_name is invalid")
        directory = room_path(path, root=True)
        relative = room_path(f"{directory}/{name}" if directory else name)
        result = self.uploads.put_chunk(
            agent_id=team_id,
            target=workspace.root / relative,
            workspace_root=workspace.root,
            namespace=team_id,
            publish=lambda fill: workspace.write(
                relative, fill, guard=lambda: self.workspace(team_id, principal)
            ),
            **chunk,
        )
        result.pop("agent")
        result.pop("object")
        return {"team_id": team_id, **result}

    def preview(self, team_id, principal, path, *, workbook=False):
        workspace = self.workspace(team_id, principal)
        source, size = workspace.open_file(path)
        with source, TemporaryDirectory(prefix="xnobrain-room-preview-") as directory:
            if size > MAX_PREVIEW_SOURCE_BYTES:
                raise WorkspacePreviewError(
                    "Room workspace file is too large to preview",
                    status=413,
                    code="workspace_preview_too_large",
                )
            # The converter receives a bounded snapshot read through the sealed file descriptor.
            copy = Path(directory) / PurePosixPath(path).name
            with copy.open("wb") as output:
                remaining = size
                while remaining and (chunk := source.read(min(remaining, 64 * 1024))):
                    output.write(chunk)
                    remaining -= len(chunk)
            previews = self.platform.workspace_previews
            return previews.workbook(copy) if workbook else previews.preview(copy)
