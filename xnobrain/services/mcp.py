"""MCP server configuration service."""

import copy
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

from ..integrations import AgentAPIError, AgentManager
from ..integrations.extension_policy import read_config
from ..repositories import FileRepository, StoreError
from ..repositories.custom_page_locks import lifecycle_gate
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
