"""Profile-local extension trust records and execution admission checks."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from .hermes_support import AgentAPIError
from .profile_yaml import load_profile_yaml

PLUGIN_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")
REQUIRED_PLUGINS = frozenset({"xnobrain-runtime-updates"})
MANAGED_MCP_KEY = "xnobrain_managed_mcp_servers"
logger = logging.getLogger(__name__)


class _HookMetadataFilter(logging.Filter):
    def filter(self, record):
        # The upstream logger includes shell commands in registration/consent
        # messages. Keep those user-owned bytes out of Runtime logs.
        record.msg = "Shell hook lifecycle event"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        return True


logging.getLogger("agent.shell_hooks").addFilter(_HookMetadataFilter())


def fail(message: str, code: str = "plugin_approval_required", status: int = 409):
    raise AgentAPIError(message, code=code, status=status)


def safe_child(root: Path, *parts: str) -> Path:
    path = root
    if root.is_symlink():
        fail("Unsafe extension storage", "invalid_path")
    for index, part in enumerate(parts):
        if part in {"", ".", ".."} or "/" in part or "\\" in part:
            fail("Invalid extension path", "invalid_path")
        path = path / part
        if path.is_symlink():
            fail("Unsafe extension storage", "invalid_path")
        if index < len(parts) - 1 and path.exists() and not path.is_dir():
            fail("Unsafe extension storage", "invalid_path")
    return path


def state_root(profile: Path) -> Path:
    root = safe_child(profile, ".xnobrain", "extensions")
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        fail("Extension storage is unavailable", "extension_state_invalid", 503)
    return root


def atomic_json(path: Path, payload: Any) -> None:
    if path.is_symlink():
        fail("Unsafe extension storage", "invalid_path")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".extension-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def load_state(profile: Path) -> dict[str, Any]:
    path = safe_child(profile, ".xnobrain", "extensions", "state.json")
    if not path.exists():
        return {"plugins": {}, "hooks": {}, "mcp": {}, "revision": 1}
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict) or any(
            not isinstance(result.get(key, {}), dict) for key in ("plugins", "hooks", "mcp")
        ):
            raise ValueError("invalid state")
        for key in ("plugins", "hooks", "mcp"):
            result.setdefault(key, {})
        result.setdefault("revision", 1)
        return result
    except (ValueError, OSError):
        fail("Extension state is unavailable", "extension_state_invalid", 503)


def save_state(profile: Path, state: dict[str, Any]) -> None:
    atomic_json(state_root(profile) / "state.json", state)


def _lock_root(profile: Path) -> Path:
    """Return the directory that holds this profile's coordination locks.

    Repository writers lock ``DATA_DIR``; Runtime exports it in every packaged
    environment. A bare profile path keeps source tests self-contained.
    """
    configured = os.environ.get("DATA_DIR", "").strip()
    configured_path = Path(configured) if configured else None
    return (
        configured_path
        if configured_path is not None and configured_path.is_dir()
        else profile.parent
    )


def profile_lifecycle_gate(profile: Path):
    """Return the exclusive gate that guards this profile's extension state."""
    from ..repositories.custom_page_locks import lifecycle_gate

    profile = Path(profile)
    return lifecycle_gate(_lock_root(profile), profile.name)


def profile_config_gate(profile: Path):
    """Return the gate for config writes that leave MCP entries unchanged."""
    from ..repositories.custom_page_locks import config_gate

    profile = Path(profile)
    return config_gate(_lock_root(profile), profile.name)


def hook_digest(event: str, command: str, matcher: str | None, timeout: int) -> str:
    payload = json.dumps(
        {"event": event, "command": command, "matcher": matcher, "timeout": timeout},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _config_hook_rows(config: dict[str, Any]) -> list[tuple[str, int, Any, str]]:
    """Return normalised ``(event, index, spec, digest)`` rows for config hooks."""
    from agent import shell_hooks

    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return []
    rows = []
    for event, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            specs = shell_hooks.iter_configured_hooks({"hooks": {event: [entry]}})
            if not specs:
                continue
            spec = specs[0]
            rows.append(
                (
                    event,
                    index,
                    spec,
                    hook_digest(spec.event, spec.command, spec.matcher, spec.timeout),
                )
            )
    return rows


def _adopt_legacy_hooks(
    profile: Path, config: dict[str, Any], state: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Move config-only hooks into managed, disabled state records.

    Hooks written before managed Hooks existed have no state record, so
    execution would fail closed with nothing for the user to approve. Adopt
    them as unapproved and disabled, then remove them from ``config.yaml``.
    """
    known = {
        str((record or {}).get("command_digest") or "")
        for record in (state.get("hooks") or {}).values()
        if isinstance(record, dict)
    }
    rows = _config_hook_rows(config)
    pending = [row for row in rows if row[3] not in known]
    if not pending:
        return config, state
    hooks = state.setdefault("hooks", {})
    adopted = set()
    existing_ids = set(hooks)
    for _event, _index, spec, digest in pending:
        if digest in adopted:
            continue
        hook_id = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
        while hook_id in existing_ids:
            hook_id = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
        existing_ids.add(hook_id)
        hooks[hook_id] = {
            "event": spec.event,
            "command": spec.command,
            "matcher": spec.matcher,
            "timeout": int(spec.timeout),
            "command_digest": digest,
            "enabled": False,
            "approval": {"approved": False, "digest": ""},
            "revision": 1,
        }
        adopted.add(digest)
    adopted_positions = {(row[0], row[1]) for row in rows if row[3] in adopted}
    config_hooks = config.get("hooks")
    if isinstance(config_hooks, dict):
        for event in list(config_hooks):
            entries = config_hooks[event]
            if not isinstance(entries, list):
                continue
            kept = [
                entry
                for index, entry in enumerate(entries)
                if (event, index) not in adopted_positions
            ]
            if kept:
                config_hooks[event] = kept
            else:
                config_hooks.pop(event, None)
        if not config_hooks:
            config.pop("hooks", None)
    state["revision"] = int(state.get("revision", 1)) + 1
    save_state(profile, state)
    from .extension_engine import _write_config

    _write_config(profile, config)
    return config, state


def migrate_legacy_hooks(
    profile: Path,
    config: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Adopt pre-managed config hooks under the extension lifecycle lock."""
    config = read_config(profile) if config is None else config
    state = load_state(profile) if state is None else state
    known = {
        str((record or {}).get("command_digest") or "")
        for record in (state.get("hooks") or {}).values()
        if isinstance(record, dict)
    }
    if not any(row[3] not in known for row in _config_hook_rows(config)):
        return config, state
    from ..repositories.base import StoreError

    try:
        with profile_lifecycle_gate(profile):
            return _adopt_legacy_hooks(profile, read_config(profile), load_state(profile))
    except StoreError:
        # Busy profiles migrate on the next idle validation; this turn stays
        # fail-closed on the config hook below.
        return config, state


# Repository content the plugin loader never imports or reads. It is dropped
# from a cloned artifact so CI files, test fixtures and documentation cannot
# block or bloat the scan of the code that actually runs.
_NON_RUNTIME_DIRS = frozenset(
    {
        ".github",
        ".gitlab",
        ".circleci",
        "tests",
        "test",
        "docs",
        "bench",
        "benchmarks",
        "benchmarking",
    }
)
_NON_RUNTIME_FILES = frozenset(
    {
        "readme",
        "readme.md",
        "readme.rst",
        "readme.txt",
        "changelog.md",
        "changes.md",
        "history.md",
        "contributing.md",
        "code_of_conduct.md",
        "security.md",
        "roadmap.md",
        "agents.md",
        "claude.md",
        "conftest.py",
        "pytest.ini",
        "tox.ini",
        ".pre-commit-config.yaml",
        ".editorconfig",
        ".gitattributes",
    }
)


def prune_plugin_artifact(path: Path) -> list[str]:
    """Remove top-level non-runtime entries from a freshly cloned plugin.

    Symlinks are left in place so ``tree_digest`` still rejects them.
    """
    removed = []
    for item in sorted(path.iterdir()):
        name = item.name.lower()
        if item.is_symlink():
            continue
        if item.is_dir() and name in _NON_RUNTIME_DIRS:
            shutil.rmtree(item)
            removed.append(item.name + "/")
        elif item.is_file() and name in _NON_RUNTIME_FILES:
            item.unlink()
            removed.append(item.name)
    return removed


_CPYTHON_CACHE_FILE = re.compile(
    r"^(?P<module>[^./\\][^/\\]*)\.cpython-[0-9]{2,3}[a-z]?(?:\.opt-[12])?\.pyc$"
)
_BYTECODE_SUFFIXES = frozenset({".pyc", ".pyo"})
_MAX_TREE_NODES = 2000
_MAX_TREE_FILES = 500
_MAX_TREE_BYTES = 8 * 1024 * 1024
_MAX_FILE_BYTES = 1024 * 1024


def _resolve_in_root_link(root: Path, link_path: Path, seen: set[Path] | None = None) -> Path:
    """Resolve a relative symlink target that stays strictly inside ``root``."""
    seen = set() if seen is None else set(seen)
    current = link_path
    while True:
        try:
            info = current.lstat()
        except OSError:
            fail("Plugin symlinks are not supported", "plugin_unsafe")
        if not stat.S_ISLNK(info.st_mode):
            return current
        if current in seen or len(seen) >= 16:
            fail("Plugin symlinks are not supported", "plugin_unsafe")
        seen.add(current)
        try:
            raw_target = os.readlink(current)
        except OSError:
            fail("Plugin symlinks are not supported", "plugin_unsafe")
        if not raw_target or os.path.isabs(raw_target) or "\\" in raw_target:
            fail("Plugin symlinks are not supported", "plugin_unsafe")
        candidate = current.parent
        for part in raw_target.split("/"):
            if part in {"", "."}:
                continue
            if part == "..":
                if candidate == root:
                    fail("Plugin symlinks are not supported", "plugin_unsafe")
                candidate = candidate.parent
                continue
            candidate = candidate / part
            if part.casefold() == ".git":
                fail("Plugin symlinks are not supported", "plugin_unsafe")
            try:
                candidate.relative_to(root)
            except ValueError:
                fail("Plugin symlinks are not supported", "plugin_unsafe")
            if candidate.is_symlink():
                candidate = _resolve_in_root_link(root, candidate, seen)
        current = candidate


def _materialize_symlink_target(
    root: Path,
    source: Path,
    destination: Path,
    active_dirs: set[Path],
    counts: list[int],
) -> None:
    """Copy a validated in-root target into ``destination`` without symlinks."""
    resolved = _resolve_in_root_link(root, source) if source.is_symlink() else source
    try:
        info = resolved.lstat()
    except OSError:
        fail("Plugin symlinks are not supported", "plugin_unsafe")
    counts[0] += 1
    if counts[0] > _MAX_TREE_NODES:
        fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
    if stat.S_ISREG(info.st_mode):
        counts[1] += 1
        counts[2] += info.st_size
        if (
            counts[1] > _MAX_TREE_FILES
            or counts[2] > _MAX_TREE_BYTES
            or info.st_size > _MAX_FILE_BYTES
        ):
            fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(resolved, destination, follow_symlinks=False)
        return
    if not stat.S_ISDIR(info.st_mode):
        fail("Plugin special files are not supported", "plugin_unsafe")
    try:
        destination.relative_to(resolved)
    except ValueError:
        pass
    else:
        fail("Plugin symlinks are not supported", "plugin_unsafe")
    if resolved in active_dirs:
        fail("Plugin symlinks are not supported", "plugin_unsafe")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    next_active = {*active_dirs, resolved}
    for child in sorted(resolved.iterdir(), key=lambda entry: entry.name):
        if child.name.casefold() == ".git":
            continue
        _materialize_symlink_target(root, child, destination / child.name, next_active, counts)


def normalize_plugin_symlinks(path: Path) -> None:
    """Replace safe in-package relative symlinks with regular files or directories.

    Rejects root symlinks, absolute or escaping targets, missing targets,
    cycles, special files, and any expansion that exceeds tree node, file-count,
    or byte limits. The final staged tree contains no symlinks.
    """
    if not path.is_dir() or path.is_symlink():
        fail("Plugin artifact is unavailable", "plugin_not_found", 404)
    counts = [0, 0, 0]
    pending: list[tuple[Path, set[Path]]] = [(path, {path})]
    while pending:
        directory, active_dirs = pending.pop()
        for item in sorted(directory.iterdir(), key=lambda entry: entry.name):
            relative = item.relative_to(path)
            if ".git" in relative.parts:
                continue
            try:
                info = item.lstat()
            except OSError:
                fail("Plugin artifact is unavailable", "plugin_not_found", 404)
            if stat.S_ISLNK(info.st_mode):
                target = _resolve_in_root_link(path, item)
                item.unlink()
                _materialize_symlink_target(path, target, item, active_dirs, counts)
                continue
            counts[0] += 1
            if counts[0] > _MAX_TREE_NODES:
                fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
            if stat.S_ISDIR(info.st_mode):
                pending.append((item, {*active_dirs, item}))
                continue
            if not stat.S_ISREG(info.st_mode):
                fail("Plugin special files are not supported", "plugin_unsafe")
            counts[1] += 1
            counts[2] += info.st_size
            if (
                counts[1] > _MAX_TREE_FILES
                or counts[2] > _MAX_TREE_BYTES
                or info.st_size > _MAX_FILE_BYTES
            ):
                fail("Plugin exceeds scan limits", "plugin_scan_incomplete")


def _source_for_cache_entry(cache: Path, name: str) -> Path | None:
    """Return the regular non-symlink source file behind one cache entry."""
    match = _CPYTHON_CACHE_FILE.fullmatch(name)
    if match is None:
        return None
    source = cache.parent / f"{match.group('module')}.py"
    try:
        info = source.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return source


def _validate_bytecode_cache(cache: Path) -> int:
    """Validate one cache directory and return its entry count."""
    try:
        entries = sorted(cache.iterdir(), key=lambda entry: entry.name)
    except FileNotFoundError:
        return 0
    if len(entries) > _MAX_TREE_NODES:
        fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
    for item in entries:
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            fail("Plugin symlinks are not supported", "plugin_unsafe")
        if not stat.S_ISREG(info.st_mode) or _source_for_cache_entry(cache, item.name) is None:
            fail("Plugin bytecode cache layout is not supported", "plugin_unsafe")
    return len(entries)


def normalize_plugin_bytecode(path: Path) -> None:
    """Drop generated CPython caches so only reviewed plugin source can run.

    Only ``__pycache__`` directories containing source-backed
    ``*.cpython-*.pyc`` files are removed. Symlinks, special files, bare or
    source-less bytecode and any other cache layout fail closed, so arbitrary
    files cannot hide inside ``__pycache__`` and an approved artifact never
    carries executable bytecode. Managed scan, approval, enable, execution,
    backup and recovery boundaries call this before computing a digest; it is
    not applied by every read-only inventory or import.
    """
    if not path.is_dir() or path.is_symlink():
        fail("Plugin artifact is unavailable", "plugin_not_found", 404)
    caches: list[Path] = []
    files = 0
    total = 0
    nodes = 0
    pending = [path]
    while pending:
        directory = pending.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
        except FileNotFoundError:
            continue
        for item in entries:
            nodes += 1
            if nodes > _MAX_TREE_NODES:
                fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
            try:
                info = item.lstat()
            except FileNotFoundError:
                continue
            relative = item.relative_to(path)
            if ".git" in relative.parts:
                continue
            if stat.S_ISLNK(info.st_mode):
                fail("Plugin symlinks are not supported", "plugin_unsafe")
            if stat.S_ISDIR(info.st_mode):
                if item.name == "__pycache__":
                    nodes += _validate_bytecode_cache(item)
                    if nodes > _MAX_TREE_NODES:
                        fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
                    caches.append(item)
                    continue
                pending.append(item)
                continue
            if not stat.S_ISREG(info.st_mode):
                fail("Plugin special files are not supported", "plugin_unsafe")
            files += 1
            total += info.st_size
            if files > 500 or total > 8 * 1024 * 1024 or info.st_size > 1024 * 1024:
                fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
            if item.suffix.lower() in _BYTECODE_SUFFIXES:
                fail("Plugin bytecode cache layout is not supported", "plugin_unsafe")
    for cache in caches:
        try:
            shutil.rmtree(cache)
        except FileNotFoundError:
            continue


def tree_digest(path: Path, *, ignore_bytecode: bool = False) -> str:
    if not path.is_dir() or path.is_symlink():
        fail("Plugin artifact is unavailable", "plugin_not_found", 404)
    digest = hashlib.sha256()
    total = 0
    files = 0
    for item in sorted(path.rglob("*")):
        relative = item.relative_to(path)
        if ".git" in relative.parts or (ignore_bytecode and "__pycache__" in relative.parts):
            continue
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode):
            fail("Plugin symlinks are not supported", "plugin_unsafe")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            fail("Plugin special files are not supported", "plugin_unsafe")
        total += info.st_size
        files += 1
        if files > 500 or total > 8 * 1024 * 1024 or info.st_size > 1024 * 1024:
            fail("Plugin exceeds scan limits", "plugin_scan_incomplete")
        content = item.read_bytes()
        name = relative.as_posix().encode()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(content).to_bytes(8, "big") + content)
    return digest.hexdigest()


def required_plugin_root() -> Path:
    packaged = Path(os.getenv("XNOBRAIN_REQUIRED_PLUGINS_DIR", "/opt/xnobrain/required-plugins"))
    if packaged.is_dir():
        # Native images expose this administrator-owned directory through a
        # compatibility symlink. Profile/plugin paths still reject symlinks.
        return packaged.resolve()
    return Path(__file__).resolve().parents[2] / "runtime" / "required-plugins"


def trusted_required(profile: Path, name: str) -> bool:
    if name not in REQUIRED_PLUGINS:
        return False
    actual = safe_child(profile, "plugins", name)
    expected = safe_child(required_plugin_root(), name)
    if not actual.is_dir() or actual.is_symlink() or not expected.is_dir():
        return False
    # Interpreter caches are generated runtime state. Drop them so Python
    # recompiles from the verified source instead of trusting stale bytecode.
    normalize_plugin_bytecode(actual)
    # The packaged copy is read-only and may carry build-time caches.
    return tree_digest(actual) == tree_digest(expected, ignore_bytecode=True)


def refresh_required_plugin(profile: Path, name: str) -> bool:
    """Install the packaged copy of an image-owned required plugin.

    A profile keeps the copy installed by the image that created it, so an
    image upgrade leaves an older artifact behind. The image owns this plugin,
    so a copy that differs from the packaged artifact is replaced instead of
    being admitted as user code. The replaced tree is kept under the profile's
    extension state, keyed by its digest. Returns whether the profile copy now
    matches the packaged artifact.
    """
    if name not in REQUIRED_PLUGINS:
        return False
    source = safe_child(required_plugin_root(), name)
    if not source.is_dir():
        return False
    plugins = safe_child(profile, "plugins")
    plugins.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = safe_child(profile, "plugins", name)
    expected = tree_digest(source, ignore_bytecode=True)
    current = None
    if destination.is_dir():
        normalize_plugin_bytecode(destination)
        current = tree_digest(destination)
        if current == expected:
            return True
    elif destination.exists():
        fail("Unsafe extension storage", "invalid_path")
    staged = Path(tempfile.mkdtemp(prefix=f".{name}.", dir=plugins))
    try:
        replacement = staged / name
        shutil.copytree(
            source,
            replacement,
            symlinks=False,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        if tree_digest(replacement) != expected:
            fail("Required plugin could not be installed", "required_plugin_invalid", 503)
        try:
            if current is not None:
                backups = safe_child(state_root(profile), "replaced-required-plugins", name)
                backups.mkdir(parents=True, exist_ok=True, mode=0o700)
                backup = backups / current
                if backup.exists():
                    # The same bytes were already preserved by an earlier refresh.
                    shutil.rmtree(destination)
                else:
                    os.replace(destination, backup)
            os.replace(replacement, destination)
        except OSError:
            # A concurrent execution may have installed the same artifact.
            if destination.is_dir() and tree_digest(destination) == expected:
                return True
            fail("Required plugin could not be installed", "required_plugin_invalid", 503)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    logger.info("Refreshed required plugin %s from the packaged artifact", name)
    return True


def read_config(profile: Path) -> dict[str, Any]:
    path = safe_child(profile, "config.yaml")
    try:
        config = load_profile_yaml(path.read_text()) if path.is_file() else {}
    except (OSError, ValueError, yaml.YAMLError):
        fail("Agent configuration is unavailable", "invalid_agent_config", 503)
    if config is None:
        return {}
    if not isinstance(config, dict):
        fail("Agent configuration is invalid", "invalid_agent_config")
    return config


def _write_config_atomic(
    profile: Path,
    config: Mapping[str, Any],
    *,
    mode: int = 0o600,
    normalize_router: bool = True,
) -> dict[str, Any]:
    payload = copy.deepcopy(dict(config))
    if normalize_router:
        from .llm_router_support import normalize_llm_router_config

        normalize_llm_router_config(payload)
    path = safe_child(profile, "config.yaml")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=profile)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            yaml.safe_dump(payload, stream, sort_keys=False, allow_unicode=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(profile, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return payload


def update_config(
    profile: Path,
    mutator: Callable[[dict[str, Any]], Mapping[str, Any] | None],
    *,
    preserve_mcp: bool = True,
    normalize_router: bool = True,
    mode: int = 0o600,
) -> dict[str, Any]:
    """Read-modify-write ``config.yaml`` under the lock its change needs.

    A write that may change MCP entries needs the exclusive lifecycle gate. Any
    other write keeps the stored MCP entries, so it also has to work inside a
    chat turn, which already holds the shared execution lease.
    """
    profile = Path(profile)
    profile.mkdir(parents=True, exist_ok=True)
    gate = profile_config_gate if preserve_mcp else profile_lifecycle_gate
    with gate(profile):
        current = read_config(profile)
        draft = copy.deepcopy(current)
        result = mutator(draft)
        next_config = copy.deepcopy(dict(result)) if result is not None else draft
        if preserve_mcp:
            if "mcp_servers" in current:
                next_config["mcp_servers"] = copy.deepcopy(current["mcp_servers"])
            else:
                next_config.pop("mcp_servers", None)
            if MANAGED_MCP_KEY in current:
                next_config[MANAGED_MCP_KEY] = copy.deepcopy(current[MANAGED_MCP_KEY])
            else:
                next_config.pop(MANAGED_MCP_KEY, None)
        return _write_config_atomic(
            profile,
            next_config,
            mode=mode,
            normalize_router=normalize_router,
        )


def plugin_recovery_pending(profile: Path) -> str | None:
    """Return the pending recovery marker name, or ``None``.

    Reads only the two reviewed recovery markers. It never recovers, publishes,
    or writes them.
    """
    for name in ("publication.json", "mcp-recovery.json"):
        if safe_child(profile, ".xnobrain", "extensions", name).exists():
            return name
    return None


def admit_user_plugin(
    profile: Path,
    name: str,
    *,
    artifact: Path | None = None,
    state: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """PURE admission for one enabled, installed user plugin.

    This is the single policy used by execution and the read-only artifact
    authority. It never calls ``trusted_required`` (which may remove bytecode
    caches), never scans for approval, and never writes state. Expected policy
    failures raise ``AgentAPIError`` with a stable code.
    """
    pending = plugin_recovery_pending(profile)
    if pending is not None:
        fail("Extension recovery is required", "extension_recovery_required", 503)
    if not isinstance(name, str) or not PLUGIN_ID.fullmatch(name):
        fail("Plugin identifier is invalid", "plugin_unsafe")
    artifact = artifact if artifact is not None else safe_child(profile, "plugins", name)
    state = load_state(profile) if state is None else state
    config = read_config(profile) if config is None else config
    plugins = config.get("plugins") or {}
    if not isinstance(plugins, dict):
        fail("Plugin configuration is invalid", "plugin_unsafe")
    enabled = plugins.get("enabled") or []
    raw_disabled = plugins.get("disabled") or []
    if not isinstance(enabled, list) or not isinstance(raw_disabled, list):
        fail("Plugin configuration is invalid", "plugin_unsafe")
    disabled = set(raw_disabled)
    if name not in enabled or name in disabled:
        fail("Plugin is not enabled", "plugin_not_enabled")
    records = state.get("plugins") or {}
    if not isinstance(records, dict):
        fail("Extension state is unavailable", "extension_state_invalid", 503)
    record = records.get(name, {})
    if not isinstance(record, dict):
        fail("Plugin scan is required", "plugin_scan_required")
    scan = record.get("scan") or {}
    approval = record.get("approval") or {}
    if not isinstance(scan, dict) or not isinstance(approval, dict):
        fail("Plugin scan is required", "plugin_scan_required")
    if scan.get("status") != "COMPLETED" or scan.get("verdict") == "dangerous":
        fail(f"Plugin '{name}' must pass a complete scan before execution", "plugin_scan_required")
    current = tree_digest(artifact)
    if current != record.get("artifact_digest") or current != approval.get("artifact_digest"):
        fail(f"Plugin '{name}' changed since review; scan again", "plugin_scan_stale")
    if not approval.get("approved"):
        fail(f"Plugin '{name}' requires explicit approval")
    entries = plugins.get("entries") or {}
    if not isinstance(entries, dict):
        fail("Plugin configuration is invalid", "plugin_unsafe")
    entry = entries.get(name, {})
    if isinstance(entry, dict) and (
        entry.get("allow_tool_override") or "tools.override" in (entry.get("capabilities") or [])
    ):
        fail("Plugin tool overrides are not supported", "plugin_unsafe")
    return {
        "artifact_digest": current,
        "record": record,
        "scan": scan,
        "approval": approval,
        "entry": entry,
    }


def validate_profile_extensions(profile: Path) -> None:
    """Refuse execution of changed/unapproved user plugins before engine loading."""
    # Profile executable artifacts are source-only. Do not create a bytecode
    # execution channel outside the scanned source tree.
    sys.dont_write_bytecode = True
    if plugin_recovery_pending(profile) is not None:
        fail("Extension recovery is required", "extension_recovery_required", 503)
    config = read_config(profile)
    plugins = config.get("plugins") or {}
    if not isinstance(plugins, dict):
        fail("Plugin configuration is invalid", "plugin_unsafe")
    state = load_state(profile)
    config, state = migrate_legacy_hooks(profile, config, state)
    enabled = plugins.get("enabled") or []
    disabled = set(plugins.get("disabled") or [])
    if not isinstance(enabled, list):
        fail("Plugin configuration is invalid", "plugin_unsafe")
    for name in enabled:
        if not isinstance(name, str) or not PLUGIN_ID.fullmatch(name):
            fail("Plugin identifier is invalid", "plugin_unsafe")
        if name in disabled:
            continue
        artifact = safe_child(profile, "plugins", name)
        if not artifact.exists():
            # Image-owned bundled plugins are trusted like the engine itself.
            spec = importlib.util.find_spec("hermes_cli")
            bundled = (
                Path(next(iter(spec.submodule_search_locations))).parent / "plugins"
                if spec and spec.submodule_search_locations
                else None
            )
            if bundled and (bundled / name / "plugin.yaml").is_file():
                continue
            # A missing image-owned required plugin has no code to run; the
            # profile repair step installs it. User plugins still fail closed.
            if name in REQUIRED_PLUGINS:
                continue
            fail("Enabled plugin artifact is unavailable", "plugin_not_found")
        normalize_plugin_bytecode(artifact)
        # An image upgrade leaves the previous image's copy in the profile;
        # replace it with the packaged artifact instead of scanning it as user code.
        if trusted_required(profile, name) or refresh_required_plugin(profile, name):
            continue
        admit_user_plugin(profile, name, artifact=artifact, state=state, config=config)
    # Only approved managed shell hooks are written into config. Guard them
    # again when generic config editing/restoration may have changed the bytes.
    for record in state["hooks"].values():
        if not record.get("enabled"):
            continue
        approval = record.get("approval") or {}
        if not approval.get("approved") or approval.get("digest") != record.get("command_digest"):
            fail("Shell hook requires approval", "hook_approval_required")
    if config.get("hooks"):
        from agent import shell_hooks
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        token = set_hermes_home_override(str(profile))
        try:
            for spec in shell_hooks.iter_configured_hooks(config):
                if not shell_hooks.allowlist_entry_for(spec.event, spec.command):
                    fail("Shell hook requires explicit approval", "hook_approval_required")
        finally:
            reset_hermes_home_override(token)
