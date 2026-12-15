"""Channel bot HTTP-to-service translation."""

from typing import Any, Callable

from ...trusted_context import TrustedRequestContext, from_request

Operation = tuple[Callable[[], Any], str, int]


def operations(handler: Any, request: Any, body: dict[str, Any]) -> dict[str, Operation]:
    service = handler.service.channel_bots
    path = getattr(request, "path_params", {}) or {}
    query = getattr(request, "query_params", {}) or {}
    bot_id = path.get("bot_id", "")
    headers = getattr(request, "headers", {}) or {}
    user_id = str(headers.get("x-xnobrain-org-admin-user") or "").strip()
    principal = from_request(request)
    trusted = (
        TrustedRequestContext(subject=principal.subject, tenant_id=principal.tenant_id)
        if principal.subject and not principal.organization_id
        else None
    )
    return {
        "channel_bots_list": (
            service.list_bots,
            "channel bots retrieved successfully",
            200,
        ),
        "channel_bots_create": (
            lambda: service.create_bot(body, trusted=trusted),
            "channel bot created successfully",
            201,
        ),
        "channel_bots_get": (
            lambda: service.get_bot(bot_id),
            "channel bot retrieved successfully",
            200,
        ),
        "channel_bots_patch": (
            lambda: service.patch_bot(bot_id, body, trusted=trusted),
            "channel bot updated successfully",
            200,
        ),
        "channel_bots_delete": (
            lambda: service.delete_bot(bot_id, trusted=trusted),
            "channel bot deleted successfully",
            204,
        ),
        "channel_bots_leave_group": (
            lambda: service.leave_group(bot_id, path.get("group_id", "")),
            "channel bot left the group successfully",
            200,
        ),
        "channel_bots_credential_put": (
            lambda: service.put_credential(bot_id, body, trusted=trusted),
            "channel bot credential saved successfully",
            200,
        ),
        "channel_bots_credential_delete": (
            lambda: service.delete_credential(bot_id, trusted=trusted),
            "channel bot credential removed successfully",
            200,
        ),
        "channel_bots_test": (
            lambda: service.test_bot(bot_id),
            "channel bot tested successfully",
            200,
        ),
        "channel_bots_zalo_qr_start": (
            lambda: service.start_zalo_qr(bot_id, trusted=trusted),
            "channel bot Zalo QR created successfully",
            200,
        ),
        "channel_bots_zalo_qr_status": (
            lambda: service.zalo_qr_status(bot_id, path.get("session_id", "")),
            "channel bot Zalo QR status retrieved successfully",
            200,
        ),
        "channel_bots_zalo_qr_cancel": (
            lambda: service.cancel_zalo_qr(bot_id, path.get("session_id", "")),
            "channel bot Zalo QR cancelled successfully",
            200,
        ),
        "channel_bots_activity": (
            lambda: service.activity(bot_id, query.get("cursor", "")),
            "channel bot activity retrieved successfully",
            200,
        ),
        "channel_bots_options": (
            lambda: service.options(bot_id),
            "channel bot options retrieved successfully",
            200,
        ),
        "channel_bots_chat": (
            lambda: service.chat(bot_id, body, user_id, trusted=trusted),
            "channel bot test turn completed successfully",
            200,
        ),
    }
