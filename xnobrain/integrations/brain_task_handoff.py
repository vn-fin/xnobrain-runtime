"""Internal handoff rules for personal Brain tasks only."""

import json
import os
from contextlib import contextmanager

BOARD = "xnobrain-brain-tasks"
HANDOFF = (
    "Complete the user's request and hand the actual result back internally. "
    "Call kanban_complete once for this task with the finished answer in summary. "
    "Internal completion is required even for text-only requests or when the user "
    "asks for no external tools. Do not send or publish the result externally. "
    "This is an unattended task. Do not ask for confirmation to return the result "
    "to the requester. Never assume consent for other actions. "
    "Use kanban_block only for a real unresolved dependency, explaining exactly "
    "what is missing. Never make placeholder or demonstration tool calls."
)


def worker_request(task_id, board):
    request = f"work kanban task {task_id}"
    return f"{request}\n{HANDOFF}" if board == BOARD else request


@contextmanager
def guard_brain_handoff():
    """Keep the dedicated worker noninteractive and reject dummy block calls."""
    if os.getenv("HERMES_KANBAN_BOARD") != BOARD or not os.getenv("HERMES_KANBAN_TASK"):
        yield
        return

    from tools import clarify_tool, kanban_tools  # noqa: F401  # Register native tools first.
    from tools.registry import registry

    entry = registry.get_entry("kanban_block")
    native = entry.handler
    # Hermes dispatches clarify outside the registry handler. Exclude its
    # definition before the worker constructs the model's tool list.
    clarify = registry.get_entry("clarify")
    original_check = clarify.check_fn

    def guarded(args, **kwargs):
        reason = str(args.get("reason") or "").strip().casefold().strip(" .!<>[]")
        if reason in {"", "placeholder", "todo", "tbd", "n/a", "..."}:
            return json.dumps({"error": "Task is still active. " + HANDOFF})
        return native(args, **kwargs)

    entry.handler = guarded
    clarify.check_fn = lambda: False
    try:
        yield
    finally:
        clarify.check_fn = original_check
        entry.handler = native
