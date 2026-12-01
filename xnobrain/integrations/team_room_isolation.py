"""Room-only Hermes context and tools, scoped to one native agent instance."""

import inspect
import json
from concurrent.futures import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import lru_cache, wraps
from pathlib import Path
from threading import Event, Lock

from ..feature_flags import FEATURE_TEAM_ROOM_CONVERSATIONS, enabled
from ..repositories.team_room_workspace import (
    ROOM_TEXT_BYTES,
    TeamRoomWorkspace,
    room_path,
    room_text,
)

SESSION_PREFIX = "room-session-"
_SCOPE = ContextVar("team_room_agent_options", default=None)
_DISPATCH = ContextVar("team_room_tool_dispatch", default=None)
_INSTALL = Lock()
_TOOL_UNAVAILABLE = json.dumps({"error": "Tool unavailable for this room"})
_OPTIONS = {
    "skip_context_files": True,
    "load_soul_identity": False,
    "skip_memory": True,
    "skip_background_review": True,
    "prefill_messages": None,
    "save_trajectories": False,
    "checkpoints_enabled": False,
    "fallback_model": None,
}
_FILE_TOOLS = {"list_files", "read_file", "write_file"}
_SAFE_TOOLS = {"todo": {"todo"}, "file": _FILE_TOOLS}
_ROOM_FILE_SCHEMAS = (
    {
        "name": "read_file",
        "description": "Read a UTF-8 Team Room file by relative path with line numbers.",
        "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer", "description": "First line, starting at 1"},
            "limit": {"type": "integer", "description": "Maximum lines to return"},
        },
        "required": ["path"],
    },
    {
        "name": "write_file",
        "description": "Write UTF-8 text to a Team Room file using an authorized relative path.",
        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
        "required": ["path", "content"],
    },
    {
        "name": "list_files",
        "description": "List Team Room files and folders. An empty path lists the root.",
        "properties": {
            "path": {"type": "string", "description": "Room-relative folder path"},
            "cursor": {"type": "string", "description": "Next cursor from a previous page"},
        },
        "required": [],
    },
)


@lru_cache(maxsize=1)
def supported():
    try:
        from hermes_state import SessionDB
        from run_agent import AIAgent, handle_function_call

        constructor = inspect.signature(AIAgent.__init__).parameters
        return (
            {*_OPTIONS, "enabled_toolsets", "session_db"}.issubset(constructor)
            and "db_path" in inspect.signature(SessionDB).parameters
            and callable(getattr(AIAgent, "_invoke_tool", None))
            and "session_id" in inspect.signature(handle_function_call).parameters
        )
    except (ImportError, AttributeError, ValueError):
        return False


def available():
    return enabled(FEATURE_TEAM_ROOM_CONVERSATIONS) and supported()


@contextmanager
def isolated_constructor(toolsets):
    from run_agent import AIAgent

    from ..services.base import ServiceError

    if not available():
        raise ServiceError(
            "Room isolation is unavailable", status=503, code="room_isolation_unavailable"
        )
    # Hermes imports AIAgent inside the adapter. Wrap the constructor once
    # and supply overrides only inside the originating executor thread.
    with _INSTALL:
        original = AIAgent.__init__
        if not getattr(original, "_xnobrain_room_aware", False):

            @wraps(original)
            def initialize(agent, *args, **kwargs):
                options = _SCOPE.get()
                if options is not None:
                    kwargs.update(options)
                return original(agent, *args, **kwargs)

            initialize._xnobrain_room_aware = True
            AIAgent.__init__ = initialize
    selected = sorted(set(toolsets).intersection(_SAFE_TOOLS))
    token = _SCOPE.set({**_OPTIONS, "enabled_toolsets": selected})
    try:
        yield
    finally:
        _SCOPE.reset(token)


@contextmanager
def scoped_tool_dispatch(session_id, dispatch):
    import run_agent

    # Hermes' sequential executor dispatches through the module, while its
    # parallel executor uses the agent instance. Both bind to one turn.
    with _INSTALL:
        original = run_agent.handle_function_call
        if not getattr(original, "_xnobrain_room_aware", False):

            @wraps(original)
            def handle(function_name, function_args, *args, **kwargs):
                session = str(kwargs.get("session_id") or "")
                scope = _DISPATCH.get()
                if scope is not None:
                    scoped_session, scoped_dispatch, active = scope
                    if session != scoped_session or not active.is_set():
                        return _TOOL_UNAVAILABLE
                    return scoped_dispatch(
                        function_name,
                        function_args,
                        lambda: original(function_name, function_args, *args, **kwargs),
                    )
                if session.startswith(SESSION_PREFIX):
                    return _TOOL_UNAVAILABLE
                return original(function_name, function_args, *args, **kwargs)

            handle._xnobrain_room_aware = True
            run_agent.handle_function_call = handle

    active = Event()
    active.set()
    token = _DISPATCH.set((session_id, dispatch, active))
    try:
        yield
    finally:
        active.clear()
        _DISPATCH.reset(token)


def constrain_tools(agent, toolsets, workspace, relative_root, *, remote=None, guard=None):
    from ..services.base import ServiceError

    tree = None
    if relative_root is not None:
        if len(room_path(relative_root).split("/")) != 2:
            raise ServiceError("Room file scope is unavailable", status=403, code="room_file_scope")
        tree = TeamRoomWorkspace(Path(workspace).resolve(), relative_root)
    names = set()
    for toolset in toolsets:
        names.update(_SAFE_TOOLS.get(toolset, ()))
    if tree is None:
        names.difference_update(_FILE_TOOLS)
    tools = [
        tool
        for tool in agent.tools or []
        if tool.get("function", {}).get("name") in names - _FILE_TOOLS
    ]
    # Room files use this service's storage. Hermes' file schemas are available
    # only when its own terminal backend passes the file tool requirements.
    if _FILE_TOOLS <= names:
        for schema in deepcopy(_ROOM_FILE_SCHEMAS):
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": schema["name"],
                        "description": schema["description"],
                        "parameters": {
                            "type": "object",
                            "properties": schema["properties"],
                            "required": schema["required"],
                        },
                    },
                }
            )
    agent.tools = tools
    agent.valid_tool_names = {tool["function"]["name"] for tool in tools}
    original = agent._invoke_tool

    def dispatch(function_name, function_args, fallback):
        if function_name not in names:
            return _TOOL_UNAVAILABLE
        if function_name in _FILE_TOOLS:
            try:
                if guard is not None:
                    guard()
                return json.dumps(
                    _room_files(tree, function_name, function_args, remote, guard),
                    ensure_ascii=False,
                )
            except (OSError, ValueError, TypeError, ServiceError, CancelledError) as error:
                return json.dumps(
                    {
                        "error": "Room file operation could not be completed",
                        "code": getattr(error, "code", "workspace_unavailable"),
                    }
                )
        return fallback()

    def invoke(function_name, function_args, *args, **kwargs):
        return dispatch(
            function_name,
            function_args,
            lambda: original(function_name, function_args, *args, **kwargs),
        )

    agent._invoke_tool = invoke
    return dispatch


def _room_files(tree, operation, args, remote, guard):
    from ..services.storage_budget import require_storage_growth

    if not isinstance(args, dict):
        raise ValueError("Room file arguments must be an object")
    path = args.get("path", "")
    if isinstance(path, str):
        path = path.removeprefix(f"{tree.root}/").removeprefix(f"{tree.scope}/")
    listing = operation == "list_files"
    if listing and isinstance(path, str):
        path = path.removesuffix("/") if path != "/" else path
    path = room_path(path, root=listing)
    folder = path.split("/", 1)[0]
    if remote is not None and folder not in {"inputs", "outputs"}:
        relative = path.removeprefix("workspace/") if path != "workspace" else ""
        return remote(operation, {**args, "path": room_path(relative, root=listing)})
    if listing:
        entries = tree.list(path)
        offset = max(0, int(args.get("cursor") or 0))
        result = {"path": path, "entries": entries[offset : offset + 100]}
        if offset + 100 < len(entries):
            result["next_cursor"] = str(offset + 100)
        return result
    if operation == "write_file":
        if tree.scope.startswith("organization-runs/") and folder != "outputs":
            raise ValueError("organization files are written only to outputs")
        require_storage_growth()
        raw = room_text(args.get("content"))
        tree.write(path, lambda output: output.write(raw), guard=guard)
        return {"path": path, "bytes_written": len(raw)}
    reader, size = tree.open_file(path)
    with reader:
        if size > ROOM_TEXT_BYTES:
            return {
                "error": "This file exceeds the room text read limit",
                "code": "workspace_file_too_large",
            }
        return room_read_result(path, reader.read(ROOM_TEXT_BYTES + 1), args)


def room_read_result(path, raw, args):
    if len(raw) > ROOM_TEXT_BYTES:
        return {
            "error": "This file exceeds the room text read limit",
            "code": "workspace_file_too_large",
        }
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return {"error": "This file is not UTF-8 text", "code": "workspace_file_not_text"}
    start = max(1, int(args.get("offset", 1)))
    limit = min(2_000, max(1, int(args.get("limit", 500))))
    numbered = "".join(
        f"{index}|{line}\n"
        for index, line in enumerate(lines[start - 1 : start - 1 + limit], start)
    )
    return {"path": path, "content": numbered[:100_000], "total_lines": len(lines)}
