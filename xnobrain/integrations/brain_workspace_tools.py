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
    BrainTaskRun,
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
    "- Before creating any new agent (standalone or as part of a new Task/team), ALWAYS inspect the user's "
    "connected models first (via agent_maker_inspect or brain_agent_inspect -> model_catalog.data). "
    "If the user has NOT specified which model(s) to use yet, DO NOT default to 'auto' and do not build the "
    "new agent(s) yet: list the relevant connected models, suggest which connected model fits each agent/task "
    "best (e.g. faster/lighter connected model for data fetching or routing, stronger reasoning connected model "
    "for deep analysis, synthesis, or writing), and ask the user to confirm or choose before creating. "
    "Only use 'auto' if the user explicitly asks for 'auto'.\n"
    "- To inspect or edit an ALREADY-CREATED/active agent (name, description, model, reasoning effort, "
    "SOUL.md, workspace/AGENTS.md, or skills), call brain_agent_inspect and brain_agent_update directly. "
    "Never call agent_maker_prepare on an active blueprint and never create a duplicate agent when asked to edit an existing one.\n"
    "- To list, create, update, run, organize, or delete Tasks (Teams shown under Task folders in the sidebar) "
    "and Task folders, use brain_task_list, brain_task_save, brain_task_run, brain_task_delete, "
    "brain_task_folder_save, and brain_task_folder_delete. "
    "Tasks are multi-stage/team workflows nested inside a Task folder (parent task group), separate from standalone agents.\n"
    "- IMPORTANT Team membership rule: NEVER include Brain (`big-brother`) inside any Task/Team you create — "
    "not in `members`, not as `orchestrator_id`, not as `synthesis_agent_id`, and not in `workflow` steps. "
    "Pick one of the team's specialist agents as `orchestrator_id` (or omit `orchestrator_id` so the runtime "
    "automatically selects the team's lead specialist). Users can open and chat directly with that Team without Brain, "
    "and Brain sits above teams and can work with or execute any saved Team via `brain_task_run(task_id, prompt)`.\n"
    "- IMPORTANT: Every Task (team agent) MUST belong to a Task folder (`folder_id` is required). "
    "Before creating a Task with brain_task_save, always check existing folders with brain_task_list; reuse a matching "
    "Task folder or create a new Task folder first with brain_task_folder_save, then pass its folder_id to brain_task_save."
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
        "Create a new Task (Team) inside a Task folder (folder_id is REQUIRED — create or select a Task folder first with brain_task_folder_save / brain_task_list), or update an existing Task by passing task_id. Never include Brain (big-brother) in members, workflow, orchestrator_id, or synthesis_agent_id; assign specialist agents only (omit orchestrator_id to pick the specialist lead automatically).",
        BrainTaskSave,
    ),
    (
        "brain_task_run",
        "Run or collaborate with an existing Task (Team) by task_id for a given prompt and return its specialist stage outputs and synthesized result. Brain calls teams with this tool instead of being a member inside the team.",
        BrainTaskRun,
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
        service, agent, run_id, trusted, tool_progress_callback, admission, loop, pending = binding
        future = asyncio.run_coroutine_threadsafe(
            service.execute(
                name,
                args,
                agent=agent,
                session=session,
                run_id=run_id,
                trusted=trusted,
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
                    "code": "invalid_brain_workspace_request",
                    "message": str(first_msg),
                    "fields": [list(item["loc"]) for item in error.errors()],
                },
            }
        )
    except (StoreError, ServiceError) as error:
        return json.dumps({"success": False, "error": {"code": error.code, "message": str(error)}})
    except CancelledError:
        return json.dumps({"success": False, "error": {"code": "brain_workspace_run_inactive"}})
    except Exception:
        return json.dumps({"success": False, "error": {"code": "brain_workspace_operation_failed"}})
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
def bind_run(
    service,
    agent: str,
    session: str,
    run_id: str,
    trusted,
    *,
    tool_progress_callback=None,
    admission=None,
):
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
