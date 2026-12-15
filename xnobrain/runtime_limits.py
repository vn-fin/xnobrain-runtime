"""Bounded environment settings for conversation and delegation execution."""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from typing import Any

SESSION_TIMEOUT_ENV = "RUNTIME_SESSION_TIMEOUT_SECONDS"
COMPAT_SESSION_TIMEOUT_ENV = "XNOBRAIN_SESSION_TIMEOUT_SECONDS"
LEGACY_SESSION_TIMEOUT_ENV = "HERMES_SESSION_TIMEOUT_SECONDS"
PARALLEL_AGENTS_ENV = "RUNTIME_DELEGATION_MAX_CONCURRENT_CHILDREN"
COMPAT_PARALLEL_AGENTS_ENV = "XNOBRAIN_MAX_PARALLEL_AGENTS"
LEGACY_PARALLEL_AGENTS_ENV = "DELEGATION_MAX_CONCURRENT_CHILDREN"
DEFAULT_SESSION_TIMEOUT_SECONDS = 86400
MAX_SESSION_TIMEOUT_SECONDS = 86400
DEFAULT_PARALLEL_AGENTS = 3
MAX_PARALLEL_AGENTS = 5
CONCURRENT_WORK_TURNS_ENV = "RUNTIME_CONCURRENT_WORK_MAX_TURNS"
CONCURRENT_WORK_DEPTH_ENV = "RUNTIME_CONCURRENT_WORK_MAX_DEPTH"
DEFAULT_CONCURRENT_WORK_TURNS = 90
MAX_CONCURRENT_WORK_TURNS = 500
DEFAULT_CONCURRENT_WORK_DEPTH = 1
MAX_CONCURRENT_WORK_DEPTH = 4


# Hermes' own switches. Long enough for a reasoning model to think silently,
# short enough to recover when the model stops answering.
MODEL_SILENCE_DEFAULTS = {
    "HERMES_LOCAL_STREAM_STALE_TIMEOUT": "300",
    "HERMES_API_CALL_STALE_TIMEOUT": "600",
}


def limit_model_silence(env: MutableMapping[str, str] | None = None) -> None:
    """Retry a silent model call in minutes; an operator's own value wins.

    The router has a private address, so Hermes takes it for a local model: it
    waits 15 minutes on a silent stream and forever on a silent plain call.
    Profile config is no use here, as existing profiles are not rewritten.
    Worker processes inherit this from the server.
    """
    target = os.environ if env is None else env
    for name, value in MODEL_SILENCE_DEFAULTS.items():
        if not str(target.get(name, "")).strip():
            target[name] = value


def _bounded_int(value: Any, *, default: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, maximum))


def session_timeout_seconds(requested: Any = None) -> int:
    """Return the requested timeout, or the bounded environment default."""
    configured = _bounded_int(
        os.getenv(
            SESSION_TIMEOUT_ENV,
            os.getenv(COMPAT_SESSION_TIMEOUT_ENV, os.getenv(LEGACY_SESSION_TIMEOUT_ENV)),
        ),
        default=DEFAULT_SESSION_TIMEOUT_SECONDS,
        maximum=MAX_SESSION_TIMEOUT_SECONDS,
    )
    return _bounded_int(requested, default=configured, maximum=MAX_SESSION_TIMEOUT_SECONDS)


def max_parallel_agents(configured: Any = None) -> int:
    """Return a delegation slot count constrained to this host's safe cap."""
    value = (
        os.getenv(
            PARALLEL_AGENTS_ENV,
            os.getenv(COMPAT_PARALLEL_AGENTS_ENV, os.getenv(LEGACY_PARALLEL_AGENTS_ENV)),
        )
        if configured is None
        else configured
    )
    return _bounded_int(
        value,
        default=DEFAULT_PARALLEL_AGENTS,
        maximum=MAX_PARALLEL_AGENTS,
    )


def concurrent_work_max_turns() -> int:
    """Return the shared provider-request cap for one parent run."""
    return _bounded_int(
        os.getenv(CONCURRENT_WORK_TURNS_ENV),
        default=DEFAULT_CONCURRENT_WORK_TURNS,
        maximum=MAX_CONCURRENT_WORK_TURNS,
    )


def concurrent_work_max_depth() -> int:
    """Return the server-owned delegation depth cap for one parent run."""
    return _bounded_int(
        os.getenv(CONCURRENT_WORK_DEPTH_ENV),
        default=DEFAULT_CONCURRENT_WORK_DEPTH,
        maximum=MAX_CONCURRENT_WORK_DEPTH,
    )
