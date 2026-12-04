"""Native Brain workspace tools for editing active agents and managing tasks/folders."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from concurrent.futures import CancelledError
from contextlib import contextmanager

from pydantic import ValidationError

from ..models.brain_workspace import (
    BrainAgentInspect,
    BrainAgentUpdate,
    BrainTaskDelete,
    BrainTaskFolderDelete,
    BrainTaskFolderSave,
    BrainTaskList,
    BrainTaskSave,
)
from ..repositories.base import StoreError
from ..services.base import ServiceError
from ..trusted_context import TrustedRequestContext

_LOCK = threading.RLock()
_BINDINGS: dict[str, tuple] = {}
_SCHEMAS: dict[str, dict] = {}

TOOLSET = "xnobrain_brain_workspace"

BRAIN_WORKSPACE_GUIDANCE = (
    "You have default workspace administration tools for active agents, Tasks, and Task folders:\n"
    "- To inspect or edit an ALREADY-CREATED/active agent (name, description, model, reasoning effort, "
    "SOUL.md, workspace/AGENTS.md, or skills), call brain_agent_inspect and brain_agent_update directly. "
    "Never call agent_maker_prepare on an active blueprint and never create a duplicate agent when asked to edit an existing one.\n"
    "- To list, create, update, organize, or delete Tasks (shown under Task folders in the sidebar) and Task folders, "
    "use brain_task_list, brain_task_save, brain_task_delete, brain_task_folder_save, and brain_task_folder_delete. "
    "Tasks are multi-stage/team workflows under Task folders, separate from standalone agents."
)

_TOOL_SPECS = (
    (
        "brain_agent_inspect",
        "List all workspace agents and available models, or inspect one active agent in full including its SOUL.md and workspace/AGENTS.md.",
        BrainAgentInspect,
    ),
    (
        "brain_agent_update",
        "Edit an existing active agent directly: update display_name, description, model, provider, reasoning_effort, SOUL.md, workspace/AGENTS.md, or enable/disable skills. Use this instead of agent_maker_prepare when editing an already-created agent.",
        BrainAgentUpdate,
    ),
    (
        "brain_task_list",
        "List existing Tasks (Teams), Task folders, available workspace agents, and allowed toolsets.",
        BrainTaskList,
    ),
    (
        "brain_task_save",
        "Create a new Task (Team) shown in the sidebar Task folders section, or update an existing Task by passing task_id. Supports assigning folder_id, members, workflow steps, orchestrator_id, and synthesis_agent_id.",
        BrainTaskSave,
    ),
    (
        "brain_task_delete",
        "Delete an existing Task (Team) by task_id.",
        BrainTaskDelete,
    ),
    (
        "brain_task_folder_save",
        "Create a new Task folder in the sidebar, or rename/reorder an existing folder by passing folder_id.",
        BrainTaskFolderSave,
    ),
    (
        "brain_task_folder_delete",
        "Delete a Task folder by folder_id. Tasks inside it are kept and become ungrouped.",
        BrainTaskFolderDelete,
    ),
)


def call(name: str, args: dict, **kwargs) -> str:
    session = str(kwargs.get("session_id") or "")
    with _LOCK:
        binding = _BINDINGS.get(session)
        if binding is None:
            return json.dumps(
                {"success": False, "error": {"code": "brain_workspace_authority_required"}}
            )
        service, agent, run_id, trusted, loop, pending = binding
        future = asyncio.run_coroutine_threadsafe(
            service.execute(
                name,
                args,
                agent=agent,
                session=session,
                run_id=run_id,
                trusted=trusted,
            ),
            loop,
        )
        pending.add(future)
    try:
        return json.dumps({"success": True, "data": future.result()}, ensure_ascii=False)
    except ValidationError as error:
        return json.dumps(
            {
                "success": False,
                "error": {
                    "code": "invalid_brain_workspace_request",
                    "fields": [list(item["loc"]) for item in error.errors()],
                },
            }
        )
    except (StoreError, ServiceError) as error:
        return json.dumps(
            {"success": False, "error": {"code": error.code, "message": str(error)}}
        )
    except CancelledError:
        return json.dumps({"success": False, "error": {"code": "brain_workspace_run_inactive"}})
    except Exception:
        return json.dumps(
            {"success": False, "error": {"code": "brain_workspace_operation_failed"}}
        )
    finally:
        with _LOCK:
            pending.discard(future)


def register_tools(profile_dir) -> None:
    """Register Brain workspace tools in the profile's registry scope."""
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
def bind_run(service, agent: str, session: str, run_id: str, trusted):
    if not isinstance(trusted, TrustedRequestContext) or not trusted.subject:
        yield False
        return
    service.authority(agent, session, run_id, trusted)
    with _LOCK:
        if session in _BINDINGS:
            raise ServiceError(
                "Session already bound",
                status=409,
                code="brain_workspace_session_busy",
            )
        pending: set = set()
        _BINDINGS[session] = (
            service,
            agent,
            run_id,
            trusted,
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
