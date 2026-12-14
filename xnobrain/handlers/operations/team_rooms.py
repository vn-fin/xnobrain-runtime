"""Personal Team Room HTTP operations."""

from xnobrain.trusted_context import from_request


def operations(handler, request, body):
    if not request.scope["route"].name.startswith("team_rooms_"):
        return {}
    room = handler.service.team_rooms
    path = request.path_params
    query = request.query_params
    principal = from_request(request)
    conversation_id = str(query.get("conversation_id") or "").strip() or None
    return {
        "team_rooms_list": (lambda: room.list_rooms(principal), "Rooms retrieved", 200),
        "team_rooms_get": (
            lambda: room.snapshot(path["team_id"], principal, conversation_id=conversation_id),
            "Room retrieved",
            200,
        ),
        "team_rooms_conversations_list": (
            lambda: room.list_conversations(path["team_id"], principal),
            "Room conversations retrieved",
            200,
        ),
        "team_rooms_conversations_create": (
            lambda: room.create_conversation(path["team_id"], principal, body),
            "Room conversation created",
            201,
        ),
        "team_rooms_conversations_rename": (
            lambda: room.rename_conversation(
                path["team_id"], path["conversation_id"], principal, body
            ),
            "Room conversation renamed",
            200,
        ),
        "team_rooms_send": (
            lambda: room.send(
                path["team_id"],
                principal,
                body,
                request.headers.get("Idempotency-Key"),
                conversation_id=conversation_id,
            ),
            "Room message accepted",
            200,
        ),
        "team_rooms_cancel": (
            lambda: room.cancel(path["team_id"], path["turn_id"], principal),
            "Room updated",
            200,
        ),
        "team_rooms_pin": (
            lambda: room.pin(path["team_id"], path["message_id"], principal, pinned=True),
            "Room updated",
            200,
        ),
        "team_rooms_unpin": (
            lambda: room.pin(path["team_id"], path["message_id"], principal, pinned=False),
            "Room updated",
            200,
        ),
    }
