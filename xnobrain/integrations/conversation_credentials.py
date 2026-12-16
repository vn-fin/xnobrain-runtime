"""Install only the workspace's scoped Router credential in native profile turns."""

import os
from contextlib import contextmanager
from pathlib import Path

from .accounting_context import current_accounting
from .llm_router_support import LLM_ROUTER_KEY_ENV, LLM_ROUTER_PROVIDER


def workspace_router_key() -> str:
    """Read the existing Router user secret without rotating or persisting it."""
    context = current_accounting()
    if context is not None:
        return context["binding"]["user_key"]
    token = os.environ.get("RUNTIME_LLM_API_KEY", "").strip()
    token_file = os.environ.get("RUNTIME_LLM_API_KEY_FILE", "").strip()
    if token_file:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip() or token
        except OSError:
            pass
    return token


@contextmanager
def conversation_profile_scope(profile_dir: Path, *, personal_brain: bool = False):
    """Keep native profile isolation while admitting the workspace Router user key.

    Native background/goal turns install an authoritative profile secret scope.
    A key injected by Control into the workspace environment/file otherwise need
    not exist in that profile's .env. Never merge the process environment: it can
    contain other profiles' credentials or private service/management secrets.
    """
    from agent.secret_scope import current_secret_scope, reset_secret_scope, set_secret_scope
    from gateway.run import _profile_runtime_scope

    from .extension_policy import validate_profile_extensions

    validate_profile_extensions(profile_dir)

    with _profile_runtime_scope(profile_dir):
        from .extension_engine import refresh_profile_mcp, refresh_profile_plugins

        refresh_profile_plugins(profile_dir)
        refresh_profile_mcp(profile_dir, personal_brain=personal_brain)
        secrets = dict(current_secret_scope() or {})
        secrets.update(_channel_credentials(profile_dir))
        key = workspace_router_key()
        if key:
            secrets[LLM_ROUTER_KEY_ENV] = key
        token = set_secret_scope(secrets)
        try:
            yield
        finally:
            reset_secret_scope(token)


def _channel_credentials(profile) -> dict[str, str]:
    """Return this process's in-memory Control credentials for one profile."""
    from .control_channel_credentials import values_for_path

    return values_for_path(profile)


def _with_workspace_router_key(build, home):
    secrets = dict(build(home) or {})
    # Control-held channel credentials override a stale profile ``.env`` copy.
    secrets.update(_channel_credentials(home))
    key = workspace_router_key()
    if key:
        secrets[LLM_ROUTER_KEY_ENV] = key
    return secrets


def install_workspace_router_key_scope():
    """Permanently admit the workspace Router key into every profile scope.

    Hermes' multiplexed gateway rebuilds ``build_profile_secret_scope(home)``
    from each profile's ``.env`` on every inbound turn. The Router key lives in
    ``RUNTIME_LLM_API_KEY_FILE`` instead, so those turns would send an
    empty/placeholder key and the router would 401. This wraps the builder for
    the lifetime of the process. Returns the previous builder so callers (and
    tests) can restore it.
    """
    from agent import secret_scope

    original = secret_scope.build_profile_secret_scope
    if getattr(original, "_xnobrain_workspace_router_key", False):
        return original._xnobrain_original

    def build(home):
        return _with_workspace_router_key(original, home)

    build._xnobrain_workspace_router_key = True
    build._xnobrain_original = original
    secret_scope.build_profile_secret_scope = build
    return original


@contextmanager
def cron_profile_scope(profile_dir: Path):
    """Admit the workspace Router key into every profile scope cron rebuilds.

    Hermes ``run_one_job`` replaces the secret scope with
    ``build_profile_secret_scope(home)`` (profile ``.env`` only). The Router
    key lives in ``RUNTIME_LLM_API_KEY_FILE``, not that file, so cron would
    send an empty/placeholder key and the router would 401. Patch the builder
    for the fire so nested scopes still see the same key chat uses.
    """
    from agent import secret_scope

    original = secret_scope.build_profile_secret_scope

    def build(home):
        return _with_workspace_router_key(original, home)

    secret_scope.build_profile_secret_scope = build
    try:
        with conversation_profile_scope(profile_dir):
            yield
    finally:
        secret_scope.build_profile_secret_scope = original


def conversation_model_route(model: str, base_url: str) -> dict[str, str]:
    """Use the same server-owned inference endpoint for chat and resumed goals."""
    route = {"model": model} if model else {}
    if base_url:
        route.update(provider=LLM_ROUTER_PROVIDER, base_url=base_url)
        key = workspace_router_key()
        if key:
            route["api_key"] = key
    return route
