"""FastAPI handlers layered over the XNOBrain platform service."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..services import EXPECTED_ERRORS, PlatformService
from ..services.base import ServiceError
from ..services.public_text import public_error_message
from ..trusted_context import from_request
from .agent_api import AgentAPIHandlers
from .operations import resolve as resolve_operation
from .portability import PortabilityHandlers
from .skill_community import SkillCommunityHandlers
from .streaming import StreamingHandlers
from .team_room_workspace import TeamRoomWorkspaceHandlers
from .workspaces import WorkspaceHandlers


class APIHandlers(
    SkillCommunityHandlers,
    AgentAPIHandlers,
    WorkspaceHandlers,
    TeamRoomWorkspaceHandlers,
    PortabilityHandlers,
    StreamingHandlers,
):
    """Expose the stable XNOBrain contract without duplicating Hermes APIs."""

    def __init__(self, service: PlatformService):
        self.service = service
        self.started_at = time.time()

    @staticmethod
    def success(data: Any, message: str = "ok", status: int = 200) -> JSONResponse:
        return JSONResponse(
            {"success": True, "data": data, "message": message, "status_code": status},
            status_code=status,
        )

    @staticmethod
    def failure(error: Exception, *, room: bool = False) -> JSONResponse:
        status = int(getattr(error, "status", 500))
        code = str(getattr(error, "code", "internal_error"))
        payload = {
            "success": False,
            "message": public_error_message(error),
            "status_code": status,
        }
        if room:
            payload["data"] = getattr(error, "details", {"code": code})
        else:
            payload["error"] = {"code": code}
        return JSONResponse(payload, status_code=status)

    async def dispatch(self, request: Request, body: dict[str, Any]) -> Response:
        name = request.scope["route"].name
        room = name.startswith("team_rooms_")
        try:
            operation, message, status = self._operation(name, request, body)
            result = operation()
            if inspect.isawaitable(result):
                result = await result
            if status == 204:
                response = Response(status_code=204)
            else:
                response = self.success(result, message, status)
        except EXPECTED_ERRORS as error:
            response = self.failure(error, room=room)
        except (ValueError, KeyError, TypeError) as error:
            if not hasattr(error, "status"):
                error.status, error.code = 400, "invalid_request"
            response = self.failure(error, room=room)
        if (
            room
            or name == "build_sha"
            or name.startswith(
                (
                    "custom_page_",
                    "ui_composition_",
                    "ui_assistance_",
                    "agent_projects_",
                    "task_folders_",
                )
            )
        ):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    async def team_room_event_stream(self, request: Request) -> Response:
        service = self.service.team_rooms
        team_id = request.path_params["team_id"]
        conversation_id = str(request.query_params.get("conversation_id") or "").strip() or None
        principal = from_request(request)
        try:
            current = service.revision(team_id, principal, conversation_id=conversation_id)
            raw_after = request.headers.get("Last-Event-ID") or request.query_params.get("after")
            after = current if raw_after in (None, "") else int(raw_after)
            if after < 0:
                raise ValueError
        except EXPECTED_ERRORS as error:
            return self.failure(error, room=True)
        except ValueError:
            return self.failure(
                ServiceError("Invalid room revision", status=400, code="invalid_request"),
                room=True,
            )

        async def events():
            revision = min(after, current)
            next_heartbeat = time.monotonic() + 15
            while not await request.is_disconnected():
                try:
                    latest = service.revision(team_id, principal, conversation_id=conversation_id)
                except EXPECTED_ERRORS:
                    return
                for value in range(revision + 1, latest + 1):
                    payload = {"room_id": service.room_id(team_id), "revision": value}
                    if conversation_id:
                        payload["conversation_id"] = conversation_id
                    data = json.dumps(payload, separators=(",", ":"))
                    yield f"id: {value}\nevent: room.updated\ndata: {data}\n\n"
                revision = latest
                if time.monotonic() >= next_heartbeat:
                    yield ": keep-alive\n\n"
                    next_heartbeat = time.monotonic() + 15
                await asyncio.sleep(0.25)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
        )

    async def plugin_upload(self, request: Request) -> Response:
        from .extension_upload import ExtensionUploadHandler

        return await ExtensionUploadHandler(self).upload(request)

    def _operation(
        self, name: str, request: Request, body: dict[str, Any]
    ) -> tuple[Callable[[], Any], str, int]:
        return resolve_operation(self, name, request, body)
