"""Channel bot routes for an organization workspace or the caller's personal workspace."""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from ..models.channel_bots import (
    ChannelBotChat,
    ChannelBotCreate,
    ChannelBotCredentialPut,
    ChannelBotPatch,
)
from ..trusted_context import from_request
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


def _workspace_identity() -> tuple[str, str, str]:
    """Return the runtime's token, owner tenant, and organization ids."""
    return (
        os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "").strip(),
        os.getenv("RUNTIME_WORKSPACE_OWNER_TENANT_ID", "").strip(),
        os.getenv("RUNTIME_WORKSPACE_ORGANIZATION_ID", "").strip(),
    )


def org_admin_signature(
    token: str,
    method: str,
    path: str,
    user_id: str,
    tenant_id: str,
    organization_id: str,
) -> str:
    material = "\n".join(
        (method.upper(), path, user_id, tenant_id, organization_id)
    ).encode("utf-8")
    return hmac.new(token.encode("utf-8"), material, hashlib.sha256).hexdigest()


def verify_org_admin_request(request: Request) -> bool:
    """Recompute Control's signature over the forwarded method and path.

    An organization workspace verifies against its configured tenant and
    organization ids. A personal workspace verifies against the signed principal
    for an empty organization id, using the configured tenant when present.
    """
    token, env_tenant_id, organization_id = _workspace_identity()
    owner_kind = os.getenv("RUNTIME_WORKSPACE_OWNER_KIND", "").strip().casefold()
    user_id = _single_header(request.headers, ORG_ADMIN_USER_HEADER)
    supplied = _single_header(request.headers, ORG_ADMIN_SIGNATURE_HEADER)
    if not token or not user_id:
        return False
    if len(user_id) > _MAX_IDENTITY_BYTES or not supplied:
        return False
    if any(char in user_id for char in "\r\n"):
        return False
    if len(supplied) != 64 or not set(supplied) <= _SIGNATURE_HEX:
        return False
    if organization_id:
        if not env_tenant_id:
            return False
        tenant_id = env_tenant_id
        signed_organization_id = organization_id
    elif owner_kind != "organization":
        principal = from_request(request)
        if (
            not principal.subject
            or not principal.tenant_id
            or principal.organization_id != ""
            or principal.subject != user_id
        ):
            return False
        if env_tenant_id and env_tenant_id != principal.tenant_id:
            return False
        tenant_id = principal.tenant_id
        signed_organization_id = ""
    else:
        return False
    expected = org_admin_signature(
        token,
        request.method,
        request.url.path,
        user_id,
        tenant_id,
        signed_organization_id,
    )
    return hmac.compare_digest(supplied, expected)


async def require_org_admin_signature(request: Request) -> str:
    """FastAPI dependency: reject any unsigned ``/channel-bots`` call."""
    if not verify_org_admin_request(request):
        raise OrgAdminSignatureRequired()
    return _single_header(request.headers, ORG_ADMIN_USER_HEADER)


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
