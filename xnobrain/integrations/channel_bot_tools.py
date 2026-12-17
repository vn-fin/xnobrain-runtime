"""Organization Brain tool for viewing and editing "Bot hỗ trợ kênh".

Only the organization Brain run that Control signed as this agent's channel
manager is bound to the tool. The tool never accepts credentials: connection
secrets are entered on the channel bot page, never in chat.
"""

from __future__ import annotations

import copy
import json
import threading
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..defaults import BRAIN_AGENT_ID
from ..models.channel_bots import ChannelBotCreate, ChannelBotPatch
from ..services.base import ServiceError
from ..trusted_context import TrustedRequestContext

_LOCK = threading.RLock()
_BINDINGS: dict[str, tuple[Any, TrustedRequestContext]] = {}
_SCHEMAS: dict[str, Any] = {}

TOOL_NAME = "xnobrain_channel_bots"
TOOLSET = "xnobrain_channel_bots"
_BOT_ID_ACTIONS = frozenset({"get", "options", "update", "activity"})
_BOT_BODY_ACTIONS = frozenset({"create", "update"})
# Any key containing one of these markers is refused before it reaches a model,
# so a token pasted into the bot body can never be stored or echoed back.
_CREDENTIAL_MARKERS = ("token", "secret", "password", "credential", "passwd")

CHANNEL_BOTS_GUIDANCE = (
    "When an organization administrator asks to set up, review or change a channel "
    "bot (Bot hỗ trợ kênh), use xnobrain_channel_bots. Look first: action='list' "
    "for the existing bots, then 'get' or 'options' before changing one. Then "
    "create or update exactly what the user asked for and summarise what changed. "
    "Every bot needs a concrete model (bot.model); ask the user which model to use "
    "if they did not choose one. "
    "Never ask for or accept tokens, passwords, secrets or QR values in chat: when "
    "a bot is not connected, point the user to Agent → Bot hỗ trợ kênh → <bot name> "
    "→ tab Kênh to finish there. Deleting a bot is not available."
)


class ChannelBotsArguments(BaseModel):
    """Tool arguments; credentials are not part of the contract at all."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["list", "get", "options", "create", "update", "activity"] = Field(
        description="What to do with the organization's channel bots."
    )
    bot_id: str | None = Field(
        default=None,
        max_length=200,
        description="Target bot id; required for get, options, update and activity.",
    )
    bot: dict[str, Any] | None = Field(
        default=None,
        description=(
            "For create/update: name, channel (Telegram, Zalo, ZaloCN or Slack), "
            "model (required concrete model id, for example gpt-4o), team_id, "
            "status, prompt, tone, language, rules, filters{scope,block,"
            "action,forward_to,refuse}, context{members,products,files}, skills, "
            "tools, workflow_ids, approval_workflow_ids, daily_limit. Never a token, "
            "password or secret."
        ),
    )
    cursor: str | None = Field(
        default=None,
        max_length=32,
        description="Activity page cursor; only valid for activity.",
    )

    @model_validator(mode="after")
    def validate_action_fields(self) -> "ChannelBotsArguments":
        needs_bot_id = self.action in _BOT_ID_ACTIONS
        needs_bot = self.action in _BOT_BODY_ACTIONS
        if needs_bot_id and not str(self.bot_id or "").strip():
            raise ValueError("bot_id is required for this action")
        if not needs_bot_id and self.bot_id is not None:
            raise ValueError("bot_id is only valid for get, options, update or activity")
        if needs_bot and not (isinstance(self.bot, dict) and self.bot):
            raise ValueError("bot is required for create or update")
        if not needs_bot and self.bot is not None:
            raise ValueError("bot is only valid for create or update")
        if self.cursor is not None and self.action != "activity":
            raise ValueError("cursor is only valid for activity")
        return self


def _credential_key(value: Any) -> bool:
    """True when any mapping key anywhere in ``value`` looks like a credential."""
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key or "").strip().casefold()
            if any(marker in name for marker in _CREDENTIAL_MARKERS):
                return True
            if _credential_key(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_credential_key(item) for item in value)
    return False


def _error(code: str, message: str = "") -> str:
    error: dict[str, str] = {"code": code}
    if message:
        error["message"] = message
    return json.dumps({"success": False, "error": error}, ensure_ascii=False)


def _signed_manager(principal: Any, name: str) -> bool:
    """True only for the Control-signed channel manager of ``name``."""
    return (
        isinstance(principal, TrustedRequestContext)
        and bool(principal.subject)
        and bool(str(principal.organization_id or ""))
        and str(principal.channel_manage_agent_id or "") == str(name)
    )


def allowed_for_run(principal: Any, *, name: str, organization_connect: bool) -> bool:
    """Gate the tool to the organization Brain run, never a personal one.

    ``organization_connect`` is the connect tool's organization condition; the
    extra checks make this helper safe to test and to call on its own.
    """
    if not organization_connect:
        return False
    if str(name or "") != BRAIN_AGENT_ID:
        return False
    return _signed_manager(principal, str(name))


def _public_bot(value: Any) -> dict[str, Any]:
    bot = dict(value) if isinstance(value, dict) else {}
    bot.pop("key_masked", None)
    return bot


def _compact_bot(value: Any) -> dict[str, Any]:
    bot = value if isinstance(value, dict) else {}
    groups = bot.get("groups")
    return {
        "id": str(bot.get("id") or ""),
        "name": str(bot.get("name") or ""),
        "channel": str(bot.get("channel") or ""),
        "status": str(bot.get("status") or ""),
        "connected": bool(bot.get("connected")),
        "groups_count": len(groups) if isinstance(groups, list) else 0,
    }


def _connect_instruction(channel: str) -> str:
    if channel == "Telegram":
        return "dán bot token Telegram"
    if channel == "Zalo":
        return "dán bot token Zalo Bot"
    if channel == "ZaloCN":
        return "quét mã QR để đăng nhập Zalo Cá Nhân"
    if channel == "Slack":
        return "dán cả hai token Slack (Bot token và App token)"
    return "nhập thông tin kết nối của kênh"


def _with_next_steps(bot: dict[str, Any]) -> dict[str, Any]:
    if bot.get("connected") is True:
        return bot
    name = str(bot.get("name") or "bot")
    channel = str(bot.get("channel") or "")
    bot["next_steps"] = (
        f'Bot "{name}" chưa kết nối. Vào Agent → Bot hỗ trợ kênh → {name} → '
        f"tab Kênh để {_connect_instruction(channel)}. "
        "Không gửi token hay mã QR trong chat."
    )
    return bot


def _dispatch(
    service: Any, request: ChannelBotsArguments, principal: TrustedRequestContext
) -> dict[str, Any]:
    if request.action == "list":
        result = service.list_bots()
        items = result.get("items") if isinstance(result, dict) else None
        return {
            "bots": [
                _compact_bot(item)
                for item in items or []
                if isinstance(item, dict)
            ]
        }
    bot_id = str(request.bot_id or "").strip()
    if request.action == "get":
        return {"bot": _public_bot(service.get_bot(bot_id))}
    if request.action == "options":
        return {"options": service.options(bot_id)}
    if request.action == "activity":
        return {"activity": service.activity(bot_id, request.cursor)}
    if request.action == "create":
        body = ChannelBotCreate.model_validate(request.bot).model_dump()
        return {"bot": _with_next_steps(_public_bot(service.create_bot(body, trusted=principal)))}
    body = ChannelBotPatch.model_validate(request.bot).model_dump(exclude_unset=True)
    trusted = replace(principal, channel_manage_agent_id=bot_id)
    updated = service.patch_bot(bot_id, body, trusted=trusted)
    return {"bot": _with_next_steps(_public_bot(updated))}


def call(name, args, **kwargs):
    session = str(kwargs.get("session_id") or "")
    with _LOCK:
        binding = _BINDINGS.get(session)
    if binding is None:
        return _error("channel_bots_authority_required")
    if _credential_key(args if isinstance(args, dict) else {}):
        return _error(
            "channel_bots_credentials_not_accepted",
            "Credentials are never accepted in chat",
        )
    try:
        request = ChannelBotsArguments.model_validate(args or {})
        service, principal = binding
        payload = _dispatch(service, request, principal)
    except ValidationError:
        return _error("invalid_channel_bots_request")
    except ServiceError as error:
        return _error(error.code or "channel_bots_failed", str(error))
    except Exception:
        # Never expose exception text or argument values through the tool result.
        return _error("channel_bots_failed")
    return json.dumps({"success": True, **payload}, ensure_ascii=False)


def _function_schema() -> dict:
    return {
        "name": TOOL_NAME,
        "description": (
            "Manage this organization's channel bots (Bot hỗ trợ kênh): list, "
            "inspect, create or update the bots that answer on Telegram, Zalo, "
            "Zalo Cá Nhân or Slack. Use action='list' first to see existing bots, "
            "'get' or 'options' before changing one, then 'create' or 'update' with "
            "exactly the fields the user asked for and summarise what changed. It "
            "never accepts tokens, passwords, secrets or QR values: when a bot is "
            "not connected, tell the user to finish in Agent → Bot hỗ trợ kênh → "
            "<bot name> → tab Kênh. Deleting a bot is not available."
        ),
        "parameters": ChannelBotsArguments.model_json_schema(),
    }


def register_tools(profile_dir):
    """Register the tool in the profile's registry scope.

    The engine rebuilds ``agent.tools`` from the registry between turns and drops
    tools appended by hand, so the tool must live in the registry. A profile scope
    keeps it out of every other agent's tool list; unbound runs get an error result.
    """
    from hermes_constants import hermes_home_key
    from tools.registry import registry

    scope = hermes_home_key(profile_dir)
    with _LOCK:
        function = _function_schema()
        _SCHEMAS[TOOL_NAME] = {"type": "function", "function": function}
        if registry.get_entry(TOOL_NAME, scope=scope) is not None:
            return
        registry.register(
            name=TOOL_NAME,
            toolset=TOOLSET,
            schema=function,
            handler=lambda args, _name=TOOL_NAME, **kw: call(_name, args, **kw),
            description=function["description"],
            scope=scope,
        )


@contextmanager
def bind_run(service, session, principal=None):
    if service is None or not _signed_manager(principal, BRAIN_AGENT_ID):
        yield False
        return
    session = str(session or "")
    with _LOCK:
        if session in _BINDINGS:
            raise ServiceError(
                "Session already bound",
                status=409,
                code="channel_bots_session_busy",
            )
        _BINDINGS[session] = (service, principal)
    try:
        yield True
    finally:
        with _LOCK:
            _BINDINGS.pop(session, None)


def install_tools(agent, session, profile_dir):
    with _LOCK:
        if session not in _BINDINGS or int(getattr(agent, "_delegate_depth", 0) or 0):
            return
    register_tools(profile_dir)
    with _LOCK:
        schemas = copy.deepcopy(list(_SCHEMAS.values()))
    existing = {tool.get("function", {}).get("name") for tool in getattr(agent, "tools", [])}
    agent.tools = list(getattr(agent, "tools", []) or []) + [
        tool for tool in schemas if tool["function"]["name"] not in existing
    ]
    agent.valid_tool_names = set(getattr(agent, "valid_tool_names", set())) | set(_SCHEMAS)
    # Without the toolset the between-turns refresh filters the registry tool out.
    enabled = getattr(agent, "enabled_toolsets", None)
    if enabled is not None and TOOLSET not in enabled:
        agent.enabled_toolsets = sorted({*enabled, TOOLSET})
