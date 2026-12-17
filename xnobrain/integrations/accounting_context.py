"""Request-local workload credentials and attribution. No process env mutation."""

import hmac
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .organization_funding import funding_for, owns_organization_context, router_token_for
from .router_accounting import AccountingUnavailable

_CURRENT = ContextVar("xnobrain_accounting", default=None)
_ORGANIZATION_INFERENCE = ContextVar("xnobrain_organization_inference", default="")
_UNSIGNED_WARNED = False
_OPAQUE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


def accounting_enabled():
    mode = os.environ.get("RUNTIME_ACCOUNTING_MODE", "legacy").strip()
    if mode not in {"legacy", "router"}:
        raise AccountingUnavailable("Unsupported accounting mode")
    return mode == "router"


def accounting_binding(agent_id, context_id="personal", conversation_id=""):
    # An organization-owned workspace uses its own Router key. Organization
    # work on a member workspace requires the funding Control registered:
    # an organization model grant or the owner's opt-in to pay.
    if (
        context_id != "personal"
        and not owns_organization_context(context_id)
        and funding_for(conversation_id) is None
    ):
        raise AccountingUnavailable("Organization accounting is not activated")
    agent_id = str(agent_id or "").strip()
    if not _OPAQUE.fullmatch(agent_id):
        raise AccountingUnavailable("Agent accounting correlation is invalid")
    delegated_token = router_token_for(conversation_id) or _ORGANIZATION_INFERENCE.get()
    token = delegated_token or os.environ.get("RUNTIME_LLM_API_KEY", "").strip()
    token_file = os.environ.get("RUNTIME_LLM_API_KEY_FILE", "").strip()
    if token_file and not delegated_token:
        try:
            path = Path(token_file)
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise ValueError
            token = path.read_text(encoding="utf-8").strip() or token
        except (OSError, ValueError) as error:
            raise AccountingUnavailable("Router user key unavailable") from error
    if not token:
        raise AccountingUnavailable("Router user key unavailable")
    return {
        "local_agent_id": agent_id,
        "context_id": context_id,
        "agent_id": agent_id,
        "user_key": token,
        "capability_version": "gorouter-user-usage-v1",
    }


def _warn_unsigned():
    """Say once per process that this machine's calls will not count in Costs."""
    global _UNSIGNED_WARNED
    if _UNSIGNED_WARNED or not accounting_enabled():
        return
    _UNSIGNED_WARNED = True
    logging.getLogger(__name__).warning(
        "Model calls are not signed for cost reporting",
        extra={"event": "workspace_cost_key_unavailable"},
    )


def sign_workspace_usage(headers):
    """Bind managed inference to the execution VM independently of the payer."""
    from .workload_identity import WorkloadIdentityError, resolve_service_identity

    headers.pop("X-XNOBrain-Workspace-Proof", None)
    workspace = os.environ.get("RUNTIME_WORKSPACE_ID", "").strip()
    key = os.environ.get("RUNTIME_WORKSPACE_COST_KEY", "").strip()
    if not workspace or not key:
        try:
            identity = resolve_service_identity()
        except WorkloadIdentityError:
            _warn_unsigned()
            return
        if not identity or identity.kind != "source":
            _warn_unsigned()
            return
        workspace = workspace or identity.workspace_id
        key = key or identity.cost_key
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", workspace) or not re.fullmatch(
        r"[0-9a-f]{64}", key
    ):
        _warn_unsigned()
        return
    stamp = str(int(time.time()))
    fields = [stamp, workspace]
    for name in ("Agent", "Conversation", "Run"):
        fields.append(str(headers.get(f"X-GoRouter-{name}-Id") or ""))
    payload = "\n".join(fields).encode()
    signature = hmac.digest(key.encode(), payload, "sha256").hex()
    headers["X-XNOBrain-Workspace-Proof"] = f"v1.{stamp}.{workspace}.{signature}"


def current_accounting():
    current = _CURRENT.get()
    if not current:
        return current
    headers = dict(current["headers"])
    sign_workspace_usage(headers)
    return {**current, "headers": headers}


@contextmanager
def inference_accounting(binding, conversation_id="", run_id="", parent_run_id=""):
    headers = {"X-GoRouter-Agent-Id": binding["agent_id"]}
    for name, value in [
        ("Conversation", conversation_id),
        ("Run", run_id),
        ("Parent-Run", parent_run_id),
    ]:
        if value:
            if not _OPAQUE.fullmatch(value):
                raise AccountingUnavailable("Invalid accounting correlation")
            headers[f"X-GoRouter-{name}-Id"] = value
    # Router generates a fresh logical request ID per call. A conversation/run
    # ID is never reused as a request/idempotency key across model turns.
    token = _CURRENT.set({"binding": dict(binding), "headers": headers})
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def organization_inference(token):
    """Private signed team execution authority; never accepted from chat input."""
    if not accounting_enabled() or not str(token).startswith("xno-org-run."):
        raise AccountingUnavailable("Organization inference authority unavailable")
    binding = _ORGANIZATION_INFERENCE.set(token)
    try:
        yield
    finally:
        _ORGANIZATION_INFERENCE.reset(binding)
