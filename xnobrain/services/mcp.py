"""MCP server configuration service."""

import copy
import hashlib
import json
import re
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from ..integrations import AgentAPIError, AgentManager
from ..integrations.extension_policy import read_config
from ..repositories import FileRepository, StoreError
from ..repositories.custom_page_locks import config_gate, lifecycle_gate
from ..trusted_context import TrustedRequestContext
from .base import ServiceError


class MCPService:
    def __init__(
        self,
        repository: FileRepository,
        agents: AgentManager,
        profile_path: Callable[[str], Path],
        snapshot: Callable[[str, str, str, bytes], dict[str, Any]],
    ):
        self.repository = repository
        self.agents = agents
        self.profile_path = profile_path
        self.snapshot = snapshot

    @staticmethod
    def _require_organization_grant(agent_id: str, trusted: Any) -> None:
        """Organization MCP management needs the signed grant for this agent."""
        if not str(getattr(trusted, "organization_id", "") or ""):
            return
        if str(getattr(trusted, "channel_manage_agent_id", "") or "") != agent_id:
            raise ServiceError(
                "Organization MCP management requires a signed agent grant",
                status=403,
                code="permission_denied",
            )

    def get(self, agent_id: str, trusted: Any = None) -> dict[str, Any]:
        self._require_organization_grant(agent_id, trusted)
        return self.agents.get_mcp(agent_id)

    def update(self, agent_id: str, body: Mapping[str, Any], trusted: Any = None) -> dict[str, Any]:
        self._require_organization_grant(agent_id, trusted)
        with self._mutation_gate(agent_id):
            return self._update_under_lifecycle(agent_id, body)

    def mutate(
        self, agent_id: str, body: Mapping[str, Any], trusted: TrustedRequestContext
    ) -> dict[str, Any]:
        if not (
            isinstance(trusted, TrustedRequestContext)
            and trusted.subject
            and trusted.organization_id
        ):
            raise ServiceError(
                "Organization MCP management requires a signed agent grant",
                status=403,
                code="permission_denied",
            )
        self._require_organization_grant(agent_id, trusted)
        with self._mutation_gate(agent_id):
            if self.agents._agent_name(agent_id) != agent_id:
                raise ServiceError("Agent not found", status=404, code="agent_not_found")
            profile = self.profile_path(agent_id)
            self._snapshot_config(agent_id, profile)
            return self.agents.mutate_mcp(agent_id, body)

    @contextmanager
    def _brain_package_target(self, agent_id: str, name: str, trusted: Any):
        """Serialize one personal MCP edit during the approving chat's execution lease."""
        from ..integrations.extension_imports import APPROVAL_KEY, approvable_name, pending_imports
        from ..integrations.extension_policy import (
            MANAGED_MCP_KEY,
            load_state,
            plugin_recovery_pending,
            safe_child,
        )

        ownership = getattr(trusted, "ownership_context", None) or {}
        if (
            not getattr(trusted, "subject", "")
            or not getattr(trusted, "tenant_id", "")
            or getattr(trusted, "organization_id", "")
            or ownership.get("owner_kind") == "organization"
            or ownership.get("state", "active") != "active"
        ):
            raise ServiceError("Personal workspace required", status=403, code="permission_denied")
        if not isinstance(name, str) or not approvable_name(name):
            raise ServiceError("Invalid MCP name", status=422, code="invalid_mcp_config")
        try:
            if self.agents._agent_name(agent_id) != agent_id:
                raise ServiceError("Agent not found", status=404, code="agent_not_found")
            with config_gate(self.repository.data_dir, agent_id):
                profile = self.profile_path(agent_id)
                safe_child(profile, "mcp.json")
                if self.agents._require_profile(agent_id).resolve() != profile.resolve():
                    raise ServiceError("Agent profile changed", status=409, code="invalid_profile")
                config = read_config(profile)
                servers = config.get("mcp_servers", {})
                if not isinstance(servers, dict) or (
                    name in servers and not isinstance(servers[name], dict)
                ):
                    raise ServiceError("Invalid MCP config", status=409, code="invalid_mcp_config")
                entry = servers.get(name, {})
                state = load_state(profile)
                if not isinstance(state.get("brain_mcp_packages", {}), dict):
                    raise ServiceError("Invalid MCP state", status=409, code="invalid_mcp_config")
                if (
                    plugin_recovery_pending(profile)
                    or name in self.agents._catalog_mcp_names(profile)
                    or name in (config.get(MANAGED_MCP_KEY) or {})
                    or name in (state.get(APPROVAL_KEY) or {})
                    or name in pending_imports(profile, servers)
                    or any(str(key).startswith("xnobrain_") for key in entry)
                ):
                    raise ServiceError(
                        "Managed or imported MCP server", status=409, code="mcp_server_managed"
                    )
                revision = ""
                if name in servers:
                    raw = json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)
                    revision = hashlib.sha256(raw.encode()).hexdigest()
                yield profile, config, dict(servers), revision
        except AgentAPIError as exc:
            raise ServiceError(str(exc), status=exc.status, code=exc.code) from exc

    def brain_package_revision(self, agent_id: str, name: str, trusted: Any) -> str:
        with self._brain_package_target(agent_id, name, trusted) as (_, _, _, revision):
            return revision

    @staticmethod
    def _managed_package_prefix(entry: Mapping[str, Any]) -> int | None:
        """Return prefix arg count when entry is a Brain-managed npx or uvx MCP server."""
        from ..integrations.capability_sources import pinned_mcp_package

        cmd = entry.get("command")
        args = entry.get("args")
        if not isinstance(args, list):
            return None
        if (
            cmd == "npx"
            and len(args) >= 4
            and args[:3] == ["--yes", "--ignore-scripts", "--"]
            and isinstance(args[3], str)
            and pinned_mcp_package(args[3])
        ):
            return 4
        if (
            cmd == "uvx"
            and len(args) >= 5
            and args[:2] == ["--no-config", "--no-build-package"]
            and isinstance(args[2], str)
            and args[3] == "--"
            and isinstance(args[4], str)
            and pinned_mcp_package(f"pypi:{args[4]}")
            and args[4].partition("==")[0] == args[2]
        ):
            return 5
        return None

    @staticmethod
    def _package_entry(package: str, args: list[str] | None = None) -> dict[str, Any]:
        if package.startswith("pypi:"):
            spec = package.removeprefix("pypi:")
            pkg_name = spec.partition("==")[0]
            return {
                "command": "uvx",
                "args": ["--no-config", "--no-build-package", pkg_name, "--", spec, *(args or [])],
            }
        return {
            "command": "npx",
            "args": ["--yes", "--ignore-scripts", "--", package, *(args or [])],
        }

    def brain_package_info(self, agent_id: str, trusted: Any) -> dict[str, dict[str, Any]]:
        """Args and env name status (never values) of servers Brain still manages."""
        from ..integrations.extension_imports import brain_package_digest
        from ..integrations.extension_policy import load_state

        self._require_organization_grant(agent_id, trusted)
        profile = self.profile_path(agent_id)
        servers = read_config(profile).get("mcp_servers") or {}
        installed = load_state(profile).get("brain_mcp_packages") or {}
        info: dict[str, dict[str, Any]] = {}
        for name, entry in servers.items():
            args = entry.get("args") if isinstance(entry, dict) else None
            if isinstance(installed, dict) and installed.get(name) == brain_package_digest(entry):
                prefix = self._managed_package_prefix(entry) or 4
                env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
                info[name] = {
                    "args": list(args[prefix:]) if isinstance(args, list) else [],
                    "env": {key: "set" if value else "missing" for key, value in env.items()},
                }
        return info

    def apply_brain_package(
        self,
        agent_id: str,
        name: str,
        package: str | None,
        expected: str,
        trusted: Any,
        args: list[str] | None = None,
        env_names: list[str] | None = None,
        env_values: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Apply an approved, resolved package without inheriting the old server's secrets."""
        with self._brain_package_target(agent_id, name, trusted) as (
            profile,
            config,
            servers,
            revision,
        ):
            if revision != expected or (package is None and not revision):
                raise ServiceError("MCP server changed", status=409, code="mcp_server_changed")
            if package is None:
                del servers[name]
            else:
                from ..integrations.capability_sources import pinned_mcp_package
                from ..integrations.extension_imports import brain_package_digest
                from ..integrations.extension_policy import load_state

                if not pinned_mcp_package(package):
                    raise ServiceError(
                        "Unpinned MCP package", status=422, code="invalid_mcp_config"
                    )
                installed = load_state(profile).get("brain_mcp_packages", {})
                previous = servers.get(name, {})
                if revision and (
                    self._managed_package_prefix(previous) is None
                    or installed.get(name) != brain_package_digest(previous)
                ):
                    raise ServiceError(
                        "Only packages installed through Brain can be updated",
                        status=409,
                        code="mcp_server_managed",
                    )
                entry = self._package_entry(package, args)
                if env_names:
                    # Values stay with the user: keep what Settings holds, or explicit form values.
                    kept = previous.get("env") if revision else None
                    kept = kept if isinstance(kept, dict) else {}
                    supplied = env_values if isinstance(env_values, Mapping) else {}
                    entry["env"] = {
                        key: supplied[key]
                        if isinstance(supplied.get(key), str)
                        else (kept[key] if isinstance(kept.get(key), str) else "")
                        for key in env_names
                    }
                if revision and "enabled" in servers[name]:
                    entry["enabled"] = servers[name]["enabled"]
                servers.update(self.agents._validated_mcp_servers({name: entry}))
            self._snapshot_config(agent_id, profile)
            result = self.agents._save_mcp_config(
                agent_id, profile, config, servers, approved_chat_target=name
            )
            self.repository.atomic_json(profile / "mcp.json", {"servers": servers})
            if package is None:
                return {"status": "removed", "chat_status": "removed"}
            return {
                "status": "configured",
                "chat_status": result["chat_status"].get(name, "pending"),
                "missing_env": [key for key, value in entry.get("env", {}).items() if not value],
            }

    @staticmethod
    def _derive_package_server_name(package: str, existing: Mapping[str, Any]) -> str:
        """Derive a readable lowercase server name from a pinned npm, GitHub, or URL target."""
        if package.startswith("https://"):
            from urllib.parse import urlsplit

            host = (urlsplit(package).hostname or "").lower()
            parts = [p for p in host.split(".") if p not in {"www", "mcp", "api", "server"}]
            raw = "-".join(parts[:-1] if len(parts) > 1 else parts) or "mcp"
        elif package.startswith("pypi:"):
            raw = package.removeprefix("pypi:").partition("==")[0]
        elif package.startswith("github:"):
            raw = package.removeprefix("github:").partition("#")[0].rsplit("/", 1)[-1]
        else:
            spec = package.rsplit("@", 1)[0]
            if spec.startswith("@") and "/" in spec:
                scope, pkg = spec[1:].split("/", 1)
                raw = scope if pkg in {"mcp", "mcp-server", "server"} else pkg
            else:
                raw = spec
        for prefix in ("mcp-server-", "server-mcp-", "server-", "mcp-"):
            if raw.lower().startswith(prefix) and len(raw) > len(prefix):
                raw = raw[len(prefix) :]
                break
        for suffix in ("-mcp-server", "-server-mcp", "-mcp", "-server"):
            if raw.lower().endswith(suffix) and len(raw) > len(suffix):
                raw = raw[: -len(suffix)]
                break
        base = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-_")[:58] or "mcp"
        if not base[0].isalnum():
            base = "mcp-" + base
        candidate = base[:64]
        index = 2
        while candidate in existing:
            suffix = f"-{index}"
            candidate = f"{base[: 64 - len(suffix)]}{suffix}"
            index += 1
        return candidate

    def resolve_package(
        self, agent_id: str, body: Mapping[str, Any], trusted: Any = None
    ) -> dict[str, Any]:
        """Resolve an npm or GitHub MCP source into a preview spec without mutating config."""
        from ..feature_flags import FEATURE_AGENT_EXTENSIONS, enabled
        from ..integrations import capability_sources, capability_tools

        if not enabled(FEATURE_AGENT_EXTENSIONS) or str(
            getattr(trusted, "organization_id", "") or ""
        ):
            raise ServiceError(
                "MCP package installation is only available in personal workspaces",
                status=403,
                code="capability_unavailable",
            )
        self._require_organization_grant(agent_id, trusted)
        if self.agents._agent_name(agent_id) != agent_id:
            raise ServiceError("Agent not found", status=404, code="agent_not_found")

        source = str(body.get("source") or "").strip()
        if not source:
            raise ServiceError("MCP package source is required", status=422, code="invalid_source")
        raw_args = body.get("args") or []
        if not isinstance(raw_args, list):
            raise ServiceError("Invalid MCP arguments", status=422, code="invalid_mcp_args")
        user_args = [str(item) for item in raw_args]
        capability_tools._validate_mcp_extras(
            capability_tools.CapabilityRequest(
                action="install", kind="mcp", name="check", source=source, args=user_args
            )
        )

        try:
            spec = capability_sources.resolve_mcp_spec(source)
        except ValueError as exc:
            raise ServiceError(str(exc), status=422, code="invalid_or_unavailable_source") from exc

        if spec["transport"] == "stdio":
            runner = "uvx" if spec["package"].startswith("pypi:") else "npx"
            if not shutil.which(runner):
                raise ServiceError(
                    f"{runner} is unavailable", status=409, code=f"{runner}_unavailable"
                )

        merged_args = [*spec.get("args", []), *user_args]
        if len(merged_args) > 16:
            raise ServiceError("Too many MCP arguments", status=422, code="invalid_mcp_args")

        profile = self.profile_path(agent_id)
        existing_servers = read_config(profile).get("mcp_servers") or {}
        explicit_name = str(body.get("name") or "").strip()
        if explicit_name:
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", explicit_name):
                raise ServiceError("Invalid server name", status=422, code="invalid_server_name")
            if explicit_name in existing_servers:
                raise ServiceError(
                    "MCP server already exists", status=409, code="mcp_server_exists"
                )
            name = explicit_name
        else:
            basis = spec["package"] or (
                f"github:{spec['repository'].removeprefix('https://github.com/')}"
                if spec.get("repository")
                else spec["url"]
            )
            name = self._derive_package_server_name(basis, existing_servers)

        return {
            "source": source,
            "transport": spec["transport"],
            "name": name,
            "package": spec["package"],
            "url": spec["url"],
            "header": spec["header"],
            "args": merged_args,
            "env": spec["env"],
            "detected_from": spec["detected_from"],
            "title": spec["title"],
            "description": spec["description"],
            "repository": spec["repository"],
            "commit": spec["commit"],
        }

    def install_package(
        self, agent_id: str, body: Mapping[str, Any], trusted: Any = None
    ) -> dict[str, Any]:
        """Directly resolve and install an npm or GitHub MCP package requested by the user."""
        from ..feature_flags import FEATURE_AGENT_EXTENSIONS, enabled
        from ..integrations import capability_sources, capability_tools
        from .storage_budget import require_storage_growth

        if not enabled(FEATURE_AGENT_EXTENSIONS) or str(
            getattr(trusted, "organization_id", "") or ""
        ):
            raise ServiceError(
                "MCP package installation is only available in personal workspaces",
                status=403,
                code="capability_unavailable",
            )
        self._require_organization_grant(agent_id, trusted)
        if self.agents._agent_name(agent_id) != agent_id:
            raise ServiceError("Agent not found", status=404, code="agent_not_found")

        source = str(body.get("source") or "").strip()
        if not source:
            raise ServiceError("MCP package source is required", status=422, code="invalid_source")
        raw_args = body.get("args") or []
        raw_env = body.get("env") or {}
        if not isinstance(raw_args, list) or not isinstance(raw_env, Mapping):
            raise ServiceError("Invalid MCP arguments or env", status=422, code="invalid_mcp_args")
        args = [str(item) for item in raw_args]
        env_values: dict[str, str] = {}
        for key, value in raw_env.items():
            key_str = str(key)
            val_str = str(value) if value is not None else ""
            if len(val_str) > 4096 or "\x00" in val_str or "\n" in val_str or "\r" in val_str:
                raise ServiceError("Invalid MCP env value", status=422, code="invalid_mcp_env")
            env_values[key_str] = val_str
        req_check = capability_tools.CapabilityRequest(
            action="install",
            kind="mcp",
            name="check",
            source=source,
            args=args,
            env=list(env_values.keys()),
        )
        capability_tools._validate_mcp_extras(req_check)

        try:
            package = capability_sources.resolve_mcp(source)
        except ValueError as exc:
            raise ServiceError(str(exc), status=422, code="invalid_or_unavailable_source") from exc

        runner = "uvx" if package.startswith("pypi:") else "npx"
        if not shutil.which(runner):
            raise ServiceError(f"{runner} is unavailable", status=409, code=f"{runner}_unavailable")

        profile = self.profile_path(agent_id)
        existing_servers = read_config(profile).get("mcp_servers") or {}
        explicit_name = str(body.get("name") or "").strip()
        if explicit_name:
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", explicit_name):
                raise ServiceError("Invalid server name", status=422, code="invalid_server_name")
            if explicit_name in existing_servers:
                raise ServiceError(
                    "MCP server already exists", status=409, code="mcp_server_exists"
                )
            name = explicit_name
        else:
            name = self._derive_package_server_name(package, existing_servers)

        require_storage_growth()
        result = self.apply_brain_package(
            agent_id,
            name,
            package,
            "",
            trusted,
            args=args,
            env_names=list(env_values.keys()),
            env_values=env_values,
        )
        return {
            "name": name,
            "package": package,
            "status": result["status"],
            "chat_status": result["chat_status"],
            "missing_env": result["missing_env"],
        }

    def approve_imported(
        self, agent_id: str, name: str, body: Mapping[str, Any], trusted: Any = None
    ) -> dict[str, Any]:
        """Explicitly approve a quarantined or modified imported MCP server by digest."""
        from ..integrations.extension_imports import (
            approvable_name,
            approve_imported_mcp_server,
            mcp_server_digest,
            pending_imports,
            stage_imports,
        )

        self._require_organization_grant(agent_id, trusted)
        server_name = str(name or "").strip()
        digest = str(body.get("digest") or "").strip() if isinstance(body, Mapping) else ""
        if server_name != name or not approvable_name(server_name) or not digest:
            raise ServiceError(
                "Server name and approval digest are required",
                status=422,
                code="invalid_mcp_config",
            )
        with self._mutation_gate(agent_id):
            if self.agents._agent_name(agent_id) != agent_id:
                raise ServiceError("Agent not found", status=404, code="agent_not_found")
            profile = self.profile_path(agent_id)
            config = read_config(profile)
            saved = config.get("mcp_servers") or {}
            if not isinstance(saved, dict):
                raise ServiceError(
                    "Invalid MCP configuration", status=409, code="invalid_mcp_config"
                )
            pending = pending_imports(profile, saved)
            if server_name not in pending:
                raise ServiceError("Imported MCP server not found", status=404, code="not_found")
            server = pending[server_name]
            if not isinstance(server, dict) or mcp_server_digest(server) != digest:
                raise ServiceError(
                    "Imported MCP server digest mismatch",
                    status=409,
                    code="mcp_digest_mismatch",
                )
            if "command" in server:
                raise ServiceError(
                    "Stdio MCP imports from archives are not supported",
                    status=422,
                    code="mcp_import_stdio_unsupported",
                )
            from urllib.parse import urlsplit

            raw_url = server.get("url")
            parsed = (
                urlsplit(raw_url.strip()) if isinstance(raw_url, str) and raw_url.strip() else None
            )
            if parsed is None or not parsed.scheme or not parsed.netloc:
                raise ServiceError(
                    "Imported MCP server is missing an endpoint",
                    status=422,
                    code="mcp_import_needs_endpoint",
                )
            # Validate the exact declaration before publishing it. Do not merge
            # masked values, normalize it, or approve any sibling in the profile.
            from ..integrations.extension_policy import load_state, save_state, update_config
            from ..integrations.mcp import MCPIntegrationMixin

            MCPIntegrationMixin._validated_mcp_servers({server_name: server})
            existing = saved.get(server_name)
            if server_name in MCPIntegrationMixin._catalog_mcp_names(profile) or (
                isinstance(existing, dict) and existing.get("xnobrain_plugin_shadow")
            ):
                raise ServiceError("Managed MCP server", status=409, code="mcp_server_managed")
            self._snapshot_config(agent_id, profile)
            active = stage_imports(profile, saved)
            active[server_name] = copy.deepcopy(server)

            def _mutate(current: dict[str, Any]) -> None:
                current["mcp_servers"] = copy.deepcopy(active)

            # A failed publication keeps native chat blocked by quarantine.
            # The worker only ever sees the exact explicitly authorized config.
            update_config(profile, _mutate, preserve_mcp=False, normalize_router=False)
            approve_imported_mcp_server(profile, server_name, server)
            state = load_state(profile)
            revs = state.setdefault("custom_mcp_revisions", {})
            revs[server_name] = int(revs.get(server_name, 0)) + 1
            state["revision"] = int(state.get("revision", 1)) + 1
            save_state(profile, state)
            self.repository.atomic_json(profile / "mcp.json", {"servers": active})
            return {
                "agent_id": agent_id,
                "name": server_name,
                "digest": digest,
                "approved": True,
            }

    def dismiss_imported(self, agent_id: str, name: str, trusted: Any = None) -> dict[str, Any]:
        """Dismiss a pending imported MCP server without approving it."""
        from ..integrations.extension_imports import (
            approvable_name,
            dismiss_imported_mcp_server,
            pending_imports,
        )
        from ..integrations.extension_policy import update_config

        self._require_organization_grant(agent_id, trusted)
        server_name = str(name or "").strip()
        if server_name != name or not approvable_name(server_name):
            raise ServiceError(
                "Invalid imported MCP server name",
                status=422,
                code="invalid_mcp_config",
            )
        with self._mutation_gate(agent_id):
            if self.agents._agent_name(agent_id) != agent_id:
                raise ServiceError("Agent not found", status=404, code="agent_not_found")
            profile = self.profile_path(agent_id)
            config = read_config(profile)
            saved = config.get("mcp_servers") or {}
            if not isinstance(saved, dict):
                raise ServiceError(
                    "Invalid MCP configuration", status=409, code="invalid_mcp_config"
                )
            removed_quarantine = dismiss_imported_mcp_server(profile, server_name)
            removed_legacy = server_name in pending_imports(profile, saved) and server_name in saved
            if not removed_quarantine and not removed_legacy:
                raise ServiceError("Imported MCP server not found", status=404, code="not_found")
            if removed_legacy:
                self._snapshot_config(agent_id, profile)

                def _mutate(current: dict[str, Any]) -> None:
                    servers = current.get("mcp_servers")
                    if isinstance(servers, dict):
                        servers.pop(server_name, None)
                        if not servers:
                            current.pop("mcp_servers", None)

                update_config(profile, _mutate, preserve_mcp=False, normalize_router=False)
            return {
                "agent_id": agent_id,
                "name": server_name,
                "dismissed": True,
            }

    @contextmanager
    def _mutation_gate(self, agent_id: str):
        try:
            with lifecycle_gate(self.repository.data_dir, self.agents._agent_name(agent_id)):
                yield
        except AgentAPIError as exc:
            raise ServiceError(str(exc), status=exc.status, code=exc.code) from exc
        except StoreError as error:
            if error.code == "custom_page_jobs_active":
                raise ServiceError(
                    "Agent has an active run", status=409, code="agent_busy"
                ) from error
            raise

    def _update_under_lifecycle(self, agent_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        servers = body.get("servers", {})
        if not isinstance(servers, Mapping):
            raise ServiceError("servers must be an object")
        profile = self.profile_path(agent_id)
        merged_servers = copy.deepcopy(dict(servers))
        for server in merged_servers.values():
            if not isinstance(server, dict) or not server.get("xnobrain_connection_id"):
                continue
            connection_id = str(server["xnobrain_connection_id"])
            url = server.get("url")
            if not isinstance(url, str) or not url.startswith("https://") or not connection_id:
                raise ServiceError(
                    "Invalid MCP proxy configuration", status=422, code="invalid_mcp_config"
                )
            server.pop("headers", None)  # merged_servers is a deep copy
        self._snapshot_config(agent_id, profile)
        result = self.agents.update_mcp(agent_id, merged_servers)
        self.repository.atomic_json(
            profile / "mcp.json", {"servers": read_config(profile).get("mcp_servers") or {}}
        )
        return result

    def _snapshot_config(self, agent_id: str, profile: Path) -> None:
        config_path = profile / "config.yaml"
        if config_path.is_symlink():
            raise ServiceError("Unsafe profile config", status=409, code="invalid_profile")
        if not config_path.is_file():
            return
        raw_config = config_path.read_bytes()
        try:
            current_config = yaml.safe_load(raw_config.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ServiceError("Profile config is invalid", code="invalid_profile_config") from exc
        if current_config is not None and not isinstance(current_config, dict):
            raise ServiceError("Profile config is invalid", code="invalid_profile_config")
        self.snapshot(agent_id, "config", "config", raw_config)
