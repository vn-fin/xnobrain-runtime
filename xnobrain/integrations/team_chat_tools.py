"""Native Team chat tools for executing Team workflows and calling teammates."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from concurrent.futures import CancelledError
from contextlib import contextmanager

from pydantic import ValidationError

from ..models.team_chat import TeamCallMember, TeamRunWorkflow
from ..repositories.base import StoreError
from ..services.base import ServiceError

_LOCK = threading.RLock()
_BINDINGS: dict[str, tuple] = {}
_SCHEMAS: dict[str, dict] = {}

TOOLSET = "xnobrain_team_chat"

_TOOL_SPECS = (
    (
        "team_run_workflow",
        "Execute the full multi-stage Team workflow across its configured specialist agents and return their stage outputs and final result.",
        TeamRunWorkflow,
    ),
    (
        "team_call_member",
        "Consult or invoke a single specialist teammate in this Team using that teammate's own profile, model, skills, and tools.",
        TeamCallMember,
    ),
)


def call(name: str, args: dict, **kwargs) -> str:
    session = str(kwargs.get("session_id") or "")
    with _LOCK:
        binding = _BINDINGS.get(session)
        if binding is None:
            return json.dumps({"success": False, "error": {"code": "team_chat_authority_required"}})
        service, agent, run_id, team_id, tool_progress_callback, admission, loop, pending = binding
        future = asyncio.run_coroutine_threadsafe(
            service.execute(
                name,
                args,
                agent=agent,
                session=session,
                run_id=run_id,
                team_id=team_id,
                tool_progress_callback=tool_progress_callback,
                admission=admission,
            ),
            loop,
        )
        pending.add(future)
    try:
        return json.dumps({"success": True, "data": future.result()}, ensure_ascii=False)
    except ValidationError as error:
        first_msg = error.errors()[0].get("msg") if error.errors() else "Invalid request"
        return json.dumps(
            {
                "success": False,
                "error": {
                    "code": "invalid_team_chat_request",
                    "message": str(first_msg),
                    "fields": [list(item["loc"]) for item in error.errors()],
                },
            }
        )
    except (StoreError, ServiceError) as error:
        return json.dumps({"success": False, "error": {"code": error.code, "message": str(error)}})
    except CancelledError:
        return json.dumps({"success": False, "error": {"code": "team_chat_run_inactive"}})
    except Exception:
        return json.dumps({"success": False, "error": {"code": "team_chat_operation_failed"}})
    finally:
        with _LOCK:
            pending.discard(future)


def register_tools(profile_dir) -> None:
    """Register Team chat tools in the profile's registry scope."""
    from hermes_constants import hermes_home_key
    from tools.registry import registry

    scope = hermes_home_key(profile_dir)
    with _LOCK:
        for name, description, model in _TOOL_SPECS:
            function = {
                "name": name,
                "description": description,
                "parameters": model.model_json_schema(),
            }
            _SCHEMAS[name] = {"type": "function", "function": function}
            if registry.get_entry(name, scope=scope) is not None:
                continue
            registry.register(
                name=name,
                toolset=TOOLSET,
                schema=function,
                handler=lambda args, _name=name, **kw: call(_name, args, **kw),
                description=description,
                scope=scope,
            )


@contextmanager
def bind_run(
    service,
    agent: str,
    session: str,
    run_id: str,
    team_id: str,
    *,
    tool_progress_callback=None,
    admission=None,
):
    clean_team_id = str(team_id or "").strip()
    if not clean_team_id:
        yield False
        return
    try:
        service.authority(agent, session, run_id, clean_team_id)
    except (StoreError, ServiceError):
        yield False
        return
    with _LOCK:
        if session in _BINDINGS:
            raise ServiceError(
                "Session already bound",
                status=409,
                code="team_chat_session_busy",
            )
        pending: set = set()
        _BINDINGS[session] = (
            service,
            agent,
            run_id,
            clean_team_id,
            tool_progress_callback,
            admission,
            asyncio.get_running_loop(),
            pending,
        )
    try:
        yield True
    finally:
        with _LOCK:
            _BINDINGS.pop(session, None)
            for future in list(pending):
                future.cancel()


def install_tools(agent, session: str, profile_dir) -> None:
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
    enabled = getattr(agent, "enabled_toolsets", None)
    if enabled is not None and TOOLSET not in enabled:
        agent.enabled_toolsets = sorted({*enabled, TOOLSET})
