"""Resolve channel bot authority from private workspace provisioning."""

from __future__ import annotations

import os
from pathlib import Path

from .workload_identity import WorkloadIdentityError, resolve_service_identity

BOT_FILE = "channel_bot.json"


def organization_scope() -> tuple[str, str] | None:
    """Return the configured organization tenant and public ID, never request metadata."""
    kind = os.getenv("RUNTIME_WORKSPACE_OWNER_KIND", "").strip().casefold()
    if kind and kind != "organization":
        return None
    tenant = os.getenv("RUNTIME_WORKSPACE_OWNER_TENANT_ID", "").strip()
    organization = os.getenv("RUNTIME_WORKSPACE_ORGANIZATION_ID", "").strip()
    if not tenant and not organization:
        # Dedicated source Runtime. Control publishes a private workload file
        # only after resolving its single database-bound organization.
        try:
            identity = resolve_service_identity()
        except WorkloadIdentityError:
            return None
        if (
            not identity
            or identity.kind != "source"
            or not identity.user_id.startswith("organization:")
        ):
            return None
        organization = identity.user_id.removeprefix("organization:")
        tenant = identity.tenant_id
    if not organization or tenant != "organization-" + organization:
        return None
    return tenant, organization


def blocked_bot_profile(profile: Path) -> bool:
    """Leave ordinary channels alone and quarantine legacy personal bot profiles."""
    marker = Path(profile) / BOT_FILE
    if marker.is_symlink():
        return True
    if not marker.is_file():
        return False
    scope = organization_scope()
    if scope is None:
        return True
    from ..repositories.channels import ChannelsRepository

    try:
        owner = ChannelsRepository(None).read_owner(profile)
    except (OSError, ValueError, RuntimeError):
        return True
    return not (
        owner
        and owner.get("owner_kind") == "organization"
        and owner.get("agent_id") == profile.name
        and (owner.get("tenant_id"), owner.get("organization_id")) == scope
    )
