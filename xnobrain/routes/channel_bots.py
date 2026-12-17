"""Signed channel bot routes for an organization workspace."""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from ..integrations.channel_bot_workspace import organization_scope
from ..models.channel_bots import (
    ChannelBotChat,
    ChannelBotCreate,
    ChannelBotCredentialPut,
    ChannelBotPatch,
)
from ..trusted_context import TrustedRequestContext
from .definition import route

ORG_ADMIN_USER_HEADER = "x-xnobrain-org-admin-user"
ORG_ADMIN_SIGNATURE_HEADER = "x-xnobrain-org-admin-signature"
_MAX_IDENTITY_BYTES = 512
_SIGNATURE_HEX = frozenset("0123456789abcdef")


class OrgAdminSignatureRequired(Exception):
    """A forwarded channel-bot request did not prove the workspace signature."""


def _single_header(headers: Any, name: str) -> str:
    try:
        values = headers.getlist(name)
    except AttributeError:
        value = headers.get(name)
        return str(value).strip() if value else ""
    if len(values) != 1:
        return ""
    return str(values[0]).strip()


def org_admin_signature(
    token: str,
    method: str,
    path: str,
    user_id: str,
    tenant_id: str,
    organization_id: str,
) -> str:
    material = "\n".join((method.upper(), path, user_id, tenant_id, organization_id)).encode(
        "utf-8"
    )
    return hmac.new(token.encode("utf-8"), material, hashlib.sha256).hexdigest()


async def require_org_admin_signature(request: Request) -> None:
    """Verify the signed actor and bind it to this workspace and exact bot."""
    token = os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "").strip()
    scope = organization_scope()
    user_id = _single_header(request.headers, ORG_ADMIN_USER_HEADER)
    supplied = _single_header(request.headers, ORG_ADMIN_SIGNATURE_HEADER)
    if (
        not token
        or not scope
        or not user_id
        or len(user_id.encode("utf-8")) > _MAX_IDENTITY_BYTES
        or any(char in user_id for char in "\r\n")
        or len(supplied) != 64
        or not set(supplied) <= _SIGNATURE_HEX
    ):
        raise OrgAdminSignatureRequired()
    tenant_id, organization_id = scope
    expected = org_admin_signature(
        token, request.method, request.url.path, user_id, tenant_id, organization_id
    )
    if not hmac.compare_digest(supplied, expected):
        raise OrgAdminSignatureRequired()
    request.state.channel_bot_admin = TrustedRequestContext(
        subject=user_id,
        tenant_id=tenant_id,
        organization_id=organization_id,
        channel_manage_agent_id=request.path_params.get("bot_id", ""),
    )


def install_error_handler(app: Any) -> None:
    """Render the signature failure in the runtime's existing error envelope."""

    async def handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            {
                "success": False,
                "message": "Organization admin signature is required",
                "status_code": 401,
                "error": {"code": "org_admin_signature_required"},
            },
            status_code=401,
        )

    app.add_exception_handler(OrgAdminSignatureRequired, handler)


_ORG_ADMIN = Depends(require_org_admin_signature)

ROUTES = (
    route(
        "GET",
        "/channel-bots",
        "channel_bots_list",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "POST",
        "/channel-bots",
        "channel_bots_create",
        ChannelBotCreate,
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "GET",
        "/channel-bots/{bot_id}",
        "channel_bots_get",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "PATCH",
        "/channel-bots/{bot_id}",
        "channel_bots_patch",
        ChannelBotPatch,
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "DELETE",
        "/channel-bots/{bot_id}",
        "channel_bots_delete",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "POST",
        "/channel-bots/{bot_id}/groups/{group_id}/leave",
        "channel_bots_leave_group",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "PUT",
        "/channel-bots/{bot_id}/credential",
        "channel_bots_credential_put",
        ChannelBotCredentialPut,
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "DELETE",
        "/channel-bots/{bot_id}/credential",
        "channel_bots_credential_delete",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "POST",
        "/channel-bots/{bot_id}/test",
        "channel_bots_test",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "POST",
        "/channel-bots/{bot_id}/zalo-qr",
        "channel_bots_zalo_qr_start",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "GET",
        "/channel-bots/{bot_id}/zalo-qr/{session_id}",
        "channel_bots_zalo_qr_status",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "DELETE",
        "/channel-bots/{bot_id}/zalo-qr/{session_id}",
        "channel_bots_zalo_qr_cancel",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "POST",
        "/channel-bots/{bot_id}/chat",
        "channel_bots_chat",
        ChannelBotChat,
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "GET",
        "/channel-bots/{bot_id}/activity",
        "channel_bots_activity",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
    route(
        "GET",
        "/channel-bots/{bot_id}/options",
        "channel_bots_options",
        tags=("Channel Bots",),
        dependencies=(_ORG_ADMIN,),
    ),
)
