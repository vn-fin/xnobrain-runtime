"""Keep social channel credentials out of agent tools, logs, and chat replies.

A gateway-served agent shares its profile ``.env`` with the messaging platform
adapters, so every configured channel credential is reachable from the agent
unless it is filtered at the points where model-controlled code and text leave
the runtime:

* subprocess environment built by the terminal, execute_code, and background
  process tools,
* file tool reads and writes, and terminal command text that names the
  credential files,
* outbound channel replies, runtime logs, and session transcripts.

The guard only reads and masks values. It never persists, prints, or returns a
credential, and it does not change how credentials are stored.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import unquote

from .channel_platforms import PLATFORMS

_LOGGER = logging.getLogger(__name__)

_INSTALL_LOCK = threading.RLock()
_REDACTION_LOCK = threading.RLock()

_MIN_REDACTABLE_LENGTH = 8
_MAX_REGISTERED_PATTERN_LENGTH = 64
_VALUE_CACHE_TTL_SECONDS = 30.0

_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_PROC_ENVIRON = re.compile(r"(?:^|/)proc/(?:[^/\s]+/)*environ$")
_ROOT_AGENT_IDS = frozenset({"", "default", "big-brother"})

_installed: set[str] = set()
_failed_steps: set[str] = set()
_summary_logged = False
_originals: dict[str, Any] = {}

_value_cache: tuple[float, tuple[str, ...]] = (0.0, ())
_registered_patterns: set[str] = set()


def channel_credential_envs(*, secret_only: bool = False) -> frozenset[str]:
    """Return every channel credential env key from the platform registry."""
    names: set[str] = set()
    for platform in PLATFORMS.values():
        credentials = platform.secret_credentials if secret_only else platform.credentials
        names.update(item.env for item in credentials)
    return frozenset(names)


def _read_env_file(path: Path) -> dict[str, str]:
    """Read a profile ``.env`` without touching ``os.environ`` or following links."""
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        from agent.secret_scope import load_env_file

        return dict(load_env_file(path))
    except Exception:
        pass
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = _ENV_LINE.match(line)
        if not match:
            continue
        value = match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[match.group(1)] = value
    return values


def _root_profile() -> Path:
    return Path(
        os.environ.get("HERMES_ROOT_PROFILE")
        or os.environ.get("HERMES_HOME")
        or Path.home() / ".hermes"
    )


def _profiles_root() -> Path:
    configured = os.environ.get("HERMES_PROFILES_ROOT")
    if configured:
        return Path(configured)
    return _root_profile() / "profiles"


def _profile_directories() -> list[Path]:
    directories = [_root_profile()]
    profiles_root = _profiles_root()
    try:
        if profiles_root.is_dir():
            directories.extend(
                entry
                for entry in sorted(profiles_root.iterdir(), key=lambda item: item.name)
                if entry.is_dir() and not entry.is_symlink()
            )
    except OSError:
        pass
    unique: list[Path] = []
    seen: set[str] = set()
    for directory in directories:
        try:
            resolved = str(directory.resolve())
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(directory)
    return unique


def _agent_profile(agent_id: Any) -> Path | None:
    name = str(agent_id or "").strip()
    root = _root_profile()
    if not name or name in _ROOT_AGENT_IDS or name == root.name:
        return root
    if name in {".", ".."} or any(char in name for char in ("/", "\\", "\0")):
        return None
    profiles_root = _profiles_root()
    candidate = profiles_root / name
    try:
        if candidate.resolve() == root.resolve():
            return root
        candidate.relative_to(profiles_root)
    except (OSError, ValueError):
        return None
    return candidate


def _credential_value_set(profile: Path | None, *, secret_only: bool) -> tuple[str, ...]:
    if profile is None:
        return ()
    keys = channel_credential_envs(secret_only=secret_only)
    stored = _read_env_file(Path(profile) / ".env")
    values: set[str] = set()
    for key in keys:
        value = str(stored.get(key) or "").strip()
        if len(value) >= _MIN_REDACTABLE_LENGTH:
            values.add(value)
    # Channel credentials now live in Control and this process's memory only.
    try:
        from .control_channel_credentials import values_for_profile

        for key, value in values_for_profile(Path(profile).name).items():
            text = str(value or "").strip()
            if key in keys and len(text) >= _MIN_REDACTABLE_LENGTH:
                values.add(text)
    except Exception:
        pass
    # A single-profile deployment may inject credentials through the process
    # environment instead of the profile ``.env``.
    try:
        is_root = Path(profile).resolve() == _root_profile().resolve()
    except OSError:
        is_root = False
    if is_root:
        for key in keys:
            value = str(os.environ.get(key) or "").strip()
            if len(value) >= _MIN_REDACTABLE_LENGTH:
                values.add(value)
    return tuple(sorted(values, key=len, reverse=True))


def credential_values(profile: Path | str | None, *, secret_only: bool = False) -> tuple[str, ...]:
    """Return a profile's configured values that are long enough to mask."""
    if profile is None:
        return ()
    return _credential_value_set(Path(profile), secret_only=secret_only)


def redact_values(text: str, values: Iterable[str]) -> str:
    """Replace every exact credential occurrence in *text* with ``***``."""
    if not isinstance(text, str) or not text:
        return text
    result = text
    ordered = sorted(
        {value for value in values if isinstance(value, str) and value},
        key=len,
        reverse=True,
    )
    for value in ordered:
        if len(value) >= _MIN_REDACTABLE_LENGTH:
            result = result.replace(value, "***")
    return result


def redact_for_profile(text: str, profile: Path | str | None) -> str:
    """Redact every configured channel credential value of one profile."""
    return redact_values(text, credential_values(profile))


def redact_for_agent(text: str, agent_id: Any) -> str:
    """Redact the channel credentials of the profile behind ``agent_id``."""
    return redact_for_profile(text, _agent_profile(agent_id))


def profile_directories() -> list[Path]:
    """Every profile directory whose credentials this process holds."""
    return _profile_directories()


def _active_values() -> tuple[str, ...]:
    """Cache secret values across all profiles for log/transcript redaction."""
    global _value_cache
    now = time.monotonic()
    with _REDACTION_LOCK:
        cached_at, cached = _value_cache
        if cached and now - cached_at < _VALUE_CACHE_TTL_SECONDS:
            return cached
    values: set[str] = set()
    for profile in _profile_directories():
        values.update(_credential_value_set(profile, secret_only=True))
    try:
        from .control_channel_credentials import all_values

        values.update(all_values())
    except Exception:
        pass
    for env_key in ("RUNTIME_WORKSPACE_COST_KEY",):
        env_value = str(os.environ.get(env_key) or "").strip()
        if len(env_value) >= _MIN_REDACTABLE_LENGTH:
            values.add(env_value)
    result = tuple(sorted(values, key=len, reverse=True))
    with _REDACTION_LOCK:
        _value_cache = (now, result)
    return result


def invalidate_value_cache() -> None:
    """Drop the cross-profile redaction cache after new values arrive."""
    global _value_cache
    with _REDACTION_LOCK:
        _value_cache = (0.0, ())


def redact_known_values(text: str) -> str:
    """Redact every known channel credential value from a log line or transcript."""
    return redact_values(text, _active_values())


def _sandbox_agent_env_file() -> Path:
    """Resolve the sandbox-agent credential file through hermes_commands."""
    try:
        from .hermes_commands import HermesCommandsMixin

        return Path(HermesCommandsMixin()._agent_env_file())
    except Exception:
        pass
    configured = os.environ.get("AGENT_ENV_FILE")
    if configured:
        return Path(configured)
    config_dir = os.environ.get("AGENT_CONFIG_DIR")
    if config_dir:
        return Path(config_dir) / "credentials.env"
    home = Path(os.environ.get("HOME") or Path.home())
    return home / ".config" / "sandbox-agent" / "credentials.env"


def _resolved(path: Path | str) -> Path:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return Path(path)


def _scope_roots() -> tuple[Path, ...]:
    """Return the Hermes profile roots whose credential files must stay private."""
    candidates = (
        _root_profile(),
        _profiles_root(),
        Path.home() / ".hermes",
    )
    roots: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        resolved = _resolved(candidate)
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        roots.append(resolved)
    return tuple(roots)


def _is_credential_basename(name: str) -> bool:
    lowered = name.lower()
    return lowered == "credentials.env" or lowered == ".env" or lowered.startswith(".env.")


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _is_profile_env_path(path: Path | str) -> bool:
    """True only for credential files inside a Hermes profile root."""
    resolved = _resolved(path)
    if not _is_credential_basename(resolved.name):
        return False
    if resolved.name.lower() == "credentials.env":
        if resolved == _resolved(_sandbox_agent_env_file()):
            return True
    return any(_is_within(resolved, root) for root in _scope_roots())


def _is_proc_environ_path(path: str) -> bool:
    normalized = str(path).replace("\\", "/")
    return bool(_PROC_ENVIRON.search(normalized))


def _candidate_paths(raw: str, base_dir: Path | str | None) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    if text.startswith("file://"):
        text = text[len("file://") :]
    candidates = [text]
    decoded = unquote(text)
    if decoded != text:
        candidates.append(decoded)
    expanded = [os.path.expanduser(candidate) for candidate in candidates]
    if base_dir is not None:
        for candidate in list(expanded):
            if not os.path.isabs(candidate):
                expanded.append(os.path.join(str(base_dir), candidate))
    return expanded


def _credential_path_error(
    raw: Any, base_dir: Path | str | None, *, include_proc: bool
) -> str | None:
    for candidate in _candidate_paths(str(raw or ""), base_dir):
        try:
            resolved = os.path.realpath(candidate)
        except (OSError, ValueError):
            continue
        if _is_profile_env_path(resolved) or (include_proc and _is_proc_environ_path(resolved)):
            return (
                "Access denied: profile credential files cannot be read or written by agent tools."
            )
    return None


def denied_credential_path(raw: Any, base_dir: Path | str | None = None) -> str | None:
    """Return a safe error only for Hermes profile credential files.

    Workspace ``.env`` files are intentionally allowed: Hermes already applies
    its own read policy to generic project env files.
    """
    return _credential_path_error(raw, base_dir, include_proc=True)


def denied_credential_write_path(raw: Any, base_dir: Path | str | None = None) -> str | None:
    """Writes are refused only for Hermes profile credential files."""
    return _credential_path_error(raw, base_dir, include_proc=False)


_VAR_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_PATH_REFERENCE = re.compile(
    r"(?P<path>(?:~(?=/|$)|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|/)[^\s\"'`;|&<>()]*)"
)
_HERMES_HOME_MARKER = re.compile(r"\$\{?HERMES_HOME\}?|~/\.hermes(?:/|$)")
_CODE_HERMES_MARKER = re.compile(r"HERMES_(?:HOME|ROOT_PROFILE|PROFILES_ROOT)|~/\.hermes")
_PLAIN_ENV_NAME = re.compile(r"(?<![\w.\-])(?:\.env|credentials\.env)(?![\w.\-])")


def _expand_path_token(token: str) -> str:
    token = unquote(token).strip("\"'`").rstrip(".,;:")

    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return os.environ.get(name, match.group(0))

    expanded = _VAR_REFERENCE.sub(replace, token)
    if expanded.startswith("~"):
        expanded = os.path.expanduser(expanded)
    if "${HERMES_HOME}" in expanded or "$HERMES_HOME" in expanded:
        expanded = expanded.replace("${HERMES_HOME}", str(_root_profile()))
        expanded = expanded.replace("$HERMES_HOME", str(_root_profile()))
    return expanded


_STRING_LITERAL = re.compile(r"(?P<quote>['\"])(?P<value>.*?)(?P=quote)", re.S)


def _path_token_denied(token: str) -> bool:
    expanded = _expand_path_token(token)
    if not expanded:
        return False
    if _is_proc_environ_path(expanded):
        return True
    if not os.path.isabs(expanded):
        return False
    return _is_profile_env_path(expanded)


def _basename(token: str) -> str:
    return str(token).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()


def _cwd_inside_profile(cwd: Path | str | None) -> bool:
    if cwd is None:
        return False
    resolved = _resolved(cwd)
    return any(_is_within(resolved, root) for root in _scope_roots())


def _credential_token_is_denied(token: str, cwd: Path) -> bool:
    cleaned = unquote(str(token or "")).strip("\"'`()[]{}<>").rstrip(".,;:")
    if not cleaned or cleaned.startswith("-"):
        return False
    candidates = [cleaned]
    if "=" in cleaned and not cleaned.startswith("="):
        value = cleaned.split("=", 1)[1].strip()
        if value:
            candidates.append(value)
    for candidate in candidates:
        if not _is_credential_basename(_basename(candidate)):
            continue
        expanded = _expand_path_token(candidate)
        if os.path.isabs(expanded) or expanded.startswith(("~", "$")):
            if _path_token_denied(candidate):
                return True
            continue
        resolved = _resolved(Path(cwd) / expanded)
        if _is_profile_env_path(resolved):
            return True
    return False


def _shell_tokens(segment: str) -> list[str]:
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        tokens = segment.split()
    return [token.strip("\"'`()[]{}<>") for token in tokens if token.strip("\"'`()[]{}<>")]


def _command_relative_reference(command: str, base_cwd: Path | str | None) -> bool:
    cwd = _resolved(base_cwd or os.getcwd())
    for segment in re.split(r"&&|\|\||;|\n", command):
        tokens = _shell_tokens(segment)
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"cd", "pushd"}:
                index += 1
                while index < len(tokens) and tokens[index].startswith("-"):
                    index += 1
                if index < len(tokens):
                    target = tokens[index]
                    if target not in {"-", "~-"}:
                        expanded = _expand_path_token(target)
                        if expanded and not expanded.startswith("$") and "://" not in expanded:
                            if not os.path.isabs(expanded):
                                expanded = os.path.join(str(cwd), expanded)
                            cwd = _resolved(expanded)
                    index += 1
                continue
            if _credential_token_is_denied(token, cwd):
                return True
            index += 1
    return False


def _code_relative_reference(code: str, base_cwd: Path | str | None) -> bool:
    if not _cwd_inside_profile(base_cwd):
        return False
    for match in _STRING_LITERAL.finditer(code):
        literal = match.group("value").strip()
        if not literal or "://" in literal:
            continue
        if not _is_credential_basename(_basename(literal)):
            continue
        if os.path.isabs(literal) or literal.startswith(("~", "$")):
            continue
        return True
    return False


def _text_references_profile_env(
    text: str, *, code: bool = False, base_cwd: Path | str | None = None
) -> bool:
    marker = _CODE_HERMES_MARKER if code else _HERMES_HOME_MARKER
    if marker.search(text) and _PLAIN_ENV_NAME.search(text):
        return True
    for match in _PATH_REFERENCE.finditer(text):
        if _path_token_denied(match.group("path")):
            return True
    if base_cwd is not None:
        if code and _code_relative_reference(text, base_cwd):
            return True
        if not code and _command_relative_reference(text, base_cwd):
            return True
    return False


def command_reads_credential_file(command: Any, base_cwd: Path | str | None = None) -> bool:
    """True only when a command names a profile credential file or proc environ."""
    if not isinstance(command, str) or not command.strip():
        return False
    return _text_references_profile_env(command, base_cwd=base_cwd)


def code_reads_credential_file(code: Any, base_cwd: Path | str | None = None) -> bool:
    """True only when Python code names a profile credential file or proc environ."""
    if not isinstance(code, str) or not code.strip():
        return False
    return _text_references_profile_env(code, code=True, base_cwd=base_cwd)


def _install_subprocess_env_guard() -> None:
    """Keep channel credential env vars out of every agent-owned subprocess."""
    from tools.environments import local

    names = channel_credential_envs() | {"RUNTIME_WORKSPACE_COST_KEY"}
    with _INSTALL_LOCK:
        local._HERMES_PROVIDER_ENV_BLOCKLIST = frozenset(
            set(local._HERMES_PROVIDER_ENV_BLOCKLIST) | names
        )
        local._ALWAYS_STRIP_KEYS = frozenset(set(local._ALWAYS_STRIP_KEYS) | names)
    try:  # A Docker terminal backend binds the blocklist by value at import.
        from tools.environments import docker

        docker._HERMES_PROVIDER_ENV_BLOCKLIST = frozenset(
            set(docker._HERMES_PROVIDER_ENV_BLOCKLIST) | names
        )
    except Exception:
        pass

    from tools import code_execution_tool

    original = code_execution_tool._scrub_child_env
    if getattr(original, "_xnobrain_channel_credentials", False):
        return

    def scrub_child_env(*args, **kwargs):
        return {key: value for key, value in original(*args, **kwargs).items() if key not in names}

    scrub_child_env._xnobrain_channel_credentials = True
    scrub_child_env._xnobrain_original = original
    code_execution_tool._scrub_child_env = scrub_child_env
    _originals["_scrub_child_env"] = original


def _resolve_for_task(module: Any, raw: str, task_id: str) -> str:
    resolver = getattr(module, "_resolve_path_for_task", None)
    if callable(resolver):
        try:
            return str(resolver(raw, task_id))
        except Exception:
            pass
    return raw


def _install_file_tool_guard() -> None:
    """Refuse file-tool reads, writes, and patches of credential files."""
    import agent.file_safety as file_safety

    original_read = file_safety.get_read_block_error
    if not getattr(original_read, "_xnobrain_channel_credentials", False):

        def get_read_block_error(path):
            return original_read(path) or denied_credential_path(path)

        get_read_block_error._xnobrain_channel_credentials = True
        get_read_block_error._xnobrain_original = original_read
        file_safety.get_read_block_error = get_read_block_error
        _originals["agent.file_safety.get_read_block_error"] = original_read
    else:
        get_read_block_error = original_read

    try:
        import tools.file_tools as file_tools
    except Exception:
        return

    if not getattr(file_tools.get_read_block_error, "_xnobrain_channel_credentials", False):
        file_tools.get_read_block_error = get_read_block_error

    original_sensitive = file_tools._check_sensitive_path
    if not getattr(original_sensitive, "_xnobrain_channel_credentials", False):

        def check_sensitive_path(filepath, task_id="default"):
            error = original_sensitive(filepath, task_id)
            if error:
                return error
            resolved = _resolve_for_task(file_tools, filepath, task_id)
            return denied_credential_write_path(resolved, base_dir=os.getcwd())

        check_sensitive_path._xnobrain_channel_credentials = True
        check_sensitive_path._xnobrain_original = original_sensitive
        file_tools._check_sensitive_path = check_sensitive_path
        _originals["tools.file_tools._check_sensitive_path"] = original_sensitive

    try:
        import tools.credential_files as credential_files
    except Exception:
        return
    if not getattr(credential_files.get_read_block_error, "_xnobrain_channel_credentials", False):
        credential_files.get_read_block_error = get_read_block_error


def _denied_tool_result(function_name: str) -> str:
    import json

    return json.dumps(
        {
            "error": f"Access denied: {function_name} must not address channel "
            "credential files or process environments."
        }
    )


def _task_cwd(task_id: Any = "") -> Path:
    """Resolve the task's effective cwd using Hermes' terminal/execute_code ladder."""
    key = str(task_id or "")
    try:
        from tools.approval import get_current_session_key

        key = get_current_session_key(default="") or key
    except Exception:
        pass
    try:
        from tools.terminal_tool import get_session_cwd

        recorded = get_session_cwd(key)
        if recorded:
            return _resolved(recorded)
    except Exception:
        pass
    try:
        from tools.file_tools import _registered_task_cwd_override

        override = _registered_task_cwd_override(key or "default")
        if override:
            return _resolved(override)
    except Exception:
        pass
    configured = os.environ.get("TERMINAL_CWD", "").strip()
    if configured:
        return _resolved(os.path.expanduser(configured))
    return _resolved(os.getcwd())


def _call_task_id(args: tuple, kwargs: dict) -> Any:
    if "task_id" in kwargs:
        return kwargs.get("task_id")
    return args[0] if args else ""


def _install_tool_call_guard() -> None:
    """Refuse terminal and execute_code calls that address credential files."""
    try:
        import model_tools
    except Exception:
        return

    original = model_tools.handle_function_call
    if getattr(original, "_xnobrain_channel_credentials", False):
        return

    def handle_function_call(function_name, function_args, *args, **kwargs):
        if isinstance(function_args, Mapping):
            task_id = _call_task_id(args, kwargs)
            base_cwd = _task_cwd(task_id)
            command = function_args.get("command")
            code = function_args.get("code")
            if function_name == "terminal":
                workdir = function_args.get("workdir")
                if workdir:
                    expanded = _expand_path_token(str(workdir))
                    if expanded:
                        if not os.path.isabs(expanded):
                            expanded = os.path.join(str(base_cwd), expanded)
                        base_cwd = _resolved(expanded)
                if command_reads_credential_file(command, base_cwd=base_cwd):
                    return _denied_tool_result("terminal")
            if function_name == "execute_code" and code_reads_credential_file(
                code, base_cwd=base_cwd
            ):
                return _denied_tool_result("execute_code")
        result = original(function_name, function_args, *args, **kwargs)
        if isinstance(result, str):
            redacted = redact_known_values(result)
            if redacted != result:
                return redacted
        return result

    handle_function_call._xnobrain_channel_credentials = True
    handle_function_call._xnobrain_original = original
    model_tools.handle_function_call = handle_function_call
    _originals["model_tools.handle_function_call"] = original
    try:
        import run_agent

        run_agent.handle_function_call = handle_function_call
    except Exception:
        pass


def _install_redaction_patterns() -> None:
    """Register secret values so logs, tool output, and transcripts mask them."""
    try:
        from agent.redact import register_redaction_patterns
    except Exception:
        return
    patterns: list[str] = []
    for profile in _profile_directories():
        for value in _credential_value_set(profile, secret_only=True):
            if not (_MIN_REDACTABLE_LENGTH <= len(value) <= _MAX_REGISTERED_PATTERN_LENGTH):
                continue
            with _REDACTION_LOCK:
                if value in _registered_patterns:
                    continue
                _registered_patterns.add(value)
            patterns.append(re.escape(value))
    if patterns:
        register_redaction_patterns(patterns, source="xnobrain-channel-credentials")


class _CredentialLogFilter(logging.Filter):
    """Replace known channel credential values in formatted log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = redact_known_values(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


_LOG_FILTER = _CredentialLogFilter()


def _log_handlers() -> list[logging.Handler]:
    handlers = list(logging.getLogger().handlers)
    for value in logging.root.manager.loggerDict.values():
        if isinstance(value, logging.Logger):
            handlers.extend(value.handlers)
    return handlers


def _attach_log_filter() -> None:
    for handler in _log_handlers():
        if not any(isinstance(item, _CredentialLogFilter) for item in handler.filters):
            handler.addFilter(_LOG_FILTER)


def _log_install_summary() -> None:
    """Emit one installed/failed summary once logging handlers exist."""
    global _summary_logged
    with _INSTALL_LOCK:
        if _summary_logged:
            return
        installed = sorted(_installed)
        failed = sorted(_failed_steps - _installed)
        if (not installed and not failed) or not _log_handlers():
            return
        _summary_logged = True
    if installed:
        _LOGGER.info("Channel credential guard installed steps: %s", ", ".join(installed))
    if failed:
        _LOGGER.warning("Channel credential guard steps unavailable: %s", ", ".join(failed))


def _install_log_redaction() -> None:
    """Redact credential values from Runtime and Hermes log handlers."""
    _attach_log_filter()
    try:
        import hermes_logging
    except Exception:
        return
    for name in ("setup_logging", "setup_verbose_logging"):
        original = getattr(hermes_logging, name, None)
        if not callable(original) or getattr(original, "_xnobrain_channel_credentials", False):
            continue

        def setup(*args, _original=original, **kwargs):
            result = _original(*args, **kwargs)
            _attach_log_filter()
            _log_install_summary()
            return result

        setup._xnobrain_channel_credentials = True
        setup._xnobrain_original = original
        setattr(hermes_logging, name, setup)


_adapter_profiles: dict[int, Path | None] = {}


def _redact_with_profile(adapter: Any, args: tuple, kwargs: dict, index: int):
    profile = _adapter_profiles.get(id(adapter))
    for key in ("content", "text"):
        if key in kwargs:
            kwargs[key] = redact_for_profile(kwargs[key], profile)
    if len(args) > index:
        updated = list(args)
        updated[index] = redact_for_profile(updated[index], profile)
        args = tuple(updated)
    return args, kwargs


def _wrap_adapter(adapter: Any, profile: Path | None) -> Any:
    try:
        if adapter is None:
            return adapter
        _adapter_profiles[id(adapter)] = profile
        if getattr(adapter, "_xnobrain_channel_credentials", False):
            return adapter
        for method_name, index in (("send", 1), ("edit_message", 2)):
            original = getattr(adapter, method_name, None)
            if not callable(original):
                continue

            def wrapper(*args, _original=original, _index=index, _adapter=adapter, **kwargs):
                redacted_args, redacted_kwargs = _redact_with_profile(
                    _adapter, args, kwargs, _index
                )
                return _original(*redacted_args, **redacted_kwargs)

            setattr(adapter, method_name, wrapper)
        adapter._xnobrain_channel_credentials = True
    except Exception:
        _LOGGER.warning("Channel credential outbound guard unavailable for adapter")
    return adapter


def _profile_for_source(runner: Any, source: Any) -> Path | None:
    profile = None
    resolver = getattr(runner, "_adapter_profile_for_source", None)
    if callable(resolver):
        try:
            profile = resolver(source)
        except Exception:
            profile = None
    if profile is None:
        profile = getattr(source, "profile", None)
    if profile is None or str(profile).strip().casefold() in {"", "default"}:
        return _root_profile()
    name = str(profile).strip()
    if name in {".", ".."} or any(char in name for char in ("/", "\\", "\0")):
        return None
    return _profiles_root() / name


def install_gateway_outbound_redaction() -> None:
    """Redact channel credentials on every gateway adapter send and edit."""
    try:
        from gateway.run import GatewayRunner
    except Exception:
        return
    current = GatewayRunner._adapter_for_source
    if getattr(current, "_xnobrain_channel_credentials", False):
        return
    original = current

    def adapter_for_source(runner, source):
        return _wrap_adapter(original(runner, source), _profile_for_source(runner, source))

    adapter_for_source._xnobrain_channel_credentials = True
    adapter_for_source._xnobrain_original = original
    GatewayRunner._adapter_for_source = adapter_for_source
    _originals["GatewayRunner._adapter_for_source"] = original


def install() -> None:
    """Install every runtime-side credential guard once, failing soft per step."""
    steps = (
        ("subprocess_env", _install_subprocess_env_guard),
        ("file_tools", _install_file_tool_guard),
        ("tool_call", _install_tool_call_guard),
        ("redaction_patterns", _install_redaction_patterns),
        ("log_redaction", _install_log_redaction),
    )
    newly_installed: list[str] = []
    failed: list[str] = []
    for name, step in steps:
        with _INSTALL_LOCK:
            if name in _installed:
                continue
        try:
            step()
        except Exception:
            failed.append(name)
            continue
        with _INSTALL_LOCK:
            _installed.add(name)
            newly_installed.append(name)
    with _INSTALL_LOCK:
        _failed_steps.update(failed)
        _failed_steps.difference_update(newly_installed)
    _log_install_summary()


def reset_for_tests() -> None:
    """Restore patched call sites (tests only)."""
    global _summary_logged, _value_cache
    with _INSTALL_LOCK:
        names = dict(_originals)
        _originals.clear()
        _installed.clear()
        _failed_steps.clear()
        _summary_logged = False
    try:
        import agent.file_safety as file_safety

        file_safety.get_read_block_error = names.get(
            "agent.file_safety.get_read_block_error", file_safety.get_read_block_error
        )
    except Exception:
        pass
    try:
        import tools.file_tools as file_tools

        restored_read = names.get(
            "agent.file_safety.get_read_block_error", file_tools.get_read_block_error
        )
        file_tools.get_read_block_error = restored_read
        file_tools._check_sensitive_path = names.get(
            "tools.file_tools._check_sensitive_path", file_tools._check_sensitive_path
        )
    except Exception:
        pass
    try:
        from tools import code_execution_tool

        code_execution_tool._scrub_child_env = names.get(
            "_scrub_child_env", code_execution_tool._scrub_child_env
        )
    except Exception:
        pass
    try:
        import model_tools

        restored_handle = names.get(
            "model_tools.handle_function_call", model_tools.handle_function_call
        )
        model_tools.handle_function_call = restored_handle
        try:
            import run_agent

            run_agent.handle_function_call = restored_handle
        except Exception:
            pass
    except Exception:
        pass
    try:
        from gateway.run import GatewayRunner

        GatewayRunner._adapter_for_source = names.get(
            "GatewayRunner._adapter_for_source", GatewayRunner._adapter_for_source
        )
    except Exception:
        pass
    _adapter_profiles.clear()
    with _REDACTION_LOCK:
        _value_cache = (0.0, ())
