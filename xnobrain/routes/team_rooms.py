"""Personal Team Room API declarations."""

from xnobrain.models.team_rooms import (
    RoomAttachmentRef,
    RoomConversationCreate,
    RoomConversationRename,
    RoomConversationSummary,
    RoomMessageInput,
    RoomSnapshot,
    RoomSummary,
)

from .definition import route

_PATH = "/teams/{team_id}/room"
_TAGS = ("Team Rooms",)

ROUTES = (
    route("GET", "/teams/rooms", "team_rooms_list", tags=_TAGS, response_data=list[RoomSummary]),
    route("GET", _PATH, "team_rooms_get", tags=_TAGS, response_data=RoomSnapshot),
    route(
        "GET",
        _PATH + "/conversations",
        "team_rooms_conversations_list",
        tags=_TAGS,
        response_data=list[RoomConversationSummary],
    ),
    route(
        "POST",
        _PATH + "/conversations",
        "team_rooms_conversations_create",
        RoomConversationCreate,
        tags=_TAGS,
        response_data=RoomConversationSummary,
    ),
    route(
        "PATCH",
        _PATH + "/conversations/{conversation_id}",
        "team_rooms_conversations_rename",
        RoomConversationRename,
        tags=_TAGS,
        response_data=RoomConversationSummary,
    ),
    route(
        "POST",
        _PATH + "/conversations/{conversation_id}/attachments",
        "team_rooms_attachment_upload",
        special="room_attachment_transfer",
        tags=_TAGS,
        response_data=RoomAttachmentRef,
    ),
    route(
        "GET",
        _PATH + "/conversations/{conversation_id}/attachments/{attachment_id}",
        "team_rooms_attachment_download",
        special="room_attachment_transfer",
        tags=_TAGS,
    ),
    route(
        "POST",
        _PATH + "/messages",
        "team_rooms_send",
        RoomMessageInput,
        tags=_TAGS,
        response_data=RoomSnapshot,
    ),
    route("GET", _PATH + "/events", "team_room_events", special="team_room_stream", tags=_TAGS),
    route(
        "POST",
        _PATH + "/turns/{turn_id}/cancel",
        "team_rooms_cancel",
        tags=_TAGS,
        response_data=RoomSnapshot,
    ),
    route(
        "PUT",
        _PATH + "/pins/{message_id}",
        "team_rooms_pin",
        tags=_TAGS,
        response_data=RoomSnapshot,
    ),
    route(
        "DELETE",
        _PATH + "/pins/{message_id}",
        "team_rooms_unpin",
        tags=_TAGS,
        response_data=RoomSnapshot,
    ),
)
