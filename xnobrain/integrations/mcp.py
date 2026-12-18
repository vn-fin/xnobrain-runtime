"""MCP integration methods for the Hermes runtime adapter."""

from pathlib import Path

from . import extension_imports
from .hermes_support import (
    AgentAPIError,
    Any,
    Mapping,
    copy,
    re,
)


class MCPIntegrationMixin:
    @staticmethod
    def _safe_mcp_servers(servers: Mapping[str, Any]) -> dict[str, Any]:
        safe = copy.deepcopy(dict(servers))
        for server in safe.values():
            if not isinstance(server, dict):
                continue
            for field in ("env", "headers"):
                values = server.get(field)
                if not isinstance(values, dict):
                    continue
                server[field] = {
                    str(key): (
                        str(value)
                        if str(value) == ""
                        or re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", str(value))
                        else "***"
                    )
                    for key, value in values.items()
                }
        return safe

    @staticmethod
    def _pending_import_summary(name: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        from urllib.parse import urlsplit

        digest = extension_imports.mcp_server_digest(entry)
        if "command" in entry:
            return {
                "name": name,
                "digest": digest,
                "transport": "stdio",
                "origin": "",
                "status": "stdio_unsupported",
                "approvable": False,
            }
        raw_url = entry.get("url")
        parsed = urlsplit(raw_url.strip()) if isinstance(raw_url, str) and raw_url.strip() else None
        if parsed is None or not parsed.scheme or not parsed.netloc:
            return {
                "name": name,
                "digest": digest,
                "transport": "http",
                "origin": "",
                "status": "needs_endpoint",
                "approvable": False,
            }
        return {
            "name": name,
            "digest": digest,
            "transport": "http",
            "origin": f"{parsed.scheme}://{parsed.netloc}",
            "status": "pending_approval",
            "approvable": True,
        }

    def get_mcp(self, raw_name: Any) -> dict[str, Any]:
        profile_dir = self._require_profile(self._agent_name(raw_name))
        config = self._read_config(profile_dir)
        servers = config.get("mcp_servers")
        visible = (
            {
                name: server
                for name, server in servers.items()
                if not (isinstance(server, dict) and server.get("xnobrain_plugin_shadow"))
            }
            if isinstance(servers, Mapping)
            else {}
        )
        pending = extension_imports.pending_imports(profile_dir, visible)
        return {
            "pending_imports": [
                self._pending_import_summary(name, entry)
                for name, entry in pending.items()
                if isinstance(name, str)
                and extension_imports.approvable_name(name)
                and isinstance(entry, dict)
            ],
            "servers": self._safe_mcp_servers(
                {name: entry for name, entry in visible.items() if name not in pending}
            ),
            "chat_status": self._native_mcp_status(profile_dir, config),
            "missing_env": {
                name: missing
                for name, entry in visible.items()
                if name not in pending and (missing := extension_imports.missing_env_names(entry))
            },
        }

    @staticmethod
    def _native_mcp_status(profile_dir: Any, config: Mapping[str, Any]) -> dict[str, str]:
        """Report how each server behaves in native chat turns, never failing reads."""
        try:
            from .extension_engine import _custom_mcp_servers
            from .extension_policy import load_state
            from .managed_mcp import native_mcp_status

            custom = _custom_mcp_servers(profile_dir, dict(config), load_state(profile_dir))
            return native_mcp_status(profile_dir, custom)
        except Exception:
            return {}

    @staticmethod
    def _validated_mcp_servers(servers: Mapping[str, Any]) -> dict[str, Any]:
        from urllib.parse import urlparse

        def validate_string_map(path: str, value: Any) -> list[str]:
            if not isinstance(value, Mapping):
                return [f"{path} must be an object of string values"]
            return [
                f"{path}.{key} must be a string"
                for key, item in value.items()
                if not isinstance(key, str) or not key.strip() or not isinstance(item, str)
            ]

        def validate_string_list(path: str, value: Any) -> list[str]:
            if not isinstance(value, list):
                return [f"{path} must be an array of non-empty strings"]
            if any(not isinstance(item, str) or not item.strip() for item in value):
                return [f"{path} must contain only non-empty strings"]
            return []

        def validate_mcp_server_entry(name: str, entry: Mapping[str, Any]) -> list[str]:
            issues: list[str] = []
            allowed = {
                "command",
                "args",
                "env",
                "url",
                "headers",
                "enabled",
                "tools",
                "xnobrain_connection_id",
                "xnobrain_platform_id",
            }
            if "command" in entry:
                allowed |= {"idle_timeout_seconds", "lifecycle"}
            for key in entry:
                if key not in allowed:
                    issues.append(f"{name}.{key} is not supported")
            if "xnobrain_connection_id" in entry:
                # Control holds the headers; the entry only names the connection.
                if not re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    str(entry["xnobrain_connection_id"]),
                ):
                    issues.append(f"{name}.xnobrain_connection_id must be a UUID")
                if "headers" in entry or "command" in entry:
                    issues.append(f"{name}.xnobrain_connection_id requires a url without headers")
            if "xnobrain_platform_id" in entry:
                # An XNO-hosted server; Control injects its credential.
                if not re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", str(entry["xnobrain_platform_id"])
                ):
                    issues.append(f"{name}.xnobrain_platform_id must be a catalog ID")
                if "headers" in entry or "command" in entry or "xnobrain_connection_id" in entry:
                    issues.append(f"{name}.xnobrain_platform_id requires a url without headers")

            if "enabled" in entry and not isinstance(entry["enabled"], bool):
                issues.append(f"{name}.enabled must be a boolean")

            command = entry.get("command")
            url = entry.get("url")
            has_command = isinstance(command, str) and bool(command.strip())
            has_url = isinstance(url, str) and bool(url.strip())
            if has_command == has_url:
                issues.append(f"{name} must define exactly one non-empty command or url")
            elif "command" in entry and not has_command:
                issues.append(f"{name}.command must be a non-empty string")
            elif has_url:
                try:
                    parsed = urlparse(url)
                    absolute = parsed.scheme in {"http", "https"} and bool(parsed.netloc)
                except ValueError:
                    absolute = False
                if not absolute:
                    issues.append(f"{name}.url must be an absolute HTTP(S) URL")
            if "url" in entry and not isinstance(url, str):
                issues.append(f"{name}.url must be a non-empty string")
            if "args" in entry:
                issues.extend(validate_string_list(f"{name}.args", entry["args"]))
            for field in ("env", "headers"):
                if field in entry:
                    issues.extend(validate_string_map(f"{name}.{field}", entry[field]))
            idle_values = []
            if "idle_timeout_seconds" in entry and "command" in entry:
                idle_values.append((f"{name}.idle_timeout_seconds", entry["idle_timeout_seconds"]))
            if "lifecycle" in entry and "command" in entry:
                lifecycle = entry["lifecycle"]
                if not isinstance(lifecycle, Mapping):
                    issues.append(f"{name}.lifecycle must be an object")
                else:
                    for key in lifecycle:
                        if key != "idle_timeout_seconds":
                            issues.append(f"{name}.lifecycle.{key} is not supported")
                    if "idle_timeout_seconds" in lifecycle:
                        idle_values.append(
                            (
                                f"{name}.lifecycle.idle_timeout_seconds",
                                lifecycle["idle_timeout_seconds"],
                            )
                        )
            for path, value in idle_values:
                # Matches managed_mcp's stdio idle stop: whole seconds, at most one day.
                if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 86400:
                    issues.append(f"{path} must be an integer between 1 and 86400")
            if "tools" in entry:
                tools = entry["tools"]
                if not isinstance(tools, Mapping):
                    issues.append(f"{name}.tools must be an object")
                else:
                    for key in tools:
                        if key not in {"include", "exclude"}:
                            issues.append(f"{name}.tools.{key} is not supported")
                    for key in ("include", "exclude"):
                        if key in tools:
                            issues.extend(validate_string_list(f"{name}.tools.{key}", tools[key]))
            return issues

        cleaned = copy.deepcopy(dict(servers))
        issues: list[str] = []
        for server_name, server in cleaned.items():
            if not isinstance(server_name, str) or not server_name.strip():
                issues.append("MCP server names must be non-empty strings")
                continue
            if not isinstance(server, dict):
                issues.append(f"Server {server_name!r} must be an object")
                continue
            issues.extend(validate_mcp_server_entry(server_name, server))
        if issues:
            raise AgentAPIError(
                "; ".join(issues),
                code="invalid_mcp_config",
            )

        return cleaned

    def update_mcp(self, raw_name: Any, servers: Mapping[str, Any]) -> dict[str, Any]:
        profile_dir = self._require_profile(self._agent_name(raw_name))
        cleaned = self._validated_mcp_servers(servers)
        config = self._read_config(profile_dir)
        existing = config.get("mcp_servers") or {}
        # GET masks literal env/header values as "***"; a stdio server echoing it back
        # keeps the saved value. Anything else masked has nothing to restore.
        stale: list[str] = []
        for server_name, server in cleaned.items():
            saved = existing.get(server_name) if isinstance(existing, Mapping) else None
            if isinstance(saved, dict) and "enabled" in saved:
                server.setdefault("enabled", saved["enabled"])
            for field in ("env", "headers"):
                values = server.get(field)
                if not isinstance(values, dict):
                    continue
                for key, value in values.items():
                    if value != "***":
                        continue
                    kept = saved.get(field) if isinstance(saved, Mapping) else None
                    if (
                        "command" in server
                        and isinstance(saved, Mapping)
                        and "command" in saved
                        and isinstance(kept, Mapping)
                        and isinstance(kept.get(key), str)
                    ):
                        values[key] = kept[key]
                    else:
                        stale.append(f"{server_name}.{field}.{key}")
        if stale:
            raise AgentAPIError(
                "Hidden value (***) has no saved counterpart; enter the value again: "
                + ", ".join(stale),
                code="invalid_mcp_config",
            )
        # Plugin shadows are hidden from get_mcp, so keep them and only refuse overwrites.
        shadows = (
            {
                name: server
                for name, server in existing.items()
                if isinstance(server, dict) and server.get("xnobrain_plugin_shadow")
            }
            if isinstance(existing, Mapping)
            else {}
        )
        if any(name in shadows for name in cleaned):
            raise AgentAPIError(
                "Plugin managed MCP entries cannot be edited",
                status=422,
                code="mcp_server_managed",
            )
        managed_names = self._catalog_mcp_names(profile_dir)
        if any(name in managed_names for name in cleaned):
            raise AgentAPIError(
                "Managed MCP entries cannot be edited",
                status=422,
                code="mcp_server_managed",
            )
        cleaned.update(shadows)
        if isinstance(existing, Mapping):
            cleaned.update((name, existing[name]) for name in managed_names if name in existing)
        return self._save_mcp_config(raw_name, profile_dir, config, cleaned)

    def mutate_mcp(self, raw_name: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        profile_dir = self._require_profile(self._agent_name(raw_name))
        config = self._read_config(profile_dir)
        servers = config.get("mcp_servers")
        if servers is not None and not isinstance(servers, dict):
            raise AgentAPIError("Profile MCP config is invalid", code="invalid_mcp_config")
        servers = copy.deepcopy(servers or {})
        name = body["name"]
        current = servers.get(name)
        if name in self._catalog_mcp_names(profile_dir) or (
            isinstance(current, dict) and current.get("xnobrain_plugin_shadow")
        ):
            raise AgentAPIError(
                "Managed MCP entries cannot be edited", status=422, code="mcp_server_managed"
            )
        action = body["action"]
        pending = extension_imports.load_imported_mcp_servers(profile_dir)["servers"]
        if action == "create":
            if name in pending:
                raise AgentAPIError(
                    "MCP server name has a pending import",
                    status=409,
                    code="mcp_name_pending",
                )
            if name in servers:
                raise AgentAPIError(
                    "MCP server already exists", status=409, code="mcp_server_exists"
                )
            entry = body["server"]
            if not entry["url"].startswith("https://"):
                raise AgentAPIError("MCP server URL must use HTTPS", code="invalid_mcp_config")
            servers.update(self._validated_mcp_servers({name: entry}))
        elif action == "set_enabled":
            if not isinstance(current, dict):
                raise AgentAPIError("MCP server not found", status=404, code="mcp_server_not_found")
            current["enabled"] = body["enabled"]
        elif name not in servers:
            return self.get_mcp(raw_name)
        else:
            del servers[name]
        return self._save_mcp_config(raw_name, profile_dir, config, servers)

    @staticmethod
    def _catalog_mcp_names(profile_dir: Path) -> set[str]:
        from .extension_policy import load_state

        return {
            name
            for record in load_state(profile_dir).get("mcp", {}).values()
            if isinstance(record, dict) and isinstance(name := record.get("server_name"), str)
        }

    def _save_mcp_config(
        self,
        raw_name: Any,
        profile_dir: Path,
        config: dict[str, Any],
        servers: dict[str, Any],
        *,
        approved_chat_target: str | None = None,
    ) -> dict[str, Any]:
        from .extension_policy import _write_config_atomic, load_state, save_state, update_config

        previous_servers = copy.deepcopy(config.get("mcp_servers") or {})
        if approved_chat_target:
            changed_names = {
                key
                for key in previous_servers.keys() | servers.keys()
                if previous_servers.get(key) != servers.get(key)
            }
            if changed_names - {approved_chat_target} or (
                extension_imports.filter_imported_mcp_servers(profile_dir, servers) != servers
            ):
                raise AgentAPIError("MCP config changed", status=409, code="mcp_server_changed")
            staged = servers
        else:
            staged = extension_imports.stage_imports(profile_dir, servers)

        def _mutate(current: dict[str, Any]) -> None:
            if staged:
                current["mcp_servers"] = copy.deepcopy(staged)
            else:
                current.pop("mcp_servers", None)

        if approved_chat_target:
            # The chat holds a shared execution lease. The caller already holds
            # config_gate and has checked the exact revision of one non-imported target.
            draft = copy.deepcopy(config)
            _mutate(draft)
            _write_config_atomic(profile_dir, draft, normalize_router=False)
        else:
            update_config(profile_dir, _mutate, preserve_mcp=False, normalize_router=False)
        catalog_names = self._catalog_mcp_names(profile_dir)
        state = load_state(profile_dir)
        revs = state.setdefault("custom_mcp_revisions", {})
        approvals = state.get(extension_imports.APPROVAL_KEY)
        changed = False
        all_names = (set(previous_servers) | set(staged)) - catalog_names
        for server_name in all_names:
            old_entry = previous_servers.get(server_name)
            new_entry = staged.get(server_name)
            if (isinstance(old_entry, dict) and old_entry.get("xnobrain_plugin_shadow")) or (
                isinstance(new_entry, dict) and new_entry.get("xnobrain_plugin_shadow")
            ):
                continue
            if old_entry != new_entry:
                revs[server_name] = int(revs.get(server_name, 0)) + 1
                changed = True
                installed = state.get("brain_mcp_packages")
                if server_name == approved_chat_target and new_entry is not None:
                    state.setdefault("brain_mcp_packages", {})[server_name] = (
                        extension_imports.brain_package_digest(new_entry)
                    )
                elif isinstance(installed, dict) and server_name in installed:
                    if not isinstance(new_entry, dict) or installed[
                        server_name
                    ] != extension_imports.brain_package_digest(new_entry):
                        installed.pop(server_name, None)
                if new_entry is None and isinstance(approvals, dict):
                    approvals.pop(server_name, None)
        if changed:
            state["revision"] = int(state.get("revision", 1)) + 1
            save_state(profile_dir, state)
        return self.get_mcp(raw_name)
