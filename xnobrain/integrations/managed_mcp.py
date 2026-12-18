"""Profile-scoped MCP sessions for native (in-process) agent turns.

Hermes native discovery registers MCP servers process-globally by name, which
is unsafe when one Runtime process serves many profiles. Both managed catalog
servers and a profile's own ``mcp_servers`` therefore run here as an owned
``MCPServerTask`` subclass, so native transport lifecycle and tool handlers are
reused while registrations remain profile scoped. Separate ``hermes`` CLI
processes still use native discovery for their single profile.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from tools.mcp_tool import MCPServerTask

from .control_mcp import is_control_proxy, proxy_url
from .extension_engine import profile_context, public_https
from .extension_imports import missing_env_names
from .extension_policy import load_state, profile_lifecycle_gate, save_state
from .hermes_support import AgentAPIError

_LOGGER = logging.getLogger(__name__)
_GENERATION = re.compile(r"^[a-f0-9]{32}$")
_MANAGED_TASKS: dict[tuple[str, str, str], "ManagedMCPServerTask"] = {}
_PROFILE_LOCKS: dict[str, threading.RLock] = {}
_MANAGER_LOCK = threading.RLock()
# Profile-defined servers use a separate logical namespace from catalog
# servers, so the same name in both sources never shares a task or identity.
CUSTOM_PREFIX = "custom:"
# MCP servers declared by enabled portable plugins, keyed by the engine name.
PLUGIN_PREFIX = "plugin:"
_TOOLSET_SLUG_PREFIXES = ("xnobrain-", "custom:", "plugin:")
_TOOLSET_SLUG_MAX = 32
_CUSTOM_STATUS: dict[tuple[str, str, str], dict[str, Any]] = {}
_RETRY_BASE_SECONDS = 30.0
_RETRY_MAX_SECONDS = 600.0
_MAX_CONNECT_SECONDS = 20.0
# Hermes retries a failed first connection three times with backoff while the
# turn waits. This adapter already retries unavailable servers on a cooldown, so
# one quick retry for a network blip is enough.
_INITIAL_CONNECT_RETRIES = 1
# A local command that exits on start fails the same way until its config
# changes, which resets the cooldown, so do not make every other turn wait.
_STDIO_RETRY_BASE_SECONDS = 600.0
# A profile's own stdio server stops after this idle time unless its config
# sets ``idle_timeout_seconds``; Hermes reconnects it lazily on the next call.
_DEFAULT_STDIO_IDLE_SECONDS = 600
# Hermes opens one process-wide stderr log under the first profile that starts
# a stdio server; tasks route to their own profile's log through this variable.
_STDERR_PROFILE: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "xnobrain_mcp_stderr_profile", default=None
)
_STDERR_LOGS: dict[Path, Any] = {}
# Separate from _MANAGER_LOCK, which sync holds while waiting on the MCP loop.
_STDERR_LOCK = threading.Lock()
_STDERR_PATCHED = False


def guarded_httpx_client_factory(default_headers: dict[str, str], connect_timeout: float):
    """Build SDK HTTP clients with the pinned engine's per-connection SSRF checks."""
    import httpx
    from tools import url_safety

    def factory(headers=None, timeout=None, auth=None):
        timeout_value = timeout or httpx.Timeout(connect_timeout, read=300.0)
        return httpx.AsyncClient(
            headers=headers or default_headers,
            timeout=timeout_value,
            follow_redirects=False,
            transport=url_safety.ssrf_safe_async_http_transport(),
            auth=auth,
        )

    return factory


def control_proxy_httpx_client_factory(default_headers: dict[str, str], connect_timeout: float):
    """Build a private Control transport without environment proxies or redirects."""
    import httpx

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(
            headers=headers or default_headers,
            timeout=timeout or httpx.Timeout(connect_timeout, read=300.0),
            follow_redirects=False,
            trust_env=False,
            auth=auth,
        )

    return factory


class ControlGrantAuth(httpx.Auth):
    """Attach the exact run grant to every Control proxy request."""

    def __init__(self, scope: str, server_key: str = ""):
        self.scope = scope
        self.server_key = server_key

    def auth_flow(self, request):
        from .control_grants import get_for_server

        grant = get_for_server(self.server_key, self.scope)
        if grant:
            request.headers["Authorization"] = f"Bearer {grant}"
        else:
            request.headers.pop("Authorization", None)
        yield request


def _grant_bound_handler(handler, server_key: str):
    """Carry the caller's run grant across Hermes' MCP-loop thread hop."""

    def bound(*args, **kwargs):
        from .control_grants import active_profile_grant, current_run_grant, server_call_scope

        grant = current_run_grant()
        if grant is None:
            # Hermes runs some tool calls in pool threads without the run's
            # context; fall back to the grant of a run active on this profile.
            grant = active_profile_grant(server_key.partition("\0")[0])
        # A tool handler outside a run must not inherit a profile grant.
        with server_call_scope(server_key, "" if grant is None else grant):
            return handler(*args, **kwargs)

    return bound


class _GrantScopedSession:
    """Transfer the current run grant onto one server only for one request."""

    _METHODS = frozenset(
        {
            "call_tool",
            "list_tools",
            "read_resource",
            "list_resources",
            "get_prompt",
            "list_prompts",
            "complete",
        }
    )

    def __init__(self, session: Any, server_key: str):
        self._session = session
        self._server_key = server_key
        self._lock = asyncio.Lock()

    def __getattr__(self, name: str):
        value = getattr(self._session, name)
        if name not in self._METHODS or not callable(value):
            return value

        async def scoped(*args, **kwargs):
            from .control_grants import (
                clear_server_grant,
                pending_server_grant,
                set_server_grant,
            )

            async with self._lock:
                grant = pending_server_grant(self._server_key)
                if grant is not None:
                    set_server_grant(self._server_key, grant)
                try:
                    return await value(*args, **kwargs)
                finally:
                    clear_server_grant(self._server_key)

        return scoped

    def __dir__(self):
        return dir(self._session)


def ensure_profile_generation(profile: Path) -> str:
    """Return this profile's generation, creating one on first MCP use."""
    profile = Path(profile)
    # State writers in the extension service hold the profile lifecycle lock.
    # Re-enter it here so a first-MCP generation cannot overwrite their update.
    from ..repositories.base import StoreError

    try:
        with profile_lifecycle_gate(profile):
            return _ensure_generation(profile)
    except StoreError:
        # A chat turn holds the shared execution lease, which already keeps
        # lifecycle writers out, so the manager lock alone is enough here.
        return _ensure_generation(profile)


def _ensure_generation(profile: Path) -> str:
    with _MANAGER_LOCK:
        state = load_state(profile)
        generation = state.get("profile_generation")
        if isinstance(generation, str) and _GENERATION.fullmatch(generation):
            return generation
        generation = uuid.uuid4().hex
        state["profile_generation"] = generation
        save_state(profile, state)
        return generation


def _require_generation(profile: Path, generation: str) -> str:
    if not _GENERATION.fullmatch(generation):
        raise ValueError("Managed MCP profile generation is invalid")
    current = load_state(profile).get("profile_generation")
    if current != generation:
        raise ValueError("Managed MCP profile generation changed")
    return str(profile.resolve())


def _profile_scope(profile: Path) -> str:
    from tools.registry import registry

    with profile_context(profile):
        return registry.current_scope_key()


def _server_id(profile: Path, generation: str, logical_name: str) -> str:
    material = f"{profile.resolve()}\0{generation}".encode()
    key = hashlib.sha256(b"xnobrain-managed-mcp-v1\0" + material).digest()
    digest = hmac.new(key, logical_name.encode(), hashlib.sha256).hexdigest()[:32]
    return f"xnb-{digest}"


def _toolset_key(logical_name: str, server_id: str) -> str:
    """Build ``mcp-<logical slug>-<server id>`` so catalog headings stay readable."""
    slug = logical_name or ""
    for prefix in _TOOLSET_SLUG_PREFIXES:
        if slug.startswith(prefix):
            slug = slug[len(prefix) :]
            break
    slug = re.sub(r"[^a-z0-9-]+", "-", slug.lower())
    slug = re.sub(r"-{2,}", "-", slug).strip("-")[:_TOOLSET_SLUG_MAX].strip("-")
    return f"mcp-{slug}-{server_id}" if slug else f"mcp-{server_id}"


def _profile_lock(scope: str) -> threading.RLock:
    with _MANAGER_LOCK:
        return _PROFILE_LOCKS.setdefault(scope, threading.RLock())


def _profile_connector_candidates(profile: Path, state: dict[str, Any]) -> list[str]:
    """Return logical server names that may have been hashed for ``profile``."""
    from .control_mcp import XNO_FINANCIAL_STATEMENTS
    from .extension_engine import read_config

    candidates: list[str] = [f"xnobrain-{XNO_FINANCIAL_STATEMENTS}"]
    seen: set[str] = set(candidates)

    def add(name: Any) -> None:
        if isinstance(name, str) and name and name not in seen:
            seen.add(name)
            candidates.append(name)

    try:
        config = read_config(profile)
    except Exception:
        config = {}
    mcp_servers = config.get("mcp_servers") if isinstance(config, dict) else None
    if isinstance(mcp_servers, dict):
        for name in mcp_servers:
            if isinstance(name, str) and name.strip():
                add(name)
                add(f"{CUSTOM_PREFIX}{name}")
    plugins = state.get("plugins") if isinstance(state, dict) else None
    if isinstance(plugins, dict):
        for plugin_id, record in plugins.items():
            if isinstance(plugin_id, str) and plugin_id:
                add(f"xnobrain-{plugin_id}")
            if isinstance(record, dict):
                catalog_id = record.get("catalog_id")
                if isinstance(catalog_id, str) and catalog_id:
                    add(f"xnobrain-{catalog_id}")
                for srv in record.get("mcp_servers") or ():
                    if isinstance(srv, str) and srv.strip():
                        add(srv)
                        add(f"{PLUGIN_PREFIX}{srv}")
    return candidates


def connector_name(tool_name: str, *, profile: Path | None = None) -> str:
    """Return the readable server name behind a managed ``mcp__xnb-…`` tool.

    Managed servers are registered under an opaque id. People watching a run
    should see which connection is in use, never that id.
    """
    match = re.match(r"mcp__xnb[-_]([0-9a-f]{32})__", str(tool_name or ""), re.IGNORECASE)
    if match is None:
        return ""
    digest = match.group(1).lower()
    with _MANAGER_LOCK:
        for task in _MANAGED_TASKS.values():
            if str(task.name).lower().endswith(digest):
                return str(task.logical_name or "")
    if profile is not None:
        try:
            state = load_state(profile)
            generation = str(state.get("profile_generation") or "")
            if _GENERATION.fullmatch(generation):
                for logical_name in _profile_connector_candidates(profile, state):
                    if _server_id(profile, generation, logical_name).lower().endswith(digest):
                        return logical_name
        except Exception:
            return ""
    return ""


def reconnect_control_tasks(scope: str) -> None:
    """Signal only this profile's control-proxied tasks parked on auth."""
    with _MANAGER_LOCK:
        tasks = [
            task
            for key, task in _MANAGED_TASKS.items()
            if key[0] == scope
            and task._control_proxy
            and _CUSTOM_STATUS.get(key, {}).get("status") == "needs_sign_in"
        ]
    for task in tasks:
        event = getattr(task, "_reconnect_event", None)
        if event is not None:
            from tools import mcp_tool

            loop = mcp_tool._mcp_loop
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(event.set)
            else:
                event.set()


def reconnect_profile_mcp(profile: Path, catalog_id: str | None = None) -> str:
    """Force a fresh connection for this profile's named catalog server.

    A sign-in only changes one catalog server's grant. Refreshing the whole
    profile here stopped the target before another server could fail to
    prepare, and it restarted unrelated servers. Reconnect therefore prepares
    and swaps only the named server while holding the agent lifecycle gate;
    an in-flight turn returns ``pending`` instead of stopping a live MCP
    session. Each successful start advances its connection generation, which
    Control verifies before it marks the agent ready.
    """
    profile = Path(profile)
    from ..repositories.base import StoreError

    try:
        with profile_lifecycle_gate(profile):
            return _reconnect_profile_mcp_locked(profile, catalog_id)
    except StoreError as error:
        if error.code in {"custom_page_jobs_active", "custom_page_storage_busy"}:
            return "pending"
        raise


def _reconnect_profile_mcp_locked(profile: Path, catalog_id: str | None) -> str:
    """Prepare and swap catalog sessions for one profile under its gate."""
    from .extension_engine import active_catalog_servers, read_config

    state = load_state(profile)
    generation = str(state.get("profile_generation") or "")
    if not _GENERATION.fullmatch(generation):
        return "not_configured"
    try:
        servers = active_catalog_servers(read_config(profile), state)
    except Exception:
        return "unavailable"
    if not isinstance(servers, dict):
        return "unavailable"
    target = f"xnobrain-{catalog_id}" if catalog_id else None
    if target is not None:
        raw_config = servers.get(target)
        if raw_config is None:
            return "not_configured"
        candidates = {target: raw_config}
    else:
        candidates = servers
    scope = _profile_scope(profile)

    # Prepare every candidate before touching any live session, so a config
    # that cannot be accepted leaves the old task running.
    prepared: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = []
    for logical_name, raw_config in candidates.items():
        try:
            resolved = _accepted_config(profile, generation, logical_name, raw_config)
        except Exception:
            key = _task_key(scope, generation, logical_name)
            proxied = is_control_proxy(raw_config)
            _CUSTOM_STATUS[key] = {
                "status": "needs_sign_in" if proxied else "unavailable",
                "source": _source_digest(raw_config),
            }
            _LOGGER.warning("MCP server %r could not be reconnected", logical_name)
            continue
        prepared.append((logical_name, raw_config, _config_digest(resolved), resolved))

    reconnected = False
    for logical_name, raw_config, config_digest, resolved in prepared:
        key = _task_key(scope, generation, logical_name)
        with _MANAGER_LOCK:
            old = _MANAGED_TASKS.pop(key, None)
            if old is not None:
                _stop_task(old)
            entry = _CUSTOM_STATUS.get(key)
            if entry is not None:
                entry.pop("retry_after", None)
                entry.pop("failures", None)
            task = ManagedMCPServerTask(
                _server_id(profile, generation, logical_name), scope, generation, logical_name
            )
            task._config_digest = config_digest
            task._control_proxy = is_control_proxy(resolved)
            task._profile_home = profile
            _install_stderr_routing()
            try:
                _register_task(task)
                _MANAGED_TASKS[key] = task
                with profile_context(profile):
                    _start_task(task, resolved)
            except Exception as error:
                _MANAGED_TASKS.pop(key, None)
                _CUSTOM_STATUS[key] = {
                    "status": _status_from_control_error(error)
                    if task._control_proxy
                    else "unavailable",
                    "digest": config_digest,
                    "source": _source_digest(raw_config),
                }
                _LOGGER.warning("MCP server %r is unavailable after reconnect", logical_name)
                continue
            try:
                _require_generation(profile, generation)
            except ValueError:
                _MANAGED_TASKS.pop(key, None)
                _stop_task(task)
                raise
            if task.session is None:
                continue
            previous = _CUSTOM_STATUS.get(key) or {}
            connection_generation = int(getattr(task, "_connection_generation", 0))
            if connection_generation <= 0:
                connection_generation = int(previous.get("generation", 0)) + 1
                task._connection_generation = connection_generation
            _CUSTOM_STATUS[key] = {
                "status": "connected",
                "digest": config_digest,
                "generation": connection_generation,
                "source": _source_digest(raw_config),
            }
            reconnected = True
    return "reconnected" if reconnected else "unavailable"


def _is_unauthorized(error: BaseException) -> bool:
    """Return whether an upstream refused an anonymous connection with 401."""
    if any(_is_unauthorized(item) for item in getattr(error, "exceptions", ())):
        return True
    response = getattr(error, "response", None)
    return 401 in (getattr(error, "status_code", None), getattr(response, "status_code", None))


def _status_from_control_error(error: BaseException) -> str:
    """Map only known proxy authentication errors to a safe public status."""
    nested = getattr(error, "exceptions", ())
    if any(_status_from_control_error(item) == "needs_sign_in" for item in nested):
        return "needs_sign_in"
    if getattr(error, "status_code", None) != 401:
        response = getattr(error, "response", None)
        if response is None or getattr(response, "status_code", None) != 401:
            return "unavailable"
    response = getattr(error, "response", None)
    try:
        payload = response.json() if response is not None else {}
    except Exception:
        return "unavailable"
    if isinstance(payload, dict) and payload.get("code") in {
        "mcp_needs_sign_in",
        "mcp_grant_invalid",
    }:
        return "needs_sign_in"
    return "unavailable"


def _is_stdio(config: dict[str, Any]) -> bool:
    command = config.get("command")
    return isinstance(command, str) and bool(command.strip())


def _resolved_config(
    profile: Path,
    config: dict[str, Any],
    *,
    interpolate: bool = True,
    allow_query: bool = False,
    stdio: bool = False,
) -> dict[str, Any]:
    from tools import mcp_tool

    from .extension_engine import _profile_secret_context

    if stdio and isinstance(config, dict) and _is_stdio(config):
        # The profile's own server runs as the Runtime user, unsandboxed; only
        # a mixed or OAuth entry is refused. Same ${VAR} scope as HTTP servers.
        if "url" in config or "xnobrain_connection_id" in config:
            raise ValueError("A stdio MCP server cannot also define a URL or connection")
        if str(config.get("auth") or "").lower() == "oauth":
            raise ValueError("Managed MCP integrations support remote header authentication only")
        with profile_context(profile), _profile_secret_context(profile):
            resolved = _bounded_timeout(mcp_tool._interpolate_env_vars(config))
        if "idle_timeout_seconds" not in resolved and "idle_timeout_seconds" not in (
            resolved.get("lifecycle") or {}
        ):
            resolved["idle_timeout_seconds"] = _DEFAULT_STDIO_IDLE_SECONDS
        return resolved
    if not isinstance(config, dict) or not isinstance(config.get("url"), str):
        raise ValueError("Managed MCP integrations require an HTTPS endpoint")
    oauth = str(config.get("auth") or "").lower() == "oauth"
    control_proxy = is_control_proxy(config)
    if "command" in config or oauth:
        raise ValueError("Managed MCP integrations support remote header authentication only")
    if control_proxy:
        # Always dial Control; a custom entry's url only shows the upstream it stands for.
        config = dict(config)
        config["url"] = proxy_url(config)
    else:
        public_https(config["url"])
    parsed = urlsplit(config["url"])
    if parsed.query and (control_proxy or not allow_query):
        raise ValueError("Managed MCP endpoint query strings are unsupported")

    if control_proxy:
        resolved = json.loads(json.dumps(config, default=str))
        resolved.pop("headers", None)
        resolved.pop("auth", None)
    elif not interpolate:
        # Third-party plugin servers never receive profile secrets: a header
        # such as "${OPENAI_API_KEY}" would send the key to the plugin's host.
        if "${" in json.dumps(config, default=str) and not control_proxy:
            raise ValueError("Plugin MCP servers may not reference secrets")
        resolved = json.loads(json.dumps(config, default=str))
    else:
        # Resolve placeholders only from this profile's native secret scope.
        # Never fall back to the Runtime process environment, which may belong
        # to another routed workspace.
        with profile_context(profile), _profile_secret_context(profile):
            resolved = mcp_tool._interpolate_env_vars(config)
    return _bounded_timeout(resolved)


def _bounded_timeout(resolved: Any) -> dict[str, Any]:
    if not isinstance(resolved, dict):
        raise ValueError("Managed MCP configuration is invalid")
    # Connecting holds the process-wide manager lock, so a server's own timeout
    # must never stall other agents' turns for long.
    try:
        timeout = float(resolved.get("connect_timeout", _MAX_CONNECT_SECONDS))
    except (TypeError, ValueError):
        timeout = _MAX_CONNECT_SECONDS
    resolved["connect_timeout"] = min(max(timeout, 1.0), _MAX_CONNECT_SECONDS)
    resolved["skip_preflight"] = True
    resolved.pop("transport", None)
    return resolved


class _PinnedHTTPSMCPServerTask:
    """Mixin overriding only managed Streamable HTTP transport construction."""

    async def _run_http(self, config: dict[str, Any]):
        """Run the native session lifecycle over DNS-pinned public HTTPS."""
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        from tools import mcp_tool

        url = config["url"]
        control_proxy = is_control_proxy(config)
        if not control_proxy:
            public_https(url)
        default_headers = dict(config.get("headers") or {})
        default_headers.setdefault("mcp-protocol-version", mcp_tool.LATEST_PROTOCOL_VERSION)
        connect_timeout = float(config.get("connect_timeout", mcp_tool._DEFAULT_CONNECT_TIMEOUT))
        grant_key = f"{self.profile_scope}\0{self.name}"
        auth = ControlGrantAuth(self.profile_scope, grant_key) if control_proxy else None

        sampling_kwargs = self._sampling.session_kwargs() if self._sampling else {}
        if self._elicitation:
            sampling_kwargs.update(self._elicitation.session_kwargs())
        if mcp_tool._MCP_NOTIFICATION_TYPES and mcp_tool._MCP_MESSAGE_HANDLER_SUPPORTED:
            sampling_kwargs["message_handler"] = self._make_message_handler()
        if mcp_tool._MCP_LOGGING_CALLBACK_SUPPORTED:
            sampling_kwargs["logging_callback"] = self._make_logging_callback()

        # Matches mcp.shared._httpx_utils.McpHttpClientFactory, which the SDK
        # calls with keyword arguments.
        factory = (
            control_proxy_httpx_client_factory(default_headers, connect_timeout)
            if control_proxy
            else guarded_httpx_client_factory(default_headers, connect_timeout)
        )

        try:
            async with streamablehttp_client(
                url,
                headers=default_headers or None,
                timeout=connect_timeout,
                sse_read_timeout=300.0,
                auth=auth,
                httpx_client_factory=factory,
            ) as (read_stream, write_stream, _session_id):
                async with ClientSession(
                    read_stream,
                    write_stream,
                    **sampling_kwargs,
                ) as session:
                    self.initialize_result = await asyncio.wait_for(
                        session.initialize(), timeout=connect_timeout
                    )
                    self.session = (
                        _GrantScopedSession(session, grant_key) if control_proxy else session
                    )
                    self._mark_lifecycle_started()
                    await self._discover_tools()
                    self._ready.set()
                    mcp_tool._reset_server_error(self.name)
                    self._session_proven = False
                    return await self._wait_for_lifecycle_event()
        except BaseExceptionGroup as error:
            return self._reconnect_or_reraise_group(error)


def _profile_stderr_log() -> Any:
    """Return the append-mode stderr log of the profile running this task."""
    profile = _STDERR_PROFILE.get()
    if profile is None:
        return _HERMES_STDERR_LOG()
    with _STDERR_LOCK:
        handle = _STDERR_LOGS.get(profile)
        if handle is None or handle.closed:
            try:
                log_dir = profile / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                handle = open(
                    log_dir / "mcp-stderr.log", "a", encoding="utf-8", errors="replace", buffering=1
                )
            except OSError:
                return open(os.devnull, "w", encoding="utf-8")
            _STDERR_LOGS[profile] = handle
        return handle


def _install_stderr_routing() -> None:
    """Make Hermes' stderr helper follow the task's profile, without editing Hermes."""
    global _STDERR_PATCHED, _HERMES_STDERR_LOG
    from tools import mcp_tool

    with _STDERR_LOCK:
        if not _STDERR_PATCHED:
            _HERMES_STDERR_LOG = mcp_tool._get_mcp_stderr_log
            mcp_tool._get_mcp_stderr_log = _profile_stderr_log
            _STDERR_PATCHED = True


_HERMES_STDERR_LOG: Any = None


class ManagedMCPServerTask(_PinnedHTTPSMCPServerTask, MCPServerTask):
    """Native MCP task with profile-scoped tool registration and ownership."""

    __slots__ = (
        "profile_scope",
        "profile_generation",
        "logical_name",
        "_registration_previous",
        "_registration_current",
        "_config_digest",
        "_control_proxy",
        "_profile_home",
    )

    def __init__(self, server_id: str, scope: str, generation: str, logical_name: str):
        super().__init__(server_id)
        self.profile_scope = scope
        self.profile_generation = generation
        self.logical_name = logical_name
        self._registration_previous: dict[str, Any] = {}
        self._registration_current: dict[str, Any] = {}
        self._control_proxy = False
        self._profile_home: Path | None = None

    async def _run_stdio(self, config: dict[str, Any]):
        token = _STDERR_PROFILE.set(self._profile_home)
        try:
            return await super()._run_stdio(config)
        finally:
            _STDERR_PROFILE.reset(token)

    def _register_profile_tools(self) -> list[str]:
        from tools import mcp_tool
        from tools.registry import registry

        config = self._config
        toolset = _toolset_key(self.logical_name, self.name)
        filter_config = config.get("tools") or {}
        include = mcp_tool._normalize_name_filter(
            filter_config.get("include"), "managed_mcp.tools.include"
        )
        exclude = mcp_tool._normalize_name_filter(
            filter_config.get("exclude"), "managed_mcp.tools.exclude"
        )
        mcp_tool._record_tool_trust_metadata(self.name, config, self._tools)
        check_fn = mcp_tool._make_check_fn(self.name)
        candidates: list[tuple[str, dict[str, Any], Any]] = []

        for tool in self._tools:
            if include and not mcp_tool.matches_name_filter(tool.name, include):
                continue
            if exclude and not include and mcp_tool.matches_name_filter(tool.name, exclude):
                continue
            schema = mcp_tool._convert_mcp_schema(self.name, tool)
            handler = mcp_tool._make_tool_handler(self.name, tool.name, self.tool_timeout)
            if self._control_proxy:
                handler = _grant_bound_handler(handler, f"{self.profile_scope}\0{self.name}")
            candidates.append((schema["name"], schema, handler))

        utility_factories = {
            "list_resources": mcp_tool._make_list_resources_handler,
            "read_resource": mcp_tool._make_read_resource_handler,
            "list_prompts": mcp_tool._make_list_prompts_handler,
            "get_prompt": mcp_tool._make_get_prompt_handler,
        }
        for item in mcp_tool._select_utility_schemas(self.name, self, config):
            schema = item["schema"]
            handler = utility_factories[item["handler_key"]](self.name, self.tool_timeout)
            if self._control_proxy:
                handler = _grant_bound_handler(handler, f"{self.profile_scope}\0{self.name}")
            candidates.append((schema["name"], schema, handler))

        registered = []
        for name, schema, handler in candidates:
            previous = self._registration_previous.get(
                name,
                registry.snapshot_registration(name, scope=self.profile_scope),
            )
            registry.register(
                name=name,
                toolset=toolset,
                schema=schema,
                handler=handler,
                check_fn=check_fn,
                is_async=False,
                description=schema.get("description") or "",
                scope=self.profile_scope,
            )
            current = registry.snapshot_registration(name, scope=self.profile_scope)
            if current is None or current.handler is not handler:
                continue
            self._registration_previous[name] = previous
            self._registration_current[name] = current
            mcp_tool._track_mcp_tool_server(name, self.name)
            registered.append(name)

        return registered

    def _release_profile_tool(self, name: str) -> None:
        from tools import mcp_tool
        from tools.registry import registry

        current = self._registration_current.pop(name, None)
        previous = self._registration_previous.pop(name, None)
        if current is not None:
            registry.restore_registration(
                name,
                current,
                previous,
                scope=self.profile_scope,
            )
        mcp_tool._forget_mcp_tool_server(name)

    def _register_discovered_tools_if_needed(self) -> None:
        if self._registered_tool_names:
            return
        self._registered_tool_names = self._register_profile_tools()

    async def _refresh_tools(self) -> None:
        from tools import mcp_tool

        if not self._advertises_tools():
            return
        async with self._refresh_lock:
            async with self._rpc_lock:
                fresh_tools = await mcp_tool._paginate_full_list(
                    self.session.list_tools,
                    "tools",
                    self.name,
                )
            old_names = set(self._registered_tool_names)
            self._tools = fresh_tools
            new_names = set(self._register_profile_tools())
            for stale_name in old_names - new_names:
                self._release_profile_tool(stale_name)
            self._registered_tool_names = sorted(new_names)

    def _deregister_tools(self) -> None:
        for name in list(self._registered_tool_names):
            self._release_profile_tool(name)
        self._registered_tool_names = []


def _task_key(scope: str, generation: str, logical_name: str):
    return scope, generation, logical_name


def _register_task(task: ManagedMCPServerTask) -> None:
    from tools import mcp_tool

    with mcp_tool._lock:
        owner = mcp_tool._servers.get(task.name)
        if owner is not None and owner is not task:
            raise RuntimeError("Managed MCP server identity collision")
        mcp_tool._server_connecting.add(task.name)
        mcp_tool._servers[task.name] = task


def _remove_task(task: ManagedMCPServerTask) -> None:
    from tools import mcp_tool

    with mcp_tool._lock:
        if mcp_tool._servers.get(task.name) is task:
            mcp_tool._servers.pop(task.name, None)
        mcp_tool._server_connecting.discard(task.name)
        mcp_tool._server_connect_errors.pop(task.name, None)
        mcp_tool._server_trust_levels.pop(task.name, None)
        mcp_tool._tool_read_only_hints.pop(task.name, None)
        mcp_tool._parallel_safe_servers.discard(task.name)


def _start_task(task: ManagedMCPServerTask, config: dict[str, Any]) -> None:
    from tools import mcp_tool

    mcp_tool._ensure_mcp_loop()
    mcp_tool._MAX_INITIAL_CONNECT_RETRIES = _INITIAL_CONNECT_RETRIES
    timeout = float(config.get("connect_timeout", 30)) + 30
    try:
        mcp_tool._run_on_mcp_loop(lambda: task.start(config), timeout=timeout)
    except Exception:
        try:
            mcp_tool._run_on_mcp_loop(lambda: task.shutdown(), timeout=15)
        finally:
            _remove_task(task)
        raise
    finally:
        with mcp_tool._lock:
            mcp_tool._server_connecting.discard(task.name)


def _stop_task(task: ManagedMCPServerTask) -> None:
    from tools import mcp_tool

    try:
        if mcp_tool._mcp_loop is not None and mcp_tool._mcp_loop.is_running():
            mcp_tool._run_on_mcp_loop(lambda: task.shutdown(), timeout=15)
        else:
            task._deregister_tools()
    finally:
        _remove_task(task)


def _is_unresolved(error: Exception) -> bool:
    """Return whether the endpoint's DNS lookup failed, rather than its policy check."""
    return isinstance(error, AgentAPIError) and error.code == "dependency_unavailable"


def _resolution_cooling_down(key: tuple[str, str, str], source: str) -> bool:
    entry = _CUSTOM_STATUS.get(key) or {}
    return (
        bool(entry.get("unresolved"))
        and entry.get("source") == source
        and entry.get("retry_after", 0.0) > time.monotonic()
    )


def _mark_unresolved(key: tuple[str, str, str], source: str) -> None:
    previous = _CUSTOM_STATUS.get(key) or {}
    same = previous.get("unresolved") and previous.get("source") == source
    failures = (int(previous.get("failures", 0)) if same else 0) + 1
    delay = min(_RETRY_BASE_SECONDS * 2 ** (failures - 1), _RETRY_MAX_SECONDS)
    _CUSTOM_STATUS[key] = {
        "status": "unavailable",
        "unresolved": True,
        "source": source,
        "failures": failures,
        "retry_after": time.monotonic() + delay,
    }
    _LOGGER.warning("MCP server %r could not be resolved; retrying in %ds", key[2], int(delay))


def sync_profile_mcp(
    profile: Path,
    generation: str,
    managed_servers: dict[str, dict[str, Any]],
    custom_servers: dict[str, Any] | None = None,
    plugin_servers: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Connect/update this profile generation's MCP servers.

    An invalid catalog server in ``managed_servers`` raises. Profile-defined
    ``custom_servers`` and the ``plugin_servers`` of enabled portable plugins
    are optional: each invalid one is skipped as ``rejected``. An unreachable
    server from any source is skipped as ``unavailable`` with a retry
    cooldown, so lost network access never blocks a turn. Plugin
    servers never get secret placeholders resolved. All sources share one
    desired set because stale tasks in the profile scope are stopped.
    """
    profile = Path(profile)
    profile_identity = _require_generation(profile, generation)
    scope = _profile_scope(profile)
    lock = _profile_lock(scope)
    custom_servers = {} if custom_servers is None else custom_servers
    plugin_servers = {} if plugin_servers is None else plugin_servers
    if not all(
        isinstance(item, dict) for item in (managed_servers, custom_servers, plugin_servers)
    ):
        raise ValueError("Managed MCP server configuration is invalid")

    from tools import mcp_tool

    if not mcp_tool._ensure_mcp_sdk():
        if managed_servers:
            raise RuntimeError("MCP support is unavailable")
        return {"connected": []}

    with lock:
        desired: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = {}
        optional: set[tuple[str, str, str]] = set()
        rejected: set[tuple[str, str, str]] = set()
        sources: dict[tuple[str, str, str], str] = {}
        for logical_name, raw_config in managed_servers.items():
            if not isinstance(logical_name, str) or not logical_name:
                continue
            key = _task_key(scope, generation, logical_name)
            sources[key] = _source_digest(raw_config)
            if _resolution_cooling_down(key, sources[key]):
                rejected.add(key)
                continue
            try:
                resolved = _accepted_config(profile, generation, logical_name, raw_config)
            except Exception as error:
                if _is_unresolved(error):
                    _mark_unresolved(key, sources[key])
                elif is_control_proxy(raw_config):
                    _CUSTOM_STATUS[key] = {"status": "unavailable"}
                else:
                    raise
                rejected.add(key)
                continue
            desired[key] = (_config_digest(resolved), resolved)
            optional.add(key)
        optional_sources = (
            (CUSTOM_PREFIX, custom_servers, True),
            (PLUGIN_PREFIX, plugin_servers, False),
        )
        for prefix, servers, interpolate in optional_sources:
            for name, raw_config in servers.items():
                if not isinstance(name, str) or not name.strip():
                    continue
                if isinstance(raw_config, dict) and not mcp_tool._parse_boolish(
                    raw_config.get("enabled", True), default=True
                ):
                    continue
                logical_name = prefix + name
                key = _task_key(scope, generation, logical_name)
                sources[key] = _source_digest(raw_config)
                if _resolution_cooling_down(key, sources[key]):
                    rejected.add(key)
                    continue
                try:
                    resolved = _accepted_config(
                        profile,
                        generation,
                        logical_name,
                        raw_config,
                        interpolate=interpolate,
                        stdio=prefix == CUSTOM_PREFIX,
                    )
                except Exception as error:
                    rejected.add(key)
                    if _is_unresolved(error):
                        _mark_unresolved(key, sources[key])
                        continue
                    proxied = is_control_proxy(raw_config)
                    _CUSTOM_STATUS[key] = {
                        "status": "needs_sign_in" if proxied else "rejected",
                        "source": sources[key],
                    }
                    _LOGGER.warning("MCP server %r was rejected for native turns", logical_name)
                    continue
                desired[key] = (_config_digest(resolved), resolved)
                optional.add(key)

        with _MANAGER_LOCK:
            existing_items = [
                (key, task) for key, task in _MANAGED_TASKS.items() if key[0] == scope
            ]
            for key, task in existing_items:
                target = desired.get(key)
                # A control-proxied task parked after its run grant was unbound
                # cannot authenticate this run, so rebuild it under the new grant.
                parked_without_grant = (
                    task._control_proxy
                    and task.session is None
                    and getattr(task, "_was_parked", False)
                )
                if target is None or task._config_digest != target[0] or parked_without_grant:
                    _MANAGED_TASKS.pop(key, None)
                    _stop_task(task)
            for key in [key for key in _CUSTOM_STATUS if key[0] == scope]:
                if key not in optional and key not in rejected:
                    _CUSTOM_STATUS.pop(key, None)

            connected = []
            for key, (config_digest, config) in desired.items():
                task = _MANAGED_TASKS.get(key)
                if task is None:
                    previous = _CUSTOM_STATUS.get(key) or {}
                    if (
                        key in optional
                        and previous.get("digest") == config_digest
                        and previous.get("status") != "needs_sign_in"
                        and previous.get("retry_after", 0.0) > time.monotonic()
                    ):
                        continue
                    server_id = _server_id(profile, generation, key[2])
                    task = ManagedMCPServerTask(server_id, scope, generation, key[2])
                    task._config_digest = config_digest
                    task._control_proxy = is_control_proxy(config)
                    task._profile_home = profile
                    _install_stderr_routing()
                    try:
                        _register_task(task)
                        _MANAGED_TASKS[key] = task
                        with profile_context(profile):
                            _start_task(task, config)
                    except Exception as error:
                        _MANAGED_TASKS.pop(key, None)
                        if (
                            key[2] in managed_servers
                            and isinstance(error, AgentAPIError)
                            and not _is_unresolved(error)
                        ):
                            # A catalog endpoint the network policy refuses.
                            raise
                        failures = (
                            int(previous.get("failures", 0))
                            if previous.get("digest") == config_digest
                            else 0
                        ) + 1
                        base = (
                            _STDIO_RETRY_BASE_SECONDS if _is_stdio(config) else _RETRY_BASE_SECONDS
                        )
                        delay = min(base * 2 ** (failures - 1), _RETRY_MAX_SECONDS)
                        raw = managed_servers.get(key[2])
                        proxied = is_control_proxy(raw)
                        _CUSTOM_STATUS[key] = {
                            "status": _status_from_control_error(error)
                            if proxied
                            else "needs_sign_in"
                            if key[2].startswith(PLUGIN_PREFIX) and _is_unauthorized(error)
                            else "unavailable",
                            "digest": config_digest,
                            "failures": failures,
                            "retry_after": time.monotonic() + delay,
                        }
                        _LOGGER.warning(
                            "MCP server %r is unavailable; retrying in %ds",
                            key[2],
                            int(delay),
                        )
                        continue
                    try:
                        _require_generation(profile, generation)
                    except ValueError:
                        _MANAGED_TASKS.pop(key, None)
                        _stop_task(task)
                        raise
                if task.session is not None:
                    connected.append(key[2])
                    if key in optional:
                        status_previous = _CUSTOM_STATUS.get(key) or {}
                        connection_generation = int(getattr(task, "_connection_generation", 0))
                        if connection_generation <= 0:
                            connection_generation = int(status_previous.get("generation", 0)) + 1
                            task._connection_generation = connection_generation
                        _CUSTOM_STATUS[key] = {
                            "status": "connected",
                            "digest": config_digest,
                            "generation": connection_generation,
                        }
            # Remember which saved config each status describes, so a status
            # is never shown for a config that changed after this turn.
            for key, source in sources.items():
                entry = _CUSTOM_STATUS.get(key)
                if entry is not None:
                    entry["source"] = source
        return {"connected": connected}


def _accepted_config(
    profile: Path,
    generation: str,
    logical_name: str,
    raw_config: Any,
    *,
    interpolate: bool = True,
    stdio: bool = False,
) -> dict[str, Any]:
    from tools import mcp_tool

    server_id = _server_id(profile, generation, logical_name)
    resolved = _resolved_config(
        profile,
        raw_config,
        interpolate=interpolate,
        allow_query=logical_name.startswith(PLUGIN_PREFIX),
        stdio=stdio,
    )
    filtered = mcp_tool._filter_suspicious_mcp_servers({server_id: resolved})
    if server_id not in filtered:
        raise ValueError("Managed MCP server configuration was rejected")
    return filtered[server_id]


def _config_digest(config: dict[str, Any]) -> str:
    material = json.dumps(
        config,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _source_digest(raw_config: Any) -> str:
    material = json.dumps(raw_config, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(material.encode()).hexdigest()


def _unsupported_in_chat(config: dict[str, Any]) -> bool:
    """Return whether a server can never pass the native transport rules.

    Mirrors the network-free checks of ``_resolved_config``; private-address
    rejection needs DNS and is reported after a native turn instead.
    """
    oauth = str(config.get("auth") or "").lower() == "oauth"
    if _is_stdio(config):
        # Only profile-defined servers reach here, and those may run stdio.
        return "url" in config or "xnobrain_connection_id" in config or oauth
    if "command" in config or oauth:
        return True
    url = config.get("url")
    if not isinstance(url, str):
        return True
    parsed = urlsplit(url)
    return parsed.scheme != "https" or not parsed.hostname or bool(parsed.query)


def native_mcp_status(profile: Path, servers: dict[str, Any]) -> dict[str, str]:
    """Return how each profile-defined server behaves in native chat turns.

    ``connected``, ``unavailable`` and ``rejected`` come from the last native
    turn for the same saved config. ``pending`` means no native turn has
    loaded this config yet, and ``disabled`` that it is switched off.
    """
    from tools import mcp_tool

    profile = Path(profile)
    generation = str(load_state(profile).get("profile_generation") or "")
    live: dict[str, dict[str, Any]] = {}
    if _GENERATION.fullmatch(generation):
        scope = _profile_scope(profile)
        with _MANAGER_LOCK:
            live = {
                key[2][len(CUSTOM_PREFIX) :]: dict(entry)
                for key, entry in _CUSTOM_STATUS.items()
                if key[0] == scope
                and key[1] == generation
                and (key[2].startswith(CUSTOM_PREFIX) or not key[2].startswith(PLUGIN_PREFIX))
            }
    result = {}
    for name, config in servers.items():
        if not isinstance(config, dict):
            continue
        if not mcp_tool._parse_boolish(config.get("enabled", True), default=True):
            result[name] = "disabled"
        elif missing_env_names(config):
            # It may start, but it cannot do its work without the values.
            result[name] = "needs_configuration"
        elif _unsupported_in_chat(config):
            result[name] = "needs_sign_in" if is_control_proxy(config) else "rejected"
        elif (
            (entry := live.get(name))
            and entry.get("source") == _source_digest(config)
            and entry.get("status") == "needs_sign_in"
        ):
            result[name] = "needs_sign_in"
        elif (entry := live.get(name)) and entry.get("source") == _source_digest(config):
            result[name] = str(entry.get("status") or "pending")
        else:
            result[name] = "pending"
    return result


def profile_custom_mcp_status(profile: Path, generation: str) -> dict[str, str]:
    """Return native-turn status for this profile's own ``mcp_servers``."""
    profile = Path(profile)
    _require_generation(profile, generation)
    scope = _profile_scope(profile)
    with _MANAGER_LOCK:
        return {
            key[2][len(CUSTOM_PREFIX) :]: str(entry.get("status") or "unavailable")
            for key, entry in _CUSTOM_STATUS.items()
            if key[0] == scope and key[1] == generation and key[2].startswith(CUSTOM_PREFIX)
        }


def plugin_mcp_status(profile: Path, engine_names: list[str]) -> dict[str, str]:
    """Return native-turn status for portable plugin MCP servers.

    ``engine_names`` are the engine's ``<namespace>__<server>`` names. A
    server no native turn has loaded yet is ``pending``.
    """
    profile = Path(profile)
    generation = str(load_state(profile).get("profile_generation") or "")
    live: dict[str, str] = {}
    if _GENERATION.fullmatch(generation):
        scope = _profile_scope(profile)
        with _MANAGER_LOCK:
            live = {
                key[2][len(PLUGIN_PREFIX) :]: str(entry.get("status") or "pending")
                for key, entry in _CUSTOM_STATUS.items()
                if key[0] == scope and key[1] == generation and key[2].startswith(PLUGIN_PREFIX)
            }
    return {name: live.get(name, "pending") for name in engine_names}


def disconnect_profile_mcp(
    profile: Path,
    generation: str,
    logical_names: list[str] | None = None,
) -> None:
    """Stop selected managed sessions and restore their scoped registrations."""
    profile = Path(profile)
    _require_generation(profile, generation)
    scope = _profile_scope(profile)
    lock = _profile_lock(scope)
    selected = set(logical_names) if logical_names is not None else None
    with lock, _MANAGER_LOCK:
        for key, task in list(_MANAGED_TASKS.items()):
            if key[0] != scope:
                continue
            if selected is not None and key[2] not in selected:
                continue
            _MANAGED_TASKS.pop(key, None)
            _CUSTOM_STATUS.pop(key, None)
            _stop_task(task)
    if selected is None:
        with _STDERR_LOCK:
            handle = _STDERR_LOGS.pop(profile, None)
        if handle is not None:
            handle.close()


def profile_mcp_status(profile: Path, generation: str) -> dict[str, dict[str, Any]]:
    """Return safe connection metadata for this profile's managed servers."""
    profile = Path(profile)
    _require_generation(profile, generation)
    scope = _profile_scope(profile)
    with _MANAGER_LOCK:
        tasks = {
            key[2]: task
            for key, task in _MANAGED_TASKS.items()
            if key[0] == scope and key[1] == generation
        }
        result = {
            logical_name: {
                "connected": task.session is not None and task._ready.is_set(),
                "status": "connected"
                if task.session is not None and task._ready.is_set()
                else "unavailable",
                "tools_count": len(task._registered_tool_names),
                "generation": int(getattr(task, "_connection_generation", 0)),
            }
            for logical_name, task in tasks.items()
        }
        result.update(
            {
                key[2]: {
                    "connected": False,
                    "status": str(entry.get("status") or "unavailable"),
                    "tools_count": 0,
                    "generation": int(entry.get("generation", 0)),
                }
                for key, entry in _CUSTOM_STATUS.items()
                if key[0] == scope
                and key[1] == generation
                and not key[2].startswith((CUSTOM_PREFIX, PLUGIN_PREFIX))
                and key[2] not in tasks
            }
        )
        return result


def profile_mcp_toolsets(profile: Path, generation: str) -> set[str]:
    """Return active native toolset keys for this profile's managed servers."""
    profile = Path(profile)
    _require_generation(profile, generation)
    scope = _profile_scope(profile)
    with _MANAGER_LOCK:
        return {
            _toolset_key(task.logical_name, task.name)
            for key, task in _MANAGED_TASKS.items()
            if key[0] == scope and key[1] == generation and task._registered_tool_names
        }


def install_tools(agent: Any, profile: Path) -> list[str]:
    """Expose this profile's connected MCP tools to a native agent.

    Native turns never run Hermes MCP discovery, so the profile-scoped
    toolsets of catalog and profile-defined servers are added to the agent
    after construction, like other XNOBrain run tools.
    """
    profile = Path(profile)
    generation = str(load_state(profile).get("profile_generation") or "")
    if not _GENERATION.fullmatch(generation):
        return []
    try:
        toolsets = profile_mcp_toolsets(profile, generation)
    except ValueError:
        return []
    if not toolsets:
        return []

    from model_tools import get_tool_definitions

    with profile_context(profile):
        schemas = get_tool_definitions(
            enabled_toolsets=sorted(toolsets),
            quiet_mode=True,
            skip_tool_search_assembly=True,
        )
    tools = list(getattr(agent, "tools", None) or [])
    existing = {tool.get("function", {}).get("name") for tool in tools}
    added = []
    for schema in schemas:
        name = schema.get("function", {}).get("name")
        if not name or name in existing:
            continue
        tools.append(json.loads(json.dumps(schema)))
        existing.add(name)
        added.append(name)
    agent.tools = tools
    agent.valid_tool_names = set(getattr(agent, "valid_tool_names", None) or set()) | set(added)
    enabled = getattr(agent, "enabled_toolsets", None)
    if enabled is not None:
        agent.enabled_toolsets = sorted(set(enabled) | toolsets)
    return added
