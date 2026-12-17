"""External action gating, tool invocation tracking, and post-approval delivery (W4.2)."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..integrations.project_document_tools import READ_ONLY_TOOL_NAMES, TOOLSET_NAME
from ..models.workflow_execution import (
    DeliveryApprovalCommand,
    DeliveryReconciliationRequest,
    ToolCategory,
)
from ..repositories.workflow_execution import WorkflowExecutionRepository
from .base import ServiceError, iso

DENY_ALL_TOOLSET_SENTINEL = "__xnobrain_deny_all__"

_EXTERNAL_SEND_PATTERNS = (
    re.compile(r"(^|[:._-])(send|publish|broadcast|dispatch|notify|post)([:._-]|$)"),
    re.compile(r"(^|[:._-])(email|mail|smtp|gmail|outlook|webhook)([:._-]|$)"),
    re.compile(
        r"(^|[:._-])(channel|channels|zalo|telegram|slack|discord|whatsapp|wecom|feishu)([:._-]|$)"
    ),
)

_FETCH_PATTERNS = (
    re.compile(
        r"(^|[:._-])(read|get|list|search|fetch|query|lookup|browse|web|crawl|find|inspect)([:._-]|$)"
    ),
)

_UNGATEABLE_TOOLSET_PATTERNS = (
    re.compile(r"^ungated[:._-]"),
    re.compile(r"^raw_external[:._-]"),
    re.compile(r"^unverified_channel[:._-]"),
)

_GENERAL_PURPOSE_BYPASS_EXACT = frozenset(
    {
        "all",
        "*",
        "terminal",
        "shell",
        "bash",
        "sh",
        "zsh",
        "cmd",
        "powershell",
        "exec",
        "run_command",
        "process",
        "process_manage",
        "code_execution",
        "execute_code",
        "python",
        "repl",
        "eval",
        "browser",
        "browser_exec",
        "browser_cdp",
        "browser_dialog",
        "browser_vault",
        "computer_use",
        "delegation",
        "delegate",
        "delegate_task",
        "subagent",
        "spawn_agent",
        "cron",
        "cronjob",
        "cronjob_manage",
        "schedule",
        "scheduled_task",
        "connections",
        "manage_connections",
        "debugging",
        "coding",
        "http",
        "http_request",
        "http_post",
        "curl",
        "wget",
        "api_call",
        "fetch_post",
        "mcp",
        "integration_connect",
        "channel_connect",
        "channel_bots",
        "zalo",
        "zalo_bot",
    }
)

_GENERAL_PURPOSE_BYPASS_PATTERNS = (
    re.compile(r"^hermes-(?!webhook$)[a-z0-9_-]+$"),
    re.compile(r"^browser[:._-]"),
    re.compile(
        r"(^|[:._-])(terminal|shell|bash|execute_code|code_execution|computer_use)([:._-]|$)"
    ),
    re.compile(r"(^|[:._-])(delegate_task|delegation|subagent|cronjob|cronjob_manage)([:._-]|$)"),
    re.compile(r"(^|[:._-])(manage_connections|http_post|http_request|curl|wget)([:._-]|$)"),
)

_SAFE_TOOLSET_EXPANSIONS: dict[str, frozenset[str]] = {
    "web": frozenset({"web_search", "web_extract"}),
    "search": frozenset({"web_search"}),
    "x_search": frozenset({"x_search"}),
    "vision": frozenset({"vision_analyze"}),
    "file": frozenset({"read_file", "write_file", "patch", "search_files", "list_files"}),
    "todo": frozenset({"todo", "todo_list"}),
    "skills": frozenset({"skills_list", "skill_view"}),
    "session_search": frozenset({"session_search"}),
    "xnobrain_workflow_mcp_read": frozenset(),
    TOOLSET_NAME: READ_ONLY_TOOL_NAMES | frozenset(
        {
            "project_documents_list",
            "project_documents_search",
            "project_documents_read",
            "project_documents_cite",
            "list_project_documents",
            "search_project_documents",
            "read_project_document",
            "cite_project_document",
        }
    ),
}

DEFAULT_TEST_RUN_TOOLSETS: tuple[str, ...] = (
    "web",
    "file",
    "terminal",
    "code_execution",
    "vision",
    "skills",
    "todo",
    "session_search",
)

_TEST_RUN_TOOLSET_EXPANSIONS: dict[str, frozenset[str]] = {
    "terminal": frozenset({"terminal", "process"}),
    "code_execution": frozenset({"execute_code"}),
}

_TEST_RUN_BLOCKED_EXACT = frozenset(
    {
        "all",
        "*",
        "delegation",
        "delegate",
        "delegate_task",
        "subagent",
        "spawn_agent",
        "cron",
        "cronjob",
        "cronjob_manage",
        "schedule",
        "scheduled_task",
        "connections",
        "manage_connections",
        "integration_connect",
        "channel_connect",
        "channel_bots",
        "zalo",
        "zalo_bot",
        "computer_use",
        "browser_vault",
        "browser_cdp",
        "browser_dialog",
        "mcp",
    }
)

_TEST_RUN_BLOCKED_PATTERNS = (
    re.compile(r"^hermes-(?!webhook$)[a-z0-9_-]+$"),
    re.compile(
        r"(^|[:._-])(delegate_task|delegation|subagent|cronjob|cronjob_manage|computer_use|manage_connections)([:._-]|$)"
    ),
)

_TARGET_ARG_KEYS = (
    "to",
    "recipient",
    "recipients",
    "cc",
    "bcc",
    "channel",
    "channel_id",
    "chat_id",
    "thread_id",
    "room_id",
    "group_id",
    "user_id",
    "phone",
    "email",
    "address",
    "webhook_url",
    "url",
    "endpoint",
    "destination",
    "target",
    "workspace_id",
)

_CONNECTION_ARG_KEYS = (
    "mcp_connection_id",
    "connection_id",
    "channel_account_id",
    "account_id",
    "bot_id",
    "connector_id",
    "mcp_server",
    "server",
)

_FILE_ARG_KEYS = (
    "files",
    "attachments",
    "file_paths",
    "documents",
    "media",
    "artifact_digests",
    "file_digests",
)

_SECRET_ARG_KEY_PATTERN = re.compile(
    r"(^|_)(secret|token|password|passwd|api_key|apikey|authorization|cookie|private_key)($|_)",
    re.IGNORECASE,
)


class DeliveryUnconfirmedError(Exception):
    """Raised when an external destination did not confirm receipt (e.g. timeout)."""

    def __init__(self, message: str = "external destination did not confirm receipt"):
        super().__init__(message)


def is_external_send_tool(name: str) -> bool:
    """Return True if a tool or toolset name represents an outbound/external send action."""
    normalized = str(name or "").strip().casefold()
    if not normalized:
        return False
    return any(pattern.search(normalized) for pattern in _EXTERNAL_SEND_PATTERNS)


def is_general_purpose_bypass_tool(name: str) -> bool:
    """Return True if a tool/toolset can bypass test isolation or review gating."""
    normalized = str(name or "").strip().casefold()
    if not normalized:
        return False
    if normalized in _GENERAL_PURPOSE_BYPASS_EXACT:
        return True
    return any(pattern.search(normalized) for pattern in _GENERAL_PURPOSE_BYPASS_PATTERNS)


def is_test_run_blocked_tool(name: str) -> bool:
    """Return True if a tool/toolset stays blocked during draft test runs."""
    normalized = str(name or "").strip().casefold()
    if not normalized:
        return False
    if normalized in _TEST_RUN_BLOCKED_EXACT:
        return True
    return any(pattern.search(normalized) for pattern in _TEST_RUN_BLOCKED_PATTERNS)


_PLATFORM_MCP_CATALOG_PREFIXES = (
    "xno-data:",
    "xno_data:",
    "xno-financial-statements:",
    "xno_financial_statements:",
)


def is_platform_mcp_catalog_ref(name: str) -> bool:
    """Return True for a step reference to a platform MCP catalog tool, not a toolset."""
    normalized = str(name or "").strip().casefold()
    return normalized.startswith(_PLATFORM_MCP_CATALOG_PREFIXES)


def is_ungateable_external_toolset(name: str) -> bool:
    """Return True if a toolset cannot be reliably gated by Runtime before approval."""
    normalized = str(name or "").strip().casefold()
    if not normalized:
        return False
    return any(pattern.search(normalized) for pattern in _UNGATEABLE_TOOLSET_PATTERNS)


def classify_tool_category(name: str) -> ToolCategory:
    """Classify an actually invoked tool into fetch, process, or external_send (WM-02)."""
    normalized = str(name or "").strip().casefold()
    if is_external_send_tool(normalized):
        return "external_send"
    if any(pattern.search(normalized) for pattern in _FETCH_PATTERNS):
        return "fetch"
    return "process"


def effective_result_review_required(
    *,
    result_review: str | None,
    org_result_review_required: bool,
    has_external_actions: bool,
) -> bool:
    """Resolve the stricter policy between org and workflow version (WR-01).

    - ``required`` always requires per-result approval.
    - ``inherit`` enforces ``org_result_review_required`` and never downgrades it.
    - If external actions are present and policy is missing/unknown, fail closed (True).
    """
    policy = str(result_review or "").strip().casefold()
    if policy == "required":
        return True
    if policy == "inherit":
        return bool(org_result_review_required)
    return bool(org_result_review_required or has_external_actions)


def workflow_has_external_actions(
    workflow_steps: list[Mapping[str, Any]],
    *,
    external_actions: list[Mapping[str, Any]] | None = None,
) -> bool:
    """Detect whether a workflow declares or configures any external send actions."""
    if external_actions:
        return True
    for step in workflow_steps:
        for tool in step.get("allowed_tools") or []:
            if is_external_send_tool(str(tool)):
                return True
    return False


def validate_workflow_gating_support(
    workflow_steps: list[Mapping[str, Any]],
    *,
    result_review: str | None,
    org_result_review_required: bool,
    external_actions: list[Mapping[str, Any]] | None = None,
) -> bool:
    """Validate pre-run/pre-activation gating support (WR-01).

    Returns whether per-result review is required. Raises ``ServiceError`` with
    ``code="external_action_gating_unsupported"`` if any step uses an ungateable
    external toolset when gating is required.
    """
    has_external = workflow_has_external_actions(workflow_steps, external_actions=external_actions)
    require_review = effective_result_review_required(
        result_review=result_review,
        org_result_review_required=org_result_review_required,
        has_external_actions=has_external,
    )
    if require_review or has_external:
        for step in workflow_steps:
            for tool in step.get("allowed_tools") or []:
                if is_ungateable_external_toolset(str(tool)):
                    raise ServiceError(
                        "Workflow requires external action gating that Runtime cannot enforce",
                        status=422,
                        code="external_action_gating_unsupported",
                    )
    return require_review


def filter_toolsets_for_execution(
    toolsets: list[str] | None,
    *,
    is_test_run: bool,
    require_result_review: bool,
    allow_scoped_mcp: bool = False,
) -> tuple[list[str], list[str]]:
    """Strip external send and general-purpose bypass toolsets in test/review runs (W4.2).

    An empty returned ``allowed`` list means **deny all tools**; callers must
    never fall back to unrestricted profile defaults when ``allowed`` is empty.
    """
    if not toolsets:
        return [], []
    if not is_test_run and not require_result_review:
        return [str(tool) for tool in toolsets if str(tool).strip()], []
    allowed: list[str] = []
    blocked: list[str] = []
    is_blocked_general = (
        is_general_purpose_bypass_tool if require_result_review else is_test_run_blocked_tool
    )
    for raw_tool in toolsets:
        tool = str(raw_tool).strip()
        if not tool:
            continue
        lower = tool.casefold()
        if lower == "xnobrain_workflow_mcp_read" or lower.startswith("xno_mcp__"):
            if allow_scoped_mcp and not is_external_send_tool(tool) and not is_blocked_general(tool):
                allowed.append(tool)
            else:
                blocked.append(tool)
            continue
        if (
            is_external_send_tool(tool)
            or is_ungateable_external_toolset(tool)
            or is_blocked_general(tool)
        ):
            blocked.append(tool)
        else:
            allowed.append(tool)
    return allowed, blocked


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _normalize_sha256_digest(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("sha256:"):
        return text
    return f"sha256:{text}"


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if _SECRET_ARG_KEY_PATTERN.search(key_str):
                cleaned[key_str] = "[redacted]"
            else:
                cleaned[key_str] = _sanitize_value(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_value(item) for item in value]
    return value


def extract_action_connection_id(
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    mcp_connection_id: str | None = None,
    mcp_server: str | None = None,
) -> tuple[str | None, str | None]:
    """Extract (connection_id, mcp_server) from explicit metadata or invocation args."""
    conn = str(mcp_connection_id or "").strip() or None
    server = str(mcp_server or "").strip() or None
    if isinstance(arguments, Mapping):
        for key in _CONNECTION_ARG_KEYS:
            val = arguments.get(key)
            if isinstance(val, str) and val.strip():
                if key in {"mcp_server", "server"}:
                    server = server or val.strip()
                else:
                    conn = conn or val.strip()
    if not server and ":" in tool_name:
        prefix = tool_name.split(":", 1)[0].strip()
        if prefix and prefix != tool_name:
            server = prefix
    if not conn and server:
        conn = server
    return conn, server


def extract_action_target(
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    connection_id: str | None = None,
) -> dict[str, Any]:
    """Extract exact target fields from an external send invocation."""
    target: dict[str, Any] = {"tool_name": str(tool_name).strip()}
    if connection_id:
        target["connection_id"] = str(connection_id).strip()
    if isinstance(arguments, Mapping):
        for key in _TARGET_ARG_KEYS:
            if key in arguments and arguments[key] not in (None, "", [], {}):
                target[key] = _sanitize_value(arguments[key])
    return target


def extract_action_files_and_digests(
    arguments: Mapping[str, Any] | None = None,
    *,
    files: list[Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract action-specific immutable files and their SHA-256 digests."""
    raw_items: list[Any] = []
    if isinstance(files, list):
        raw_items.extend(files)
    if isinstance(arguments, Mapping):
        for key in _FILE_ARG_KEYS:
            val = arguments.get(key)
            if isinstance(val, list):
                raw_items.extend(val)
            elif isinstance(val, (Mapping, str)) and val:
                raw_items.append(val)

    immutable_files: list[dict[str, Any]] = []
    digests: set[str] = set()
    seen_entries: set[str] = set()

    for item in raw_items:
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if text.startswith("sha256:"):
                digests.add(text)
                continue
            file_digest: str | None = None
            candidate = Path(text)
            if candidate.is_file():
                try:
                    file_digest = "sha256:" + hashlib.sha256(candidate.read_bytes()).hexdigest()
                except OSError:
                    file_digest = None
            if file_digest is None:
                file_digest = compute_content_digest(text)
            entry = {
                "name": candidate.name or text,
                "path": text,
                "digest": file_digest,
            }
            sig = _canonical_json(entry)
            if sig not in seen_entries:
                seen_entries.add(sig)
                immutable_files.append(entry)
            digests.add(file_digest)
        elif isinstance(item, Mapping):
            raw_digest = (
                item.get("digest")
                or item.get("sha256")
                or item.get("content_digest")
                or item.get("file_digest")
            )
            file_digest = _normalize_sha256_digest(raw_digest)
            if file_digest is None and item.get("content") is not None:
                file_digest = compute_content_digest(str(item["content"]))
            if file_digest is None and item.get("path"):
                candidate = Path(str(item["path"]))
                if candidate.is_file():
                    try:
                        file_digest = "sha256:" + hashlib.sha256(candidate.read_bytes()).hexdigest()
                    except OSError:
                        file_digest = None
            if file_digest is None:
                file_digest = compute_destination_digest(
                    {
                        k: v
                        for k, v in item.items()
                        if k in {"file_id", "version_id", "name", "path", "url"}
                    }
                )
            entry: dict[str, Any] = {"digest": file_digest}
            for field_name in ("file_id", "version_id", "name", "path", "mime_type", "size_bytes"):
                if item.get(field_name) not in (None, ""):
                    entry[field_name] = item[field_name]
            sig = _canonical_json(entry)
            if sig not in seen_entries:
                seen_entries.add(sig)
                immutable_files.append(entry)
            digests.add(file_digest)

    return immutable_files, sorted(digests)


def build_reviewable_action_summary(
    tool_name: str,
    *,
    target: Mapping[str, Any],
    connection_id: str | None,
    payload: Mapping[str, Any],
    files: list[Mapping[str, Any]],
) -> tuple[str, str]:
    """Build (summary, destination_summary) suitable for human review without secrets."""
    target_parts: list[str] = []
    for key in _TARGET_ARG_KEYS:
        val = target.get(key)
        if val not in (None, "", [], {}):
            if isinstance(val, list):
                rendered = ", ".join(str(v) for v in val[:3])
                if len(val) > 3:
                    rendered += f" (+{len(val) - 3})"
            else:
                rendered = str(val)
            target_parts.append(f"{key}={rendered}")
            if len(target_parts) >= 3:
                break
    dest_label = ", ".join(target_parts) if target_parts else str(tool_name)
    if connection_id:
        destination_summary = f"{tool_name} [{connection_id}] -> {dest_label}"
    else:
        destination_summary = f"{tool_name} -> {dest_label}"
    destination_summary = destination_summary[:256]

    preview_text = ""
    for key in ("subject", "title", "text", "message", "body", "content"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            single_line = " ".join(val.strip().split())
            preview_text = f"{key}: {single_line[:120]}"
            break
    summary_parts = [destination_summary]
    if preview_text:
        summary_parts.append(preview_text)
    if files:
        summary_parts.append(f"files={len(files)}")
    summary = " | ".join(summary_parts)[:512]
    return summary, destination_summary


def build_blocked_action_record(
    *,
    action_id: str,
    tool_name: str,
    step_id: str | None = None,
    arguments: Mapping[str, Any] | None = None,
    connection_id: str | None = None,
    mcp_server: str | None = None,
    files: list[Mapping[str, Any]] | None = None,
    is_test_run: bool = False,
) -> dict[str, Any]:
    """Capture an actual blocked external send invocation with immutable binding fields."""
    resolved_conn, resolved_server = extract_action_connection_id(
        tool_name,
        arguments,
        mcp_connection_id=connection_id,
        mcp_server=mcp_server,
    )
    sanitized_payload = _sanitize_value(dict(arguments)) if isinstance(arguments, Mapping) else {}
    target = extract_action_target(tool_name, sanitized_payload, connection_id=resolved_conn)
    dest_digest = compute_destination_digest(target)
    payload_digest = compute_destination_digest(sanitized_payload)
    immutable_files, action_digests = extract_action_files_and_digests(
        sanitized_payload, files=files
    )
    summary, destination_summary = build_reviewable_action_summary(
        tool_name,
        target=target,
        connection_id=resolved_conn,
        payload=sanitized_payload,
        files=immutable_files,
    )
    status = "dry_run" if is_test_run else "blocked"
    return {
        "action_id": str(action_id),
        "tool_name": str(tool_name),
        "step_id": step_id,
        "target": target,
        "destination_digest": dest_digest,
        "target_digest": dest_digest,
        "connection_id": resolved_conn,
        "mcp_connection_id": resolved_conn,
        "mcp_server": resolved_server,
        "payload": sanitized_payload,
        "payload_digest": payload_digest,
        "files": immutable_files,
        "artifact_digests": action_digests,
        "file_digests": action_digests,
        "summary": summary,
        "destination_summary": destination_summary,
        "status": status,
        "captured_at": iso(),
    }


@dataclass
class WorkflowInvocationGate:
    """Invocation-level tool policy and actual blocked-action capture for one stage."""

    run_id: str
    step_id: str | None
    is_test_run: bool
    require_result_review: bool
    allowed_toolsets: tuple[str, ...]
    configured_toolsets: tuple[str, ...]
    scoped_mcp_tools: tuple[str, ...] = ()
    deny_all: bool = False
    invocations: list[dict[str, Any]] = field(default_factory=list)
    blocked_actions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def policy_active(self) -> bool:
        return bool(self.is_test_run or self.require_result_review or self.deny_all or self.scoped_mcp_tools)

    def _allowed_tool_names(self) -> frozenset[str]:
        expanded: set[str] = set()
        for raw in self.allowed_toolsets:
            norm = str(raw or "").strip().casefold()
            if not norm or norm == DENY_ALL_TOOLSET_SENTINEL:
                continue
            expanded.add(norm)
            expanded.update(_SAFE_TOOLSET_EXPANSIONS.get(norm, ()))
            if self.is_test_run and not self.require_result_review:
                expanded.update(_TEST_RUN_TOOLSET_EXPANSIONS.get(norm, ()))
        for raw in self.scoped_mcp_tools:
            norm = str(raw or "").strip().casefold()
            if norm.startswith("xno_mcp__"):
                expanded.add(norm)
        return frozenset(expanded)

    def is_tool_allowed(self, tool_name: str) -> bool:
        normalized = str(tool_name or "").strip().casefold()
        if not normalized:
            return False
        if normalized.startswith("xno_mcp__"):
            allowed_mcp = {str(t).strip().casefold() for t in self.scoped_mcp_tools if str(t).strip()}
            if normalized not in allowed_mcp:
                return False
            blocked_general = (
                is_general_purpose_bypass_tool(normalized)
                if self.require_result_review
                else is_test_run_blocked_tool(normalized)
                if self.is_test_run
                else False
            )
            if (
                is_external_send_tool(normalized)
                or is_ungateable_external_toolset(normalized)
                or blocked_general
            ):
                return False
            return True
        if self.require_result_review:
            if (
                is_external_send_tool(normalized)
                or is_ungateable_external_toolset(normalized)
                or is_general_purpose_bypass_tool(normalized)
            ):
                return False
        elif self.is_test_run:
            if (
                is_external_send_tool(normalized)
                or is_ungateable_external_toolset(normalized)
                or is_test_run_blocked_tool(normalized)
            ):
                return False
        if self.deny_all or (not self.allowed_toolsets and not self.scoped_mcp_tools):
            return False
        allowed_names = self._allowed_tool_names()
        if normalized in allowed_names:
            return True
        if ":" in normalized:
            prefix = normalized.split(":", 1)[0].strip()
            prefix_blocked = (
                is_general_purpose_bypass_tool(prefix)
                if self.require_result_review
                else is_test_run_blocked_tool(prefix)
                if self.is_test_run
                else False
            )
            if prefix in allowed_names and not prefix_blocked:
                return True
        return False

    def evaluate_invocation(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        call_id: str | None = None,
        mcp_connection_id: str | None = None,
        mcp_server: str | None = None,
        skill_id: str | None = None,
        files: list[Mapping[str, Any]] | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Evaluate an actual tool invocation before execution; capture if gated."""
        name = str(tool_name or "").strip()
        idx = len(self.invocations)
        resolved_id = str(call_id or f"{self.step_id or 'stage'}:{name or 'unknown'}:{idx}").strip()
        conn_id, resolved_server = extract_action_connection_id(
            name,
            arguments,
            mcp_connection_id=mcp_connection_id,
            mcp_server=mcp_server,
        )
        now = iso()

        if not name:
            return False, {
                "blocked": True,
                "code": "tool_not_allowed",
                "error": "Empty tool name is denied by workflow invocation policy",
            }

        if (self.is_test_run or self.require_result_review) and is_external_send_tool(name):
            action = build_blocked_action_record(
                action_id=resolved_id,
                tool_name=name,
                step_id=self.step_id,
                arguments=arguments,
                connection_id=conn_id,
                mcp_server=resolved_server,
                files=files,
                is_test_run=self.is_test_run,
            )
            self.blocked_actions.append(action)
            self.invocations.append(
                {
                    "id": resolved_id,
                    "name": name,
                    "category": "external_send",
                    "step_id": self.step_id,
                    "skill_id": str(skill_id).strip() if skill_id else None,
                    "mcp_connection_id": action["connection_id"],
                    "mcp_server": action["mcp_server"],
                    "status": action["status"],
                    "occurred_at": now,
                }
            )
            return False, {
                "blocked": True,
                "code": "external_delivery_dry_run"
                if self.is_test_run
                else "external_delivery_requires_approval",
                "status": action["status"],
                "action_id": action["action_id"],
                "destination_digest": action["destination_digest"],
                "summary": action["summary"],
            }

        if (self.require_result_review and (
            is_general_purpose_bypass_tool(name) or is_ungateable_external_toolset(name)
        )) or (
            self.is_test_run
            and not self.require_result_review
            and (is_test_run_blocked_tool(name) or is_ungateable_external_toolset(name))
        ):
            status = "dry_run" if self.is_test_run else "blocked"
            self.invocations.append(
                {
                    "id": resolved_id,
                    "name": name,
                    "category": classify_tool_category(name),
                    "step_id": self.step_id,
                    "skill_id": str(skill_id).strip() if skill_id else None,
                    "mcp_connection_id": conn_id,
                    "mcp_server": resolved_server,
                    "status": status,
                    "occurred_at": now,
                }
            )
            return False, {
                "blocked": True,
                "code": "general_purpose_tool_blocked",
                "status": status,
                "error": (
                    f"Tool '{name}' cannot execute during "
                    + ("test runs" if self.is_test_run else "result-review gated runs")
                ),
            }

        if not self.is_tool_allowed(name):
            status = "dry_run" if self.is_test_run else "blocked"
            self.invocations.append(
                {
                    "id": resolved_id,
                    "name": name,
                    "category": classify_tool_category(name),
                    "step_id": self.step_id,
                    "skill_id": str(skill_id).strip() if skill_id else None,
                    "mcp_connection_id": conn_id,
                    "mcp_server": resolved_server,
                    "status": status,
                    "occurred_at": now,
                }
            )
            return False, {
                "blocked": True,
                "code": "tool_not_allowed",
                "status": status,
                "error": f"Tool '{name}' is denied by workflow invocation policy",
            }

        self.invocations.append(
            {
                "id": resolved_id,
                "name": name,
                "category": classify_tool_category(name),
                "step_id": self.step_id,
                "skill_id": str(skill_id).strip() if skill_id else None,
                "mcp_connection_id": conn_id,
                "mcp_server": resolved_server,
                "status": "succeeded",
                "occurred_at": now,
            }
        )
        return True, None


def build_invocation_gate(
    *,
    run_id: str,
    step_id: str | None,
    configured_tools: list[str] | tuple[str, ...] | None,
    is_test_run: bool,
    require_result_review: bool,
    extra_allowed_tools: list[str] | tuple[str, ...] | None = None,
    scoped_mcp_tools: list[str] | tuple[str, ...] | None = None,
    allow_default_test_tools: bool = False,
) -> WorkflowInvocationGate:
    """Build an invocation-level policy gate for a workflow stage.

    Empty configured tool lists produce ``deny_all=True`` and ``allowed_toolsets=()``.
    """
    scoped_mcp = tuple(
        str(t).strip().casefold()
        for t in (scoped_mcp_tools or ())
        if str(t).strip().casefold().startswith("xno_mcp__")
    )
    configured = tuple(str(t).strip() for t in (configured_tools or []) if str(t).strip())
    # Catalog references such as ``xno-data:vn-index-levels-by-date`` are
    # authorized only through the step's MCP grant (``scoped_mcp_tools``).
    # They are not Hermes toolsets and must never reach ``--toolsets``.
    configured_toolsets = [t for t in configured if not is_platform_mcp_catalog_ref(t)]
    effective_configured = (
        list(DEFAULT_TEST_RUN_TOOLSETS)
        if (
            allow_default_test_tools
            and is_test_run
            and not require_result_review
            and not configured
            and not scoped_mcp
        )
        else configured_toolsets
    )
    allowed_list, _blocked = filter_toolsets_for_execution(
        effective_configured,
        is_test_run=is_test_run,
        require_result_review=require_result_review,
        allow_scoped_mcp=bool(scoped_mcp),
    )
    if extra_allowed_tools:
        extra_allowed, _ = filter_toolsets_for_execution(
            list(extra_allowed_tools),
            is_test_run=is_test_run,
            require_result_review=require_result_review,
            allow_scoped_mcp=bool(scoped_mcp),
        )
        for item in extra_allowed:
            if item not in allowed_list:
                allowed_list.append(item)
    allowed = tuple(allowed_list)
    return WorkflowInvocationGate(
        run_id=str(run_id),
        step_id=step_id,
        is_test_run=bool(is_test_run),
        require_result_review=bool(require_result_review),
        allowed_toolsets=allowed,
        configured_toolsets=configured,
        scoped_mcp_tools=scoped_mcp,
        deny_all=len(allowed) == 0 and len(scoped_mcp) == 0,
    )


def extract_tools_used(
    result: Mapping[str, Any],
    *,
    step_id: str | None = None,
    recorded_invocations: list[Mapping[str, Any]] | None = None,
    is_test_run: bool = False,
) -> list[dict[str, Any]]:
    """Extract only actually invoked tools from a step result or invocation gate (WM-02).

    Never copies configured ``allowed_tools`` into ``tools_used``.
    """
    invocations: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    now = iso()

    def _record_call(raw_call: Mapping[str, Any], index: int) -> None:
        function = raw_call.get("function")
        name = ""
        if isinstance(function, Mapping):
            name = str(function.get("name") or "").strip()
        if not name:
            name = str(raw_call.get("name") or raw_call.get("tool") or "").strip()
        if not name:
            return
        call_id = str(raw_call.get("id") or f"{step_id or 'step'}:{name}:{index}").strip()
        if call_id in seen_ids:
            return
        seen_ids.add(call_id)
        mcp_conn = raw_call.get("mcp_connection_id") or raw_call.get("connection_id")
        mcp_server = raw_call.get("mcp_server")
        if not mcp_server and ":" in name:
            prefix = name.split(":", 1)[0].strip()
            if prefix and prefix != name:
                mcp_server = prefix
        if not mcp_conn and mcp_server:
            mcp_conn = mcp_server
        skill_id = str(raw_call.get("skill_id") or "").strip() or None
        raw_status = str(raw_call.get("status") or "succeeded").strip().casefold()
        status = (
            raw_status
            if raw_status in {"succeeded", "failed", "blocked", "dry_run"}
            else ("dry_run" if is_test_run and is_external_send_tool(name) else "succeeded")
        )
        invocations.append(
            {
                "id": call_id,
                "name": name,
                "category": classify_tool_category(name),
                "step_id": raw_call.get("step_id") or step_id,
                "skill_id": skill_id,
                "mcp_connection_id": str(mcp_conn).strip() if mcp_conn else None,
                "mcp_server": str(mcp_server).strip() if mcp_server else None,
                "status": status,
                "occurred_at": str(raw_call.get("occurred_at") or now),
            }
        )

    if isinstance(recorded_invocations, list):
        for idx, item in enumerate(recorded_invocations):
            if isinstance(item, Mapping):
                _record_call(item, idx)

    direct_calls = result.get("tool_calls")
    if isinstance(direct_calls, list):
        offset = len(invocations)
        for idx, item in enumerate(direct_calls):
            if isinstance(item, Mapping):
                _record_call(item, offset + idx)

    messages = result.get("messages")
    if isinstance(messages, list):
        offset = len(invocations)
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            msg_calls = msg.get("tool_calls")
            if isinstance(msg_calls, list):
                for idx, item in enumerate(msg_calls):
                    if isinstance(item, Mapping):
                        _record_call(item, offset + idx)
                offset += len(msg_calls)

    blocked_invocations = result.get("blocked_invocations")
    if isinstance(blocked_invocations, list):
        offset = len(invocations)
        for idx, item in enumerate(blocked_invocations):
            if isinstance(item, Mapping):
                _record_call(
                    {
                        **item,
                        "status": item.get("status") or ("dry_run" if is_test_run else "blocked"),
                    },
                    offset + idx,
                )

    return invocations


def compute_content_digest(output_text: str) -> str:
    """Compute immutable SHA-256 digest for run output content."""
    return "sha256:" + hashlib.sha256(str(output_text or "").encode("utf-8")).hexdigest()


def compute_destination_digest(destination: Mapping[str, Any] | str | None) -> str:
    """Compute immutable SHA-256 digest for a delivery destination."""
    if isinstance(destination, str):
        canonical = destination.strip()
    elif isinstance(destination, Mapping):
        canonical = json.dumps(destination, sort_keys=True, separators=(",", ":"), default=str)
    else:
        canonical = ""
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _summarize_output_text(output_text: str, *, max_len: int = 2000) -> str:
    collapsed = " ".join(str(output_text or "").strip().split())
    if not collapsed:
        return ""
    return collapsed[:max_len]


def _is_definite_pre_send_service_error(error: ServiceError) -> bool:
    """Return True only for definite non-ambiguous client/validation rejections.

    Timeouts (408), rate limits (429), 5xx, and ambiguous error codes MUST be
    treated as unconfirmed so they require explicit reconciliation and never
    automatically retry.
    """
    status = int(getattr(error, "status", 500) or 500)
    if status < 400 or status >= 500 or status in {408, 429}:
        return False
    code = str(getattr(error, "code", "") or "").strip().casefold()
    if any(token in code for token in ("timeout", "unconfirmed", "uncertain", "in_progress")):
        return False
    return True


def _digests_match(expected: str | None, supplied: str | None) -> bool:
    left = str(expected or "").strip()
    right = str(supplied or "").strip()
    if not left or not right:
        return False
    if left == right:
        return True
    left_norm = left[7:] if left.startswith("sha256:") else left
    right_norm = right[7:] if right.startswith("sha256:") else right
    return bool(left_norm) and left_norm == right_norm


class WorkflowDeliveryGateService:
    """Enforces per-result approval binding, deduplication, and unconfirmed recovery."""

    def __init__(self, repository: WorkflowExecutionRepository, event_sink: Any = None):
        self.repository = repository
        self.event_sink = event_sink

    def record_pending_delivery(
        self,
        *,
        run_id: str,
        workflow_id: str | None,
        workflow_version: int | None,
        output_text: str,
        actions: list[Mapping[str, Any]],
        artifact_digests: list[str] | None = None,
        is_test_run: bool = False,
    ) -> dict[str, Any]:
        """Freeze run output and actual blocked external actions before any send occurs."""
        content_digest = compute_content_digest(output_text)
        frozen_artifacts = sorted(str(item) for item in (artifact_digests or []) if str(item))
        state = self.repository.get_run_state(run_id) or {"run_id": run_id}
        delivery_status = "dry_run" if is_test_run else "blocked"
        pending_actions: list[dict[str, Any]] = []
        all_action_digests: set[str] = set(frozen_artifacts)

        for idx, action in enumerate(actions):
            action_id = str(action.get("action_id") or f"action-{idx + 1}")
            tool_name = str(action.get("tool_name") or "external_send")
            raw_payload = action.get("payload")
            payload = _sanitize_value(dict(raw_payload)) if isinstance(raw_payload, Mapping) else {}
            conn_id, mcp_server = extract_action_connection_id(
                tool_name,
                payload,
                mcp_connection_id=action.get("connection_id") or action.get("mcp_connection_id"),
                mcp_server=action.get("mcp_server"),
            )
            raw_target = action.get("target")
            if isinstance(raw_target, Mapping):
                target = _sanitize_value(dict(raw_target))
            elif action.get("destination") is not None:
                dest_val = action.get("destination")
                target = (
                    _sanitize_value(dict(dest_val))
                    if isinstance(dest_val, Mapping)
                    else {"tool_name": tool_name, "destination": str(dest_val)}
                )
            else:
                target = extract_action_target(tool_name, payload, connection_id=conn_id)
            dest_digest = str(
                action.get("destination_digest")
                or action.get("target_digest")
                or compute_destination_digest(target)
            )
            payload_digest = str(
                action.get("payload_digest") or compute_destination_digest(payload)
            )
            raw_files = action.get("files") if isinstance(action.get("files"), list) else None
            immutable_files, extracted_digests = extract_action_files_and_digests(
                payload if raw_files is None else None,
                files=raw_files,
            )
            # Preserve action-specific immutable digests without clobbering explicit []
            # with unrelated run-level artifacts.
            if "artifact_digests" in action or "file_digests" in action or raw_files is not None:
                explicit_digests = (
                    action.get("artifact_digests")
                    if "artifact_digests" in action
                    else action.get("file_digests")
                )
                merged_action_digests = sorted(
                    {
                        *(
                            d
                            for item in (explicit_digests or [])
                            if (d := _normalize_sha256_digest(item)) is not None
                        ),
                        *extracted_digests,
                    }
                )
            else:
                merged_action_digests = sorted({*extracted_digests, *frozen_artifacts})
            all_action_digests.update(merged_action_digests)

            default_summary, default_dest_summary = build_reviewable_action_summary(
                tool_name,
                target=target,
                connection_id=conn_id,
                payload=payload,
                files=immutable_files,
            )
            summary = str(action.get("summary") or default_summary)[:512]
            destination_summary = str(action.get("destination_summary") or default_dest_summary)[
                :256
            ]

            pending_actions.append(
                {
                    "action_id": action_id,
                    "tool_name": tool_name,
                    "step_id": action.get("step_id"),
                    "target": target,
                    "destination_digest": dest_digest,
                    "target_digest": dest_digest,
                    "connection_id": conn_id,
                    "mcp_connection_id": conn_id,
                    "mcp_server": mcp_server,
                    "payload": payload,
                    "payload_digest": payload_digest,
                    "files": immutable_files,
                    "artifact_digests": merged_action_digests,
                    "file_digests": merged_action_digests,
                    "summary": summary,
                    "destination_summary": destination_summary,
                    "status": delivery_status,
                    "captured_at": str(action.get("captured_at") or iso()),
                }
            )

        result_summary = str(state.get("result_summary") or "").strip() or _summarize_output_text(
            output_text
        )
        state.update(
            {
                "run_id": run_id,
                "workflow_id": workflow_id or state.get("workflow_id"),
                "workflow_version": workflow_version or state.get("workflow_version"),
                "run_kind": "test" if is_test_run else state.get("run_kind"),
                "content_digest": content_digest,
                "result_summary": result_summary,
                "artifact_digests": sorted(all_action_digests),
                "delivery_status": delivery_status,
                "pending_actions": pending_actions,
                "result_ready_at": state.get("result_ready_at") or iso(),
                "updated_at": iso(),
            }
        )
        self.repository.put_run_state(run_id, state)
        return state

    async def execute_approved_delivery(
        self,
        command: DeliveryApprovalCommand | Mapping[str, Any],
        *,
        executor: Callable[[Mapping[str, Any], DeliveryApprovalCommand], Any],
        document_access_verifier: Callable[[Mapping[str, Any]], Any] | None = None,
        permission_verifier: Callable[[DeliveryApprovalCommand], Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a gated external action strictly after verified workflow_result approval.

        Preserves approval decision independently of delivery outcome (WR-02).
        """
        cmd = (
            command
            if isinstance(command, DeliveryApprovalCommand)
            else DeliveryApprovalCommand.model_validate(command)
        )
        if cmd.approval_type != "workflow_result":
            raise ServiceError(
                "Only workflow_result approvals can authorize workflow delivery",
                status=409,
                code="invalid_approval_type",
            )

        run_state = self.repository.get_run_state(cmd.run_id)
        if run_state is None:
            raise ServiceError("workflow run state not found", status=404, code="run_not_found")
        if run_state.get("run_kind") == "test":
            raise ServiceError(
                "Test runs can never execute real external deliveries",
                status=409,
                code="test_run_delivery_forbidden",
            )

        if cmd.decision != "approved":
            run_state["delivery_status"] = "blocked"
            run_state["approval_id"] = cmd.approval_id
            run_state["approval_decision"] = cmd.decision
            run_state["updated_at"] = iso()
            self.repository.put_run_state(cmd.run_id, run_state)
            self._emit_delivery_event(
                run_state,
                event_type="delivery.blocked",
                status="rejected" if cmd.decision == "rejected" else "revision_requested",
                delivery_status="blocked",
                approval_id=cmd.approval_id,
                error_code=f"approval_{cmd.decision}",
            )
            return {
                "run_id": cmd.run_id,
                "action_id": cmd.action_id,
                "approval_id": cmd.approval_id,
                "approval_decision": cmd.decision,
                "delivery_status": "blocked",
                "executed": False,
                "deduplicated": False,
                "error_code": f"approval_{cmd.decision}",
            }

        # Verify immutable binding to workflow_version, content, files, and destination.
        if (
            cmd.workflow_version is not None
            and run_state.get("workflow_version") is not None
            and int(cmd.workflow_version) != int(run_state["workflow_version"])
        ):
            raise ServiceError(
                "Approval workflow version does not match run version",
                status=409,
                code="delivery_binding_mismatch",
            )

        if not _digests_match(run_state.get("content_digest"), cmd.content_digest):
            raise ServiceError(
                "Run content changed after approval; a new approval is required",
                status=409,
                code="delivery_binding_mismatch",
            )

        matches = [
            item
            for item in (run_state.get("pending_actions") or [])
            if str(item.get("action_id")) == cmd.action_id
        ]
        if not matches:
            raise ServiceError(
                "Approved delivery action not found on run",
                status=404,
                code="delivery_action_not_found",
            )

        # The executor consumes the stored objects. Comparing only their saved
        # digest fields would miss a changed recipient or body after approval.
        action = matches[0]
        target = action.get("target")
        payload = action.get("payload")
        if (
            len(matches) != 1
            or not isinstance(target, Mapping)
            or not _digests_match(action.get("destination_digest"), cmd.destination_digest)
            or not _digests_match(compute_destination_digest(target), cmd.destination_digest)
        ):
            raise ServiceError(
                "Delivery destination changed after approval; a new approval is required",
                status=409,
                code="delivery_binding_mismatch",
            )

        if (
            not isinstance(payload, Mapping)
            or not _digests_match(action.get("payload_digest"), cmd.payload_digest)
            or not _digests_match(compute_destination_digest(payload), cmd.payload_digest)
        ):
            raise ServiceError(
                "Delivery payload changed after approval; a new approval is required",
                status=409,
                code="delivery_binding_mismatch",
            )

        expected_artifacts = sorted(
            str(item) for item in (action.get("artifact_digests") or []) if str(item)
        )
        provided_artifacts = sorted(str(item) for item in cmd.artifact_digests if str(item))
        if expected_artifacts != provided_artifacts:
            raise ServiceError(
                "Delivery artifacts changed after approval; a new approval is required",
                status=409,
                code="delivery_binding_mismatch",
            )

        # Approval cannot narrow the set of documents that must be checked
        # or substitute another execution's access binding.
        doc_ctx = run_state.get("document_access_context")
        doc_refs = list(run_state.get("document_references") or [])
        if (cmd.document_access_context is not None and cmd.document_access_context != doc_ctx) or (
            cmd.document_references and cmd.document_references != doc_refs
        ):
            raise ServiceError(
                "Delivery document scope differs from the original execution",
                status=409,
                code="delivery_binding_mismatch",
            )

        # Check delivery ledger for idempotency or unconfirmed/in-progress lock.
        stored_content_digest = str(run_state.get("content_digest") or cmd.content_digest)
        canonical_key = WorkflowExecutionRepository.delivery_key_hash(
            str(cmd.run_id).strip(),
            stored_content_digest.strip(),
            str(cmd.action_id).strip(),
        )
        existing = self.repository.get_delivery(cmd.run_id, stored_content_digest, cmd.action_id)
        if existing is not None:
            dedup = self._check_existing_delivery_before_send(existing, cmd, canonical_key)
            if dedup is not None:
                return dedup

        # Re-verify permissions and document access (R3/K4/K6) right before send.
        # Fail closed: never trust a client-supplied boolean without a live verifier.
        if cmd.permissions_verified is False:
            return self._record_blocked_after_approval(
                run_state, cmd, error_code="permission_revoked"
            )

        if permission_verifier is None:
            return self._record_blocked_after_approval(
                run_state, cmd, error_code="permission_verification_unavailable"
            )
        try:
            allowed = await _call_maybe_async(permission_verifier, cmd)
        except Exception:
            return self._record_blocked_after_approval(
                run_state, cmd, error_code="permission_verification_unavailable"
            )
        if not allowed:
            return self._record_blocked_after_approval(
                run_state, cmd, error_code="permission_revoked"
            )

        requires_doc_verification = bool(
            doc_ctx or run_state.get("project_id") or doc_refs or expected_artifacts
        )
        if requires_doc_verification and document_access_verifier is None:
            return self._record_blocked_after_approval(
                run_state, cmd, error_code="document_access_verification_failed"
            )
        if document_access_verifier is not None and (
            requires_doc_verification or doc_ctx is not None
        ):
            try:
                doc_allowed = await _call_maybe_async(
                    document_access_verifier,
                    {
                        "run_id": cmd.run_id,
                        "workflow_id": run_state.get("workflow_id"),
                        "action_id": cmd.action_id,
                        "artifact_digests": expected_artifacts,
                        "document_access_context": doc_ctx,
                        "document_references": doc_refs,
                        "run_context": run_state,
                    },
                )
            except Exception:
                return self._record_blocked_after_approval(
                    run_state, cmd, error_code="document_access_verification_failed"
                )
            if not doc_allowed:
                return self._record_blocked_after_approval(
                    run_state, cmd, error_code="document_access_revoked"
                )

        # Atomically re-check and persist a durable pre-send reservation BEFORE
        # awaiting the external executor so concurrent calls and mid-send
        # crashes/restarts can never trigger a duplicate external send.
        with self.repository.delivery_lock():
            existing = self.repository.get_delivery(
                cmd.run_id, stored_content_digest, cmd.action_id
            )
            if existing is not None:
                dedup = self._check_existing_delivery_before_send(existing, cmd, canonical_key)
                if dedup is not None:
                    return dedup
            reserved_at = iso()
            reservation = {
                "run_id": cmd.run_id,
                "action_id": cmd.action_id,
                "approval_id": cmd.approval_id,
                "approval_decision": "approved",
                "content_digest": stored_content_digest,
                "payload_digest": cmd.payload_digest,
                "destination_digest": cmd.destination_digest,
                "command_id": cmd.command_id,
                "delivery_attempt": cmd.delivery_attempt,
                "idempotency_key": canonical_key,
                "delivery_status": "unconfirmed",
                "reservation_state": "in_progress",
                "reconciliation_required": True,
                "send_fenced": False,
                "fenced_delivery_attempt": (
                    existing.get("fenced_delivery_attempt")
                    if isinstance(existing, Mapping)
                    else None
                ),
                "receipt": None,
                "error_code": "delivery_in_progress",
                "reserved_at": reserved_at,
                "updated_at": reserved_at,
            }
            self.repository.put_delivery(
                cmd.run_id, stored_content_digest, cmd.action_id, reservation
            )
            self._update_action_status(run_state, cmd.action_id, "unconfirmed", cmd.approval_id)

        try:
            receipt = await _call_maybe_async(executor, action, cmd)
        except DeliveryUnconfirmedError:
            return self._record_unconfirmed_after_send(
                run_state,
                cmd,
                stored_content_digest=stored_content_digest,
                canonical_key=canonical_key,
                reserved_at=reserved_at,
                error_code="destination_unconfirmed",
            )
        except TimeoutError:
            return self._record_unconfirmed_after_send(
                run_state,
                cmd,
                stored_content_digest=stored_content_digest,
                canonical_key=canonical_key,
                reserved_at=reserved_at,
                error_code="destination_timeout_unconfirmed",
            )
        except ServiceError as error:
            if not _is_definite_pre_send_service_error(error):
                return self._record_unconfirmed_after_send(
                    run_state,
                    cmd,
                    stored_content_digest=stored_content_digest,
                    canonical_key=canonical_key,
                    reserved_at=reserved_at,
                    error_code=error.code or "destination_unconfirmed",
                )
            now = iso()
            record = {
                "run_id": cmd.run_id,
                "action_id": cmd.action_id,
                "approval_id": cmd.approval_id,
                "approval_decision": "approved",
                "content_digest": stored_content_digest,
                "payload_digest": cmd.payload_digest,
                "destination_digest": cmd.destination_digest,
                "command_id": cmd.command_id,
                "delivery_attempt": cmd.delivery_attempt,
                "idempotency_key": canonical_key,
                "delivery_status": "failed",
                "reservation_state": "failed",
                "reconciliation_required": False,
                "send_fenced": False,
                "receipt": None,
                "error_code": error.code,
                "reserved_at": reserved_at,
                "updated_at": now,
            }
            self.repository.put_delivery(cmd.run_id, stored_content_digest, cmd.action_id, record)
            self._update_action_status(run_state, cmd.action_id, "failed", cmd.approval_id)
            self._emit_delivery_event(
                run_state,
                event_type="delivery.failed",
                status="failed",
                delivery_status="failed",
                approval_id=cmd.approval_id,
                error_code=error.code,
            )
            return {**record, "executed": True, "deduplicated": False}
        except Exception:
            # Ambiguous transport/runtime failures after pre-send reservation MUST
            # require reconciliation and never automatically retry.
            return self._record_unconfirmed_after_send(
                run_state,
                cmd,
                stored_content_digest=stored_content_digest,
                canonical_key=canonical_key,
                reserved_at=reserved_at,
                error_code="destination_unconfirmed",
            )

        now = iso()
        record = {
            "run_id": cmd.run_id,
            "action_id": cmd.action_id,
            "approval_id": cmd.approval_id,
            "approval_decision": "approved",
            "content_digest": stored_content_digest,
            "payload_digest": cmd.payload_digest,
            "destination_digest": cmd.destination_digest,
            "command_id": cmd.command_id,
            "delivery_attempt": cmd.delivery_attempt,
            "idempotency_key": canonical_key,
            "delivery_status": "delivered",
            "reservation_state": "delivered",
            "reconciliation_required": False,
            "send_fenced": False,
            "receipt": receipt if isinstance(receipt, Mapping) else {"id": str(receipt or "")},
            "error_code": None,
            "reserved_at": reserved_at,
            "delivered_at": now,
            "updated_at": now,
        }
        self.repository.put_delivery(cmd.run_id, stored_content_digest, cmd.action_id, record)
        self._update_action_status(run_state, cmd.action_id, "delivered", cmd.approval_id)
        self._emit_delivery_event(
            run_state,
            event_type="delivery.executed",
            status="delivered",
            delivery_status="delivered",
            approval_id=cmd.approval_id,
            error_code=None,
        )
        return {**record, "executed": True, "deduplicated": False}

    def _check_existing_delivery_before_send(
        self,
        existing: Mapping[str, Any],
        cmd: DeliveryApprovalCommand,
        canonical_key: str,
    ) -> dict[str, Any] | None:
        existing_status = str(existing.get("delivery_status") or "")
        if existing_status == "delivered":
            return {
                **existing,
                "idempotency_key": existing.get("idempotency_key") or canonical_key,
                "executed": False,
                "deduplicated": True,
            }
        if existing_status in {
            "unconfirmed",
            "uncertain",
            "in_progress",
            "sending",
            "reserved",
        }:
            raise ServiceError(
                "Delivery outcome is unconfirmed; reconcile with destination before retrying",
                status=409,
                code="delivery_unconfirmed_reconciliation_required",
            )
        if existing.get("send_fenced"):
            fenced_attempt = int(existing.get("fenced_delivery_attempt") or 1)
            incoming_attempt = int(cmd.delivery_attempt) if cmd.delivery_attempt is not None else 0
            if incoming_attempt <= fenced_attempt:
                raise ServiceError(
                    "Delivery action is fenced after verified non-delivery reconciliation",
                    status=409,
                    code="delivery_fenced_after_reconciliation",
                )
        return None

    def reconcile_unconfirmed_delivery(
        self,
        run_id: str,
        request: DeliveryReconciliationRequest | Mapping[str, Any],
    ) -> dict[str, Any]:
        """Resolve an unconfirmed, terminal, or absent-reservation delivery safely.

        - Matching terminal ledger records (delivered/failed) replay idempotently.
        - Conflicting terminal ledger records fail closed with 409.
        - Absent reservations can only be reconciled as verified non-delivery
          (``confirmed_delivered=False``) and persist a fenced ledger record so
          any delayed/stale send attempt is rejected without auto-resend.
        """
        req = (
            request
            if isinstance(request, DeliveryReconciliationRequest)
            else DeliveryReconciliationRequest.model_validate(request)
        )
        run_state = self.repository.get_run_state(run_id)
        if run_state is None:
            raise ServiceError("workflow run state not found", status=404, code="run_not_found")
        content_digest = str(run_state.get("content_digest") or "")
        canonical_key = WorkflowExecutionRepository.delivery_key_hash(
            str(run_id).strip(),
            content_digest.strip(),
            str(req.action_id).strip(),
        )
        action = next(
            (
                item
                for item in (run_state.get("pending_actions") or [])
                if str(item.get("action_id")) == req.action_id
            ),
            None,
        )
        emit_event = False
        event_approval_id: str | None = None
        event_status = "failed"
        event_error_code: str | None = None

        with self.repository.delivery_lock():
            existing = self.repository.get_delivery(run_id, content_digest, req.action_id)
            now = iso()

            if existing is None:
                if action is None:
                    raise ServiceError(
                        "Approved delivery action not found on run",
                        status=404,
                        code="delivery_action_not_found",
                    )
                if req.confirmed_delivered:
                    raise ServiceError(
                        "Cannot confirm delivery without a Runtime delivery reservation",
                        status=409,
                        code="delivery_not_unconfirmed",
                    )
                fenced_attempt = (
                    int(req.delivery_attempt) if req.delivery_attempt is not None else 1
                )
                updated = {
                    "run_id": run_id,
                    "action_id": req.action_id,
                    "approval_id": action.get("approval_id") or run_state.get("approval_id"),
                    "approval_decision": run_state.get("approval_decision") or "approved",
                    "content_digest": content_digest,
                    "payload_digest": action.get("payload_digest"),
                    "destination_digest": action.get("destination_digest"),
                    "command_id": req.command_id,
                    "delivery_attempt": req.delivery_attempt,
                    "idempotency_key": canonical_key,
                    "delivery_status": "failed",
                    "reservation_state": "fenced_not_delivered",
                    "reconciliation_required": False,
                    "send_fenced": True,
                    "fenced_delivery_attempt": fenced_attempt,
                    "verified_non_delivery": True,
                    "receipt": None,
                    "error_code": "reconciled_not_delivered",
                    "delivered_at": None,
                    "reconciled_by": req.reconciled_by,
                    "reconciled_at": now,
                    "updated_at": now,
                }
                self.repository.put_delivery(run_id, content_digest, req.action_id, updated)
                self._update_action_status(
                    run_state, req.action_id, "failed", updated.get("approval_id")
                )
                emit_event = True
                event_approval_id = updated.get("approval_id")
                event_status = "failed"
                event_error_code = updated["error_code"]
                result = {**updated, "idempotent": False}
            else:
                existing_status = str(existing.get("delivery_status") or "")
                if existing_status == "delivered":
                    if not req.confirmed_delivered:
                        raise ServiceError(
                            "Reconciliation conflicts with confirmed delivered Runtime ledger",
                            status=409,
                            code="delivery_reconciliation_conflict",
                        )
                    return {
                        **existing,
                        "idempotency_key": existing.get("idempotency_key") or canonical_key,
                        "reconciliation_required": False,
                        "idempotent": True,
                    }

                if existing_status == "failed":
                    if req.confirmed_delivered:
                        raise ServiceError(
                            "Reconciliation conflicts with terminal failed Runtime ledger",
                            status=409,
                            code="delivery_reconciliation_conflict",
                        )
                    replayed = dict(existing)
                    replayed["idempotency_key"] = replayed.get("idempotency_key") or canonical_key
                    replayed["reconciliation_required"] = False
                    if req.delivery_attempt is not None:
                        prev_fence = int(replayed.get("fenced_delivery_attempt") or 0)
                        next_fence = max(prev_fence, int(req.delivery_attempt))
                        if not replayed.get("send_fenced") or next_fence != prev_fence:
                            replayed["send_fenced"] = True
                            replayed["fenced_delivery_attempt"] = next_fence
                            replayed["updated_at"] = now
                            self.repository.put_delivery(
                                run_id, content_digest, req.action_id, replayed
                            )
                    return {**replayed, "idempotent": True}

                if existing_status == "blocked":
                    if req.confirmed_delivered:
                        raise ServiceError(
                            "Cannot confirm delivery for a pre-send blocked action",
                            status=409,
                            code="delivery_reconciliation_conflict",
                        )
                    fenced_attempt = max(
                        int(existing.get("fenced_delivery_attempt") or 0),
                        int(req.delivery_attempt) if req.delivery_attempt is not None else 1,
                    )
                    updated = {
                        **existing,
                        "idempotency_key": canonical_key,
                        "delivery_status": "failed",
                        "reservation_state": "fenced_not_delivered",
                        "reconciliation_required": False,
                        "send_fenced": True,
                        "fenced_delivery_attempt": fenced_attempt,
                        "verified_non_delivery": True,
                        "receipt": None,
                        "error_code": "reconciled_not_delivered",
                        "reconciled_by": req.reconciled_by,
                        "reconciled_at": now,
                        "updated_at": now,
                    }
                    self.repository.put_delivery(run_id, content_digest, req.action_id, updated)
                    self._update_action_status(
                        run_state, req.action_id, "failed", existing.get("approval_id")
                    )
                    emit_event = True
                    event_approval_id = existing.get("approval_id")
                    event_status = "failed"
                    event_error_code = updated["error_code"]
                    result = {**updated, "idempotent": False}
                elif existing_status in {
                    "unconfirmed",
                    "uncertain",
                    "in_progress",
                    "sending",
                    "reserved",
                }:
                    new_status = "delivered" if req.confirmed_delivered else "failed"
                    should_fence = (not req.confirmed_delivered) and (
                        req.delivery_attempt is not None
                    )
                    prev_fence = int(existing.get("fenced_delivery_attempt") or 0)
                    fenced_attempt = (
                        max(prev_fence, int(req.delivery_attempt))
                        if should_fence and req.delivery_attempt is not None
                        else existing.get("fenced_delivery_attempt")
                    )
                    updated = {
                        **existing,
                        "idempotency_key": canonical_key,
                        "delivery_status": new_status,
                        "reservation_state": new_status,
                        "reconciliation_required": False,
                        "send_fenced": should_fence,
                        "fenced_delivery_attempt": fenced_attempt,
                        "receipt": (
                            {"id": req.receipt_id}
                            if req.confirmed_delivered and req.receipt_id
                            else None
                        ),
                        "error_code": (
                            None if req.confirmed_delivered else "reconciled_not_delivered"
                        ),
                        "delivered_at": (
                            now if req.confirmed_delivered else existing.get("delivered_at")
                        ),
                        "reconciled_by": req.reconciled_by,
                        "reconciled_at": now,
                        "updated_at": now,
                    }
                    self.repository.put_delivery(run_id, content_digest, req.action_id, updated)
                    self._update_action_status(
                        run_state, req.action_id, new_status, existing.get("approval_id")
                    )
                    emit_event = True
                    event_approval_id = existing.get("approval_id")
                    event_status = new_status
                    event_error_code = updated["error_code"]
                    result = {**updated, "idempotent": False}
                else:
                    raise ServiceError(
                        "No unconfirmed delivery found for this action",
                        status=409,
                        code="delivery_not_unconfirmed",
                    )

        if emit_event:
            self._emit_delivery_event(
                run_state,
                event_type=(
                    "delivery.executed" if event_status == "delivered" else "delivery.failed"
                ),
                status=event_status,
                delivery_status=event_status,
                approval_id=event_approval_id,
                error_code=event_error_code,
            )
        return result

    def _record_unconfirmed_after_send(
        self,
        run_state: dict[str, Any],
        cmd: DeliveryApprovalCommand,
        *,
        stored_content_digest: str,
        canonical_key: str,
        reserved_at: str,
        error_code: str,
    ) -> dict[str, Any]:
        now = iso()
        record = {
            "run_id": cmd.run_id,
            "action_id": cmd.action_id,
            "approval_id": cmd.approval_id,
            "approval_decision": "approved",
            "content_digest": stored_content_digest,
            "payload_digest": cmd.payload_digest,
            "destination_digest": cmd.destination_digest,
            "command_id": cmd.command_id,
            "delivery_attempt": cmd.delivery_attempt,
            "idempotency_key": canonical_key,
            "delivery_status": "unconfirmed",
            "reservation_state": "unconfirmed",
            "reconciliation_required": True,
            "send_fenced": False,
            "receipt": None,
            "error_code": error_code,
            "reserved_at": reserved_at,
            "updated_at": now,
        }
        self.repository.put_delivery(cmd.run_id, stored_content_digest, cmd.action_id, record)
        self._update_action_status(run_state, cmd.action_id, "unconfirmed", cmd.approval_id)
        self._emit_delivery_event(
            run_state,
            event_type="delivery.unconfirmed",
            status="unconfirmed",
            delivery_status="unconfirmed",
            approval_id=cmd.approval_id,
            error_code=error_code,
        )
        return {**record, "executed": True, "deduplicated": False}

    def _record_blocked_after_approval(
        self,
        run_state: dict[str, Any],
        cmd: DeliveryApprovalCommand,
        *,
        error_code: str,
    ) -> dict[str, Any]:
        now = iso()
        stored_content_digest = str(run_state.get("content_digest") or cmd.content_digest)
        canonical_key = WorkflowExecutionRepository.delivery_key_hash(
            str(cmd.run_id).strip(),
            stored_content_digest.strip(),
            str(cmd.action_id).strip(),
        )
        record = {
            "run_id": cmd.run_id,
            "action_id": cmd.action_id,
            "approval_id": cmd.approval_id,
            "approval_decision": "approved",
            "content_digest": stored_content_digest,
            "payload_digest": cmd.payload_digest,
            "destination_digest": cmd.destination_digest,
            "command_id": cmd.command_id,
            "delivery_attempt": cmd.delivery_attempt,
            "idempotency_key": canonical_key,
            "delivery_status": "blocked",
            "reconciliation_required": False,
            "send_fenced": False,
            "receipt": None,
            "error_code": error_code,
            "updated_at": now,
        }
        # The verifier can finish after another worker reserved or completed
        # this action. A late denial must not erase that receipt or reservation.
        with self.repository.delivery_lock():
            existing = self.repository.get_delivery(
                cmd.run_id, stored_content_digest, cmd.action_id
            )
            if existing is not None:
                dedup = self._check_existing_delivery_before_send(existing, cmd, canonical_key)
                if dedup is not None:
                    return dedup
            self.repository.put_delivery(cmd.run_id, stored_content_digest, cmd.action_id, record)
            self._update_action_status(run_state, cmd.action_id, "blocked", cmd.approval_id)
            self._emit_delivery_event(
                run_state,
                event_type="delivery.blocked",
                status="blocked",
                delivery_status="blocked",
                approval_id=cmd.approval_id,
                error_code=error_code,
            )
        return {**record, "executed": False, "deduplicated": False}

    def _update_action_status(
        self,
        run_state: dict[str, Any],
        action_id: str,
        status: str,
        approval_id: str | None,
    ) -> None:
        actions = list(run_state.get("pending_actions") or [])
        for item in actions:
            if str(item.get("action_id")) == action_id:
                item["status"] = status
        statuses = {str(item.get("status") or "blocked") for item in actions}
        if statuses == {"delivered"}:
            aggregate = "delivered"
        elif "unconfirmed" in statuses:
            aggregate = "unconfirmed"
        elif "failed" in statuses:
            aggregate = "failed"
        elif "blocked" in statuses:
            aggregate = "blocked"
        else:
            aggregate = status
        run_state["pending_actions"] = actions
        run_state["delivery_status"] = aggregate
        if approval_id:
            run_state["approval_id"] = approval_id
        run_state["updated_at"] = iso()
        self.repository.put_run_state(str(run_state["run_id"]), run_state)

    def _emit_delivery_event(
        self,
        run_state: Mapping[str, Any],
        *,
        event_type: str,
        status: str,
        delivery_status: str,
        approval_id: str | None,
        error_code: str | None,
    ) -> None:
        if self.event_sink is None:
            return
        self.event_sink.emit_delivery_event(
            run_state=run_state,
            event_type=event_type,
            status=status,
            delivery_status=delivery_status,
            approval_id=approval_id,
            error_code=error_code,
        )


async def _call_maybe_async(fn: Callable[..., Any], *args: Any) -> Any:
    result = fn(*args)
    if inspect.isawaitable(result):
        return await result
    return result
