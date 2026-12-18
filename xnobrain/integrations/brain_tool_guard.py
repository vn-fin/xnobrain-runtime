"""Keep Brain's generic file and shell tools away from skills and MCP configuration.

Brain changes skills, MCP servers and its own configuration only through the
approval-gated `xnobrain_capability` tool. This module wraps the file write,
patch, terminal and execute_code tools of the Brain profile so they refuse to
touch the protected paths. The file checks resolve real paths and are strict.
The shell and code checks inspect command text, so they are a best-effort
barrier: they stop the ordinary routes (named paths, `cd` plus relative paths,
`$HERMES_HOME`, globs, `hermes config|skills|mcp` subcommands) but cannot
prove what an arbitrary program will do.
"""

import fnmatch
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .credential_guard import (
    _STRING_LITERAL,
    _expand_path_token,
    _resolved,
    _root_profile,
    _shell_tokens,
    _task_cwd,
)

MESSAGE = (
    "Not allowed: Brain's skills, agent configuration and MCP servers cannot be changed "
    "with file, terminal or code tools. Use the xnobrain_capability tool instead; it "
    "shows the user a one-time approval card for each change."
)
GUARDED_TOOLS = ("write_file", "patch", "terminal", "execute_code")
_PROTECTED = ("skills", "config.yaml", "config.yml", "mcp.json", ".xnobrain")
_HOME_REFERENCE = re.compile(r"\$\{?HERMES_HOME\}?")
_HOME_MARKER = re.compile(r"HERMES_HOME|~/\.hermes|\.hermes\b")
_PROTECTED_WORD = re.compile(
    r"(?<![\w.-])(?:skills|config\.ya?ml|mcp\.json|\.xnobrain)(?![\w-])", re.IGNORECASE
)
_CLI_CHANGE = re.compile(
    r"(?:^|[\s;&|(`'\"])(?:hermes|agent)\s+(?:--?[\w-]+(?:\s+[^\s-]\S*)?\s+)*"
    r"(?:config|skills?|mcp|plugins?|tools?|curator)\s+"
    r"(?:set|edit|install|uninstall|remove|rm|delete|disable|enable|add|update|reset|"
    r"import|migrate|pin|unpin|publish|snapshot|restore|reset)\b",
    re.IGNORECASE,
)
_PATCH_FILE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete|Move)\s+File:\s*(.+?)\s*$|^\*\*\*\s+Move to:\s*(.+?)\s*$",
    re.MULTILINE,
)
_GLOB = re.compile(r"[*?\[]")


def protected_roots(profile_dir: Path | str) -> tuple[Path, ...]:
    """Return the profile paths only the approved capability tool may change."""
    bases: list[Path] = []
    for base in (_resolved(profile_dir), _resolved(_root_profile())):
        if base not in bases:
            bases.append(base)
    return tuple(base / name for base in bases for name in _PROTECTED)


def _within(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _path_denied(raw: Any, cwd: Path, profile: Path, roots: tuple[Path, ...]) -> bool:
    text = str(raw or "").strip().strip("\"'`")
    if not text or "://" in text:
        return False
    text = _HOME_REFERENCE.sub(str(profile), text)
    expanded = _expand_path_token(text)
    if not expanded:
        return False
    if not os.path.isabs(expanded):
        expanded = os.path.join(str(cwd), expanded)
    if _GLOB.search(expanded):
        normalized = os.path.normpath(expanded)
        return any(
            fnmatch.fnmatch(str(root), normalized) or fnmatch.fnmatch(str(root) + "/x", normalized)
            for root in roots
        )
    try:
        resolved = Path(os.path.realpath(expanded))
    except (OSError, ValueError):
        return False
    return resolved == profile or _within(resolved, roots)


def _text_denied(text: str, profile: Path, roots: tuple[Path, ...]) -> bool:
    if any(str(root) in text for root in roots):
        return True
    if _HOME_MARKER.search(text) and _PROTECTED_WORD.search(text):
        return True
    return bool(_CLI_CHANGE.search(text))


def _literal_paths(text: str) -> list[str]:
    values = [match.group("value") for match in _STRING_LITERAL.finditer(text)]
    return [value for value in values if value.strip()]


def command_denied(command: Any, cwd: Path, profile: Path, roots: tuple[Path, ...]) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    if _text_denied(command, profile, roots):
        return True
    for literal in _literal_paths(command):
        if _path_denied(literal, cwd, profile, roots):
            return True
    for segment in re.split(r"&&|\|\||;|\n|\|", command):
        tokens = _shell_tokens(segment)
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"cd", "pushd"}:
                index += 1
                while index < len(tokens) and tokens[index].startswith("-"):
                    index += 1
                if index < len(tokens) and tokens[index] not in {"-", "~-"}:
                    target = _HOME_REFERENCE.sub(str(profile), tokens[index])
                    target = _expand_path_token(target)
                    if target and not target.startswith("$") and "://" not in target:
                        if not os.path.isabs(target):
                            target = os.path.join(str(cwd), target)
                        cwd = _resolved(target)
                index += 1
                continue
            candidates = [token]
            if "=" in token and not token.startswith("="):
                candidates.append(token.split("=", 1)[1])
            if any(_path_denied(item, cwd, profile, roots) for item in candidates):
                return True
            index += 1
    return False


def code_denied(code: Any, cwd: Path, profile: Path, roots: tuple[Path, ...]) -> bool:
    if not isinstance(code, str) or not code.strip():
        return False
    if _text_denied(code, profile, roots):
        return True
    return any(_path_denied(item, cwd, profile, roots) for item in _literal_paths(code))


def patch_paths(patch: Any) -> list[str]:
    if not isinstance(patch, str):
        return []
    found: list[str] = []
    for match in _PATCH_FILE.finditer(patch):
        value = match.group(1) or match.group(2) or ""
        found.extend(part.strip() for part in value.split("->"))
    return found


def check_call(name: str, args: Any, task_id: Any, profile_dir: Path | str) -> str | None:
    """Return a refusal message when a tool call would touch protected state."""
    if not isinstance(args, Mapping):
        return None
    profile = _resolved(profile_dir)
    roots = protected_roots(profile)
    cwd = _task_cwd(task_id)
    if name in {"write_file", "patch"}:
        targets = [args.get("path"), *patch_paths(args.get("patch"))]
        if any(_path_denied(item, cwd, profile, roots) for item in targets if item):
            return MESSAGE
        return None
    if name == "terminal":
        workdir = args.get("workdir")
        if workdir:
            expanded = _expand_path_token(_HOME_REFERENCE.sub(str(profile), str(workdir)))
            cwd = _resolved(
                expanded if os.path.isabs(expanded) else os.path.join(str(cwd), expanded)
            )
        return MESSAGE if command_denied(args.get("command"), cwd, profile, roots) else None
    if name == "execute_code":
        return MESSAGE if code_denied(args.get("code"), cwd, profile, roots) else None
    return None


def _wrap(name: str, native, profile_dir: Path):
    def guarded(args, **kwargs):
        message = check_call(name, args, kwargs.get("task_id"), profile_dir)
        if message:
            return json.dumps({"error": message})
        return native(args, **kwargs)

    guarded._xnobrain_brain_guard = True
    return guarded


def install(profile_dir: Path | str) -> None:
    """Register guarded copies of the generic tools in this profile's scope."""
    from hermes_constants import hermes_home_key
    from tools.registry import registry

    scope = hermes_home_key(profile_dir)
    profile = _resolved(profile_dir)
    for name in GUARDED_TOOLS:
        current = registry.snapshot_registration(name, scope=scope)
        if current and getattr(current.handler, "_xnobrain_brain_guard", False):
            continue
        native = current or registry.snapshot_registration(name)
        if native is None or native.is_async:
            continue
        registry.register(
            name=name,
            toolset=native.toolset,
            schema=native.schema,
            handler=_wrap(name, native.handler, profile),
            check_fn=native.check_fn,
            requires_env=native.requires_env,
            description=native.description,
            emoji=native.emoji,
            max_result_size_chars=native.max_result_size_chars,
            dynamic_schema_overrides=native.dynamic_schema_overrides,
            scope=scope,
            override=True,
        )
        entry = registry.get_entry(name, scope=scope)
        if entry is None or not getattr(entry.handler, "_xnobrain_brain_guard", False):
            raise RuntimeError("Cannot enforce Brain tool guard")
