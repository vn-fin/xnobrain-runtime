"""Stream Personal room files without reopening a user-controlled path."""

import asyncio
from mimetypes import guess_type
from pathlib import PurePosixPath
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.formparsers import MultiPartException, MultiPartParser

from ..services import EXPECTED_ERRORS
from ..services.workspace_upload import WORKSPACE_UPLOAD_CHUNK_BYTES, WorkspaceUploadError
from ..trusted_context import from_request

_HEADERS = {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": "sandbox",
    "X-Content-Type-Options": "nosniff",
}
_INLINE_MEDIA = {
    "application/pdf",
    "image/avif",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/csv",
    "text/plain",
}
_MULTIPART_BODY_LIMIT = WORKSPACE_UPLOAD_CHUNK_BYTES + 32 * 1024


class _UploadBodyTooLarge(MultiPartException):
    pass


async def _bounded_upload(request):
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > _MULTIPART_BODY_LIMIT:
            raise _UploadBodyTooLarge("Room workspace multipart request is too large")
        yield chunk


async def _file_chunks(source, size):
    try:
        while size and (chunk := await asyncio.to_thread(source.read, min(size, 64 * 1024))):
            yield chunk
            size -= len(chunk)
    finally:
        source.close()


def _disposition(name, mode):
    return f"{mode}; filename*=UTF-8''{quote(name, safe='')}"


class TeamRoomWorkspaceHandlers:
    async def team_room_workspace_transfer(self, request: Request) -> Response:
        workspace = self.service.team_room_workspace
        team_id = request.path_params["team_id"]
        principal = from_request(request)
        operation = request.scope["route"].name
        path = request.query_params.get("path")
        try:
            if operation == "team_rooms_workspace_upload":
                workspace.workspace(team_id, principal)
                result = await self._upload_room_chunk(request, workspace, team_id, principal)
                response = self.success(
                    result, "Workspace upload accepted", 201 if result["complete"] else 200
                )
                response.headers["Cache-Control"] = _HEADERS["Cache-Control"]
                return response
            if operation == "team_rooms_workspace_file":
                tree = workspace.workspace(team_id, principal)
                source, size = tree.open_file(path)
                name = PurePosixPath(path).name
                media = guess_type(name)[0] or "application/octet-stream"
                mode = "inline" if media in _INLINE_MEDIA else "attachment"
                return StreamingResponse(
                    _file_chunks(source, size),
                    media_type=media,
                    headers={
                        **_HEADERS,
                        "Content-Length": str(size),
                        "Content-Disposition": _disposition(name, mode),
                    },
                    background=BackgroundTask(source.close),
                )
            preview = await asyncio.to_thread(
                workspace.preview,
                team_id,
                principal,
                path,
                workbook=operation == "team_rooms_workspace_workbook",
            )
            return Response(
                preview.content,
                media_type=preview.media_type,
                headers={
                    **_HEADERS,
                    "Content-Disposition": _disposition(preview.filename, "inline"),
                },
            )
        except EXPECTED_ERRORS as error:
            response = self.failure(error, room=True)
        except (ValueError, TypeError) as error:
            error.status, error.code = 400, "invalid_request"
            response = self.failure(error, room=True)
        response.headers["Cache-Control"] = _HEADERS["Cache-Control"]
        return response

    @staticmethod
    async def _upload_room_chunk(request, workspace, team_id, principal):
        if not request.headers.get("Content-Type", "").lower().startswith("multipart/form-data;"):
            raise WorkspaceUploadError("multipart/form-data is required")
        parser = MultiPartParser(
            request.headers, _bounded_upload(request), max_files=1, max_fields=6, max_part_size=8192
        )
        try:
            form = await parser.parse()
        except _UploadBodyTooLarge as error:
            raise WorkspaceUploadError(
                "Room workspace chunk is too large", status=413, code="workspace_chunk_too_large"
            ) from error
        except MultiPartException as error:
            raise WorkspaceUploadError("Invalid multipart upload") from error
        try:
            upload = form.get("chunk")
            if upload is None or not hasattr(upload, "read"):
                raise WorkspaceUploadError("chunk is required")
            content = await upload.read(WORKSPACE_UPLOAD_CHUNK_BYTES + 1)
            if len(content) > WORKSPACE_UPLOAD_CHUNK_BYTES:
                raise WorkspaceUploadError(
                    "Room workspace chunk is too large",
                    status=413,
                    code="workspace_chunk_too_large",
                )
            return await asyncio.to_thread(
                workspace.upload_chunk,
                team_id,
                principal,
                path=form.get("path"),
                file_name=form.get("file_name"),
                upload_id=form.get("upload_id"),
                chunk_index=int(str(form.get("chunk_index") or "")),
                total_chunks=int(str(form.get("total_chunks") or "")),
                total_size=int(str(form.get("total_size") or "")),
                payload=content,
            )
        finally:
            await form.close()
