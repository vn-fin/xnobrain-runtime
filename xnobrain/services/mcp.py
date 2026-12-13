"""MCP server configuration service."""

import copy
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import yaml

from ..integrations import AgentAPIError, AgentManager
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
            result = self.agents.mutate_mcp(agent_id, body)
            if body.get("action") != "delete" and isinstance(body.get("name"), str):
                self._approve_imported_servers(profile, names=(body["name"],))
            return result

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
        before = self._saved_servers(profile)
        self._snapshot_config(agent_id, profile)
        result = self.agents.update_mcp(agent_id, merged_servers)
        self.repository.atomic_json(profile / "mcp.json", {"servers": merged_servers})
        saved = self._saved_servers(profile)
        from ..integrations.extension_imports import load_imported_mcp_servers

        quarantined = load_imported_mcp_servers(profile)["servers"]
        changed_names = [
            name
            for name, server in saved.items()
            if before.get(name) != server or name in quarantined
        ]
        self._approve_imported_servers(profile, names=changed_names)
        return result

    @staticmethod
    def _saved_servers(profile: Path) -> dict[str, Any]:
        config_path = profile / "config.yaml"
        if config_path.is_symlink() or not config_path.is_file():
            return {}
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        servers = config.get("mcp_servers") if isinstance(config, dict) else None
        return servers if isinstance(servers, dict) else {}

    def _approve_imported_servers(
        self, profile: Path, *, names: Iterable[str] | None = None
    ) -> None:
        """Bind this explicit destination save to the exact servers it wrote."""
        from ..integrations.extension_imports import approve_imported_mcp_servers

        saved = self._saved_servers(profile)
        if names is not None:
            allowed = set(names)
            saved = {name: server for name, server in saved.items() if name in allowed}
        approve_imported_mcp_servers(profile, saved)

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
