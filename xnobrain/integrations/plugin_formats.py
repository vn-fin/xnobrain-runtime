"""Plugin package formats accepted by the per-agent installer.

Three layouts are recognised:

- ``native``: a Hermes Python plugin (``plugin.yaml`` + ``__init__.py``).
- ``portable``: an Agent Plugins v1 package (``plugin.json``, ``skills/``,
  ``mcp.json``) shared by Hermes, ChatGPT and Codex. It never runs Python.
- ``claude``: a Claude Code plugin (``.claude-plugin/plugin.json``). Only its
  skills and remote HTTPS MCP servers are kept; it is converted to the portable
  layout before scanning, and every dropped component is reported.

Functions here only read and rewrite files in a staging directory. They never
import plugin code.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .extension_policy import PLUGIN_ID, fail, tree_digest

PLUGIN_SCHEMA_V1 = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA_V1 = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
NATIVE = "native"
PORTABLE = "portable"
CLAUDE = "claude"
_SKILL_DIR_NAME = re.compile(r"^(?!.*--)[a-z0-9]+(?:-[a-z0-9]+)*$")
_SUPPORTED_HTTP_TRANSPORTS = frozenset(
    {"http", "streamable-http", "streamable_http", "streamablehttp"}
)


# Files that may run as code. A portable package may carry them only as skill
# resources under ``skills/``; anywhere else they would be an unreviewed
# execution surface the portable loader never needs.
CODE_SUFFIXES = frozenset(
    {".py", ".sh", ".bash", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".php", ".jl", ".r"}
)
# Binary images a portable package may ship under ``assets/`` for its listing.
ASSET_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico"})
_PORTABLE_KEEP = frozenset({"plugin.json", "mcp.json", "skills", "assets"})
_LICENSE_FILES = frozenset({"LICENSE", "LICENSE.md", "LICENSE.txt", "NOTICE"})
_MANIFEST_FIELDS = ("version", "description", "homepage", "license")


def detect_plugin_format(path: Path) -> str:
    """Return the package format of a staged plugin directory."""
    if (path / "plugin.yaml").is_file() or (path / "plugin.yml").is_file():
        return NATIVE
    if (path / "plugin.json").is_file():
        return PORTABLE
    if (path / ".claude-plugin" / "plugin.json").is_file():
        return CLAUDE
    fail(
        "No plugin manifest found (plugin.yaml, plugin.json or .claude-plugin/plugin.json)",
        "plugin_manifest_invalid",
    )


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        fail("Plugin manifest is unavailable", "plugin_manifest_invalid")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        fail("Plugin manifest is not valid JSON", "plugin_manifest_invalid")
    if not isinstance(data, dict):
        fail("Plugin manifest must be a JSON object", "plugin_manifest_invalid")
    return data


def plugin_identity(path: Path) -> tuple[str, str]:
    """Return ``(name, format)`` for a staged or installed plugin."""
    package_format = detect_plugin_format(path)
    if package_format == NATIVE:
        manifest_path = path / "plugin.yaml"
        if not manifest_path.is_file():
            manifest_path = path / "plugin.yml"
        try:
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeError, yaml.YAMLError):
            fail("Plugin manifest is invalid", "plugin_manifest_invalid")
        if not isinstance(manifest, dict):
            fail("Plugin manifest is invalid", "plugin_manifest_invalid")
        name = str(manifest.get("key") or manifest.get("name") or "")
    elif package_format == PORTABLE:
        name = str(_read_json(path / "plugin.json").get("name") or "")
    else:
        name = str(_read_json(path / ".claude-plugin" / "plugin.json").get("name") or "")
    return name, package_format


def read_manifest(path: Path) -> dict[str, Any]:
    """Return display metadata for an installed plugin of any format."""
    package_format = detect_plugin_format(path)
    if package_format == NATIVE:
        manifest_path = path / "plugin.yaml"
        if not manifest_path.is_file():
            manifest_path = path / "plugin.yml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        if not isinstance(manifest, dict):
            raise ValueError("plugin manifest is not a mapping")
        return {**manifest, "format": NATIVE}
    manifest = _read_json(path / "plugin.json")
    return {**manifest, "format": PORTABLE}


def _remote_mcp_issue(name: str, server: Any) -> str | None:
    """Return why a declared MCP server cannot run, or ``None`` when allowed."""
    if not isinstance(server, dict):
        return f"MCP server {name!r} is not an object"
    if server.get("type") == "stdio" or "command" in server:
        return f"MCP server {name!r} runs a local command, which is blocked"
    if server.get("type") not in {"streamable-http", "http"}:
        return f"MCP server {name!r} uses an unsupported transport"
    url = server.get("url")
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        port = parsed.port if parsed is not None else None
    except ValueError:
        parsed, port = None, None
    if (
        parsed is None
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
        or port not in {None, 443}
    ):
        return f"MCP server {name!r} must use a public HTTPS URL"
    headers = server.get("headers") or {}
    if not isinstance(headers, dict):
        return f"MCP server {name!r} headers must be an object"
    return None


def _declared_claude_mcp_servers(raw: dict[str, Any]) -> dict[str, Any]:
    """Return declared MCP servers from either wrapped or direct ``.mcp.json``."""
    if "mcpServers" in raw:
        declared = raw.get("mcpServers") or {}
        if not isinstance(declared, dict):
            fail("Claude plugin .mcp.json is invalid", "plugin_manifest_invalid")
        return declared
    return {key: value for key, value in raw.items() if key != "$schema"}


def _normalize_custom_claude_skills(path: Path, raw_skills: Any, dropped: list[str]) -> set[str]:
    """Normalize custom Claude skill paths into ``skills/<name>/SKILL.md``."""
    consumed_roots: set[str] = set()
    if raw_skills is None:
        return consumed_roots
    entries = [raw_skills] if isinstance(raw_skills, str) else raw_skills
    if not isinstance(entries, list):
        dropped.append("skills (invalid declaration)")
        return consumed_roots
    root_resolved = path.resolve()
    skills_dir = path / "skills"
    candidates: list[Path] = []
    seen_candidates: set[Path] = set()
    for raw_entry in entries:
        if not isinstance(raw_entry, str) or not raw_entry.strip():
            dropped.append(f"skills:{raw_entry!r}")
            continue
        cleaned = raw_entry.strip().removeprefix("./").strip("/")
        if (
            not cleaned
            or raw_entry.strip().startswith("/")
            or "\\" in cleaned
            or any(part in {"", ".", ".."} for part in cleaned.split("/"))
        ):
            dropped.append(f"skills:{raw_entry}")
            continue
        candidate = path / cleaned
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            dropped.append(f"skills:{raw_entry}")
            continue
        if not candidate.exists():
            dropped.append(f"skills:{raw_entry}")
            continue
        top = candidate.relative_to(path).parts[0]
        if (candidate / "SKILL.md").is_file():
            consumed_roots.add(top)
            if resolved in seen_candidates:
                dropped.append(f"skills:{raw_entry} (duplicate)")
            else:
                seen_candidates.add(resolved)
                candidates.append(candidate)
        elif candidate.is_dir():
            found = sorted(
                child
                for child in candidate.iterdir()
                if child.is_dir() and (child / "SKILL.md").is_file()
            )
            if found:
                consumed_roots.add(top)
                added = False
                for child in found:
                    child_resolved = child.resolve()
                    if child_resolved not in seen_candidates:
                        seen_candidates.add(child_resolved)
                        candidates.append(child)
                        added = True
                if not added:
                    dropped.append(f"skills:{raw_entry} (duplicate)")
            else:
                dropped.append(f"skills:{raw_entry}")
        else:
            dropped.append(f"skills:{raw_entry}")
    with tempfile.TemporaryDirectory(prefix=".xnobrain-skills-", dir=path.parent) as temp_root:
        staging_skills = Path(temp_root)
        for skill_dir in candidates:
            skill_name = skill_dir.name
            if not _SKILL_DIR_NAME.fullmatch(skill_name):
                dropped.append(f"skill:{skill_dir.relative_to(path).as_posix()}")
                continue
            if skill_dir.parent == skills_dir:
                continue
            dest = staging_skills / skill_name
            if dest.exists() or (skills_dir / skill_name).exists():
                dropped.append(f"skill:{skill_dir.relative_to(path).as_posix()}")
                continue
            tree_digest(skill_dir)
            shutil.copytree(skill_dir, dest, symlinks=True)
            tree_digest(staging_skills)
        staged = sorted(staging_skills.iterdir())
        if staged:
            skills_dir.mkdir(parents=True, exist_ok=True)
            for item in staged:
                target = skills_dir / item.name
                if not target.exists():
                    os.replace(item, target)
    return consumed_roots


def convert_claude_plugin(path: Path) -> list[str]:
    """Rewrite a staged Claude Code plugin into the portable layout in place.

    Keeps ``skills/`` and remote HTTP servers from ``.mcp.json``. Returns the
    names of dropped components so the user can see what was not installed.
    """
    source = _read_json(path / ".claude-plugin" / "plugin.json")
    name = source.get("name")
    if not isinstance(name, str) or not PLUGIN_ID.fullmatch(name):
        fail("Claude plugin name is invalid", "plugin_manifest_invalid")
    manifest: dict[str, Any] = {"$schema": PLUGIN_SCHEMA_V1, "name": name}
    for field in _MANIFEST_FIELDS:
        if isinstance(source.get(field), str):
            manifest[field] = source[field]
    repository = source.get("repository")
    if isinstance(repository, dict):
        repository = repository.get("url")
    if isinstance(repository, str):
        manifest["repository"] = repository
    author = source.get("author")
    if isinstance(author, str):
        manifest["author"] = {"name": author}
    elif isinstance(author, dict):
        kept = {k: v for k, v in author.items() if k in {"name", "email", "url"}}
        if kept and all(isinstance(v, str) for v in kept.values()):
            manifest["author"] = kept
    keywords = source.get("keywords")
    if isinstance(keywords, list) and all(isinstance(k, str) for k in keywords):
        manifest["keywords"] = keywords

    dropped: list[str] = []
    consumed_skill_roots = _normalize_custom_claude_skills(path, source.get("skills"), dropped)
    servers: dict[str, Any] = {}
    mcp_source = path / ".mcp.json"
    if mcp_source.exists() or mcp_source.is_symlink():
        declared = _declared_claude_mcp_servers(_read_json(mcp_source))
        for server_name, server in declared.items():
            if not isinstance(server, dict):
                dropped.append(f"mcp:{server_name}")
                continue
            raw_kind = server.get("type") or server.get("transport")
            if "command" in server or raw_kind == "stdio":
                dropped.append(f"mcp:{server_name} (stdio)")
                continue
            kind = (
                str(raw_kind).strip().lower()
                if isinstance(raw_kind, str) and raw_kind.strip()
                else ("http" if isinstance(server.get("url"), str) else "unknown")
            )
            if kind not in _SUPPORTED_HTTP_TRANSPORTS or not isinstance(server.get("url"), str):
                dropped.append(f"mcp:{server_name} ({kind})")
                continue
            candidate = {
                "type": "streamable-http",
                "url": server["url"].strip(),
            }
            if server.get("headers") is not None:
                if not isinstance(server.get("headers"), dict):
                    dropped.append(f"mcp:{server_name} (invalid headers)")
                    continue
                if server["headers"]:
                    # An emptied placeholder marks a header the user supplies through Control.
                    candidate["headers"] = {
                        key: "" if isinstance(value, str) and "${" in value else value
                        for key, value in server["headers"].items()
                    }
            if _remote_mcp_issue(str(server_name), candidate) is not None:
                dropped.append(f"mcp:{server_name} (invalid url)")
                continue
            servers[str(server_name)] = candidate

    for item in sorted(path.iterdir()):
        if item.name in {"skills", "assets"} and item.is_dir() and not item.is_symlink():
            continue
        if item.name in _LICENSE_FILES and item.is_file():
            continue
        if (
            item.name not in {".claude-plugin", ".mcp.json"}
            and item.name not in consumed_skill_roots
        ):
            dropped.append(item.name + ("/" if item.is_dir() else ""))
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()

    (path / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    if servers:
        (path / "mcp.json").write_text(
            json.dumps({"$schema": MCP_SCHEMA_V1, "mcpServers": servers}, indent=2) + "\n",
            encoding="utf-8",
        )
    return dropped


def portable_policy_findings(path: Path) -> list[dict[str, Any]]:
    """Return XNOBrain policy findings for a portable package.

    Any finding blocks installation: portable packages carry no runnable code
    outside skills, and their MCP servers must be public HTTPS.
    """
    findings: list[dict[str, Any]] = []

    def add(code: str, file: str, message: str) -> None:
        findings.append(
            {
                "severity": "medium",
                "code": code,
                "category": "policy",
                "file": file,
                "line": 0,
                "message": message,
            }
        )

    for item in sorted(path.iterdir()):
        if item.name not in _PORTABLE_KEEP and item.name not in _LICENSE_FILES:
            add("plugin_unexpected_entry", item.name, "Entry is not part of a portable package")
    for file in sorted(path.rglob("*")):
        relative = file.relative_to(path)
        if not file.is_file() or relative.parts[0] == "skills":
            continue
        if file.suffix.lower() in CODE_SUFFIXES or file.name == "__init__.py":
            add("plugin_code_blocked", relative.as_posix(), "Code outside skills/ is not allowed")
    mcp_path = path / "mcp.json"
    if mcp_path.exists() or mcp_path.is_symlink():
        servers = _read_json(mcp_path).get("mcpServers")
        if not isinstance(servers, dict):
            add("plugin_mcp_invalid", "mcp.json", "mcpServers must be an object")
        else:
            for name, server in servers.items():
                issue = _remote_mcp_issue(str(name), server)
                if issue:
                    code = (
                        "plugin_stdio_mcp_blocked"
                        if "local command" in issue
                        else "plugin_mcp_unsupported"
                    )
                    add(code, "mcp.json", issue)
    return findings


def strip_secret_placeholders(path: Path) -> None:
    """Remove placeholder header values before a plugin reaches Hermes."""
    mcp_path = path / "mcp.json"
    if not mcp_path.is_file() or mcp_path.is_symlink():
        return
    payload = _read_json(mcp_path)
    servers = payload.get("mcpServers")
    if not isinstance(servers, dict):
        return
    changed = False
    for server in servers.values():
        if not isinstance(server, dict):
            continue
        headers = server.get("headers")
        if not isinstance(headers, dict):
            continue
        for key, value in headers.items():
            if isinstance(value, str) and "${" in value:
                # An emptied placeholder marks a header the user supplies through Control.
                headers[key] = ""
                changed = True
    if changed:
        mcp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def is_asset_image(relative: Path) -> bool:
    """Return whether a file is a listing image a portable package may ship."""
    return relative.parts[0] == "assets" and relative.suffix.lower() in ASSET_IMAGE_SUFFIXES


def portable_summary(path: Path) -> dict[str, Any]:
    """Return the skills and MCP servers a portable package declares."""
    skills_root = path / "skills"
    skills = (
        sorted(
            child.name
            for child in skills_root.iterdir()
            if child.is_dir() and not child.is_symlink() and (child / "SKILL.md").is_file()
        )
        if skills_root.is_dir() and not skills_root.is_symlink()
        else []
    )
    servers: list[dict[str, Any]] = []
    mcp_path = path / "mcp.json"
    if mcp_path.is_file() and not mcp_path.is_symlink():
        declared = _read_json(mcp_path).get("mcpServers") or {}
        if isinstance(declared, dict):
            for name, server in sorted(declared.items()):
                url = server.get("url") if isinstance(server, dict) else None
                host = urlsplit(url).hostname if isinstance(url, str) else None
                headers = server.get("headers") if isinstance(server, dict) else None
                # Portable MCP declares no auth field: OAuth is detected at runtime from a 401.
                needs_key = isinstance(headers, dict) and any(
                    value == "" or "${" in str(value) for value in headers.values()
                )
                auth_header = None
                if needs_key:
                    auth_header = next(
                        (
                            str(key)
                            for key, value in headers.items()
                            if value == "" or "${" in str(value)
                        ),
                        None,
                    )
                servers.append(
                    {
                        "name": str(name),
                        "host": host or "",
                        "upstream_url": url or "",
                        "auth_kind": "api_key" if needs_key else "none",
                        "auth_header": auth_header,
                    }
                )
    return {"skills": skills, "mcp_servers": servers}
