"""Bridge room stages to native conversation admission and cancellation."""

import asyncio
import uuid
from contextlib import suppress
from inspect import isawaitable

from ..integrations import organization_funding
from ..integrations.accounting_context import accounting_enabled
from ..integrations.team_room_isolation import available
from ..trusted_context import TrustedRequestContext
from .base import ServiceError
from .errors import EXPECTED_ERRORS

_ACTIVE = {"queued", "running"}


async def room_agent_chat(
    platform,
    agent_id,
    request,
    *,
    room_record=None,
    on_started,
    guard=None,
    on_link=None,
    authorize=None,
    organization_id=None,
    organization_token=None,
    file_root=None,
    file_workspace=None,
    file_operation=None,
    attachments_root=None,
    attachments_workspace=None,
    allowed_attachment_paths=None,
):
    if not available():
        raise ServiceError(
            "Room isolation is unavailable", status=503, code="room_isolation_unavailable"
        )
    context = None
    creation = {"title": f"Room execution {uuid.uuid4().hex}"}
    if organization_id:
        if not accounting_enabled() or not str(organization_token or "").startswith("xno-org-run."):
            raise ServiceError(
                "Organization room funding is unavailable",
                status=403,
                code="room_agent_not_runnable",
            )
        ownership = {
            "schema_version": 1,
            "id": organization_id,
            "owner_kind": "organization",
            "organization_id": organization_id,
            "payer_kind": "organization",
            "state": "active",
        }
        creation["ownership_context"] = ownership
        context = TrustedRequestContext(
            subject="organization-team-execution",
            organization_id=organization_id,
            ownership_context=ownership,
        )
    session = platform.create_conversation(agent_id, creation, context, room_isolated=True)
    conversation_id = session["id"]
    execution_id = "run_" + uuid.uuid4().hex
    if on_link:
        on_link({"conversation_id": conversation_id, "run_id": execution_id})
    payload = {
        "input": request["message"],
        "model": request.get("model"),
        "toolsets": request.get("toolsets") or [],
        "skills": [],
        "run_mode": "background",
        "_room_isolated": True,
    }
    if room_record:
        team_id = room_record["team_id"]
        payload.update(_room_team_id=team_id, _room_turn_id=room_record["turn_id"])
        if room_record.get("conversation_id"):
            payload["_room_conversation_id"] = room_record["conversation_id"]
        if "file" in payload["toolsets"]:
            payload.update(
                _room_file_root=f"team-rooms/{team_id}",
                _room_file_workspace=str(platform.repository.data_dir.resolve()),
                _room_workspace_guard=guard,
            )
    elif file_root is not None:
        payload["_room_file_root"] = file_root
        payload["_room_file_workspace"] = str(file_workspace)
        if file_operation is not None:
            payload["_room_workspace_operation"] = file_operation
    if attachments_root is not None:
        payload["_room_attachments_root"] = attachments_root
        payload["_room_attachments_workspace"] = str(
            attachments_workspace or platform.repository.data_dir.resolve()
        )
        if allowed_attachment_paths is not None:
            payload["_room_allowed_attachments"] = list(allowed_attachment_paths)
        if guard is not None:
            payload.setdefault("_room_workspace_guard", guard)
    if (room_record and "file" in payload["toolsets"]) or file_operation is not None:
        payload["input"] += (
            "\n\nTeam Room files are shared by this Team. Use list_files for discovery and "
            "read_file or write_file with a room-relative path."
        )
    if organization_id:
        organization_funding.register(
            conversation_id,
            organization_funding.ORGANIZATION,
            request.get("model") or "",
            router_token=organization_token or "",
        )
    try:
        current = await platform.start_conversation_run(
            agent_id,
            conversation_id,
            payload,
            execution_id=execution_id,
            dispatch_guard=guard,
            room_authorize=authorize,
        )
        notified = False
        while True:
            if current["status"] == "running" and not notified:
                notice = on_started()
                if isawaitable(notice):
                    await notice
                notified = True
            if current["status"] not in _ACTIVE:
                return {**current, "conversation_id": conversation_id}
            await asyncio.sleep(0.1)
            current = platform.conversation_runs.get_run(agent_id, conversation_id, execution_id)
    except asyncio.CancelledError:
        with suppress(*EXPECTED_ERRORS):
            await platform.stop_run(agent_id, conversation_id, execution_id)
        raise
    finally:
        if organization_id:
            organization_funding.release(conversation_id)
