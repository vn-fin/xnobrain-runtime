"""Step-scoped read-only XNO Data MCP tools routed exclusively through Control proxy."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

WORKFLOW_MCP_TOOLSET = "xnobrain_workflow_mcp_read"
ENV_WORKFLOW_MCP_SCOPE = "XNOBRAIN_WORKFLOW_MCP_SCOPE_JSON"
ENV_WORKFLOW_MCP_IPC = "XNOBRAIN_WORKFLOW_MCP_IPC_JSON"
WORKFLOW_MCP_IPC_SCHEMA_VERSION = 1
_MAX_IPC_REPORT_BYTES = 2 * 1024 * 1024
_DEFAULT_MAX_ROWS = 500
_WRITE_VERB_PATTERN = re.compile(
    r"(^|[:._-])(write|create|update|delete|remove|drop|insert|upsert|patch|put|post|"
    r"send|publish|broadcast|dispatch|notify|exec|execute|eval|shell|cmd|mutate|"
    r"modify|approve|reject|transfer)([:._-]|$)",
    re.IGNORECASE,
)

_KNOWN_CATALOG_TOOL_NAMES = (
    "financial-statements",
    "vn-ticker-lookup",
    "vn-company-and-valuation",
    "vn-industry-membership",
    "vn-index-membership",
    "vn-latest-market-breadth",
    "vn-market-breadth-by-date",
    "vn-latest-index-levels",
    "vn-index-levels-by-date",
    "vn-latest-price-board",
    "vn-price-board-by-date",
    "vn-latest-stock-quotes",
    "vn-stock-quotes-by-date",
    "vn-price-candles",
    "vn-daily-closing-prices",
    "vn-latest-trades",
    "vn-trade-history",
    "vn-buy-sell-volume-10min",
    "vn-latest-bids-and-asks",
    "vn-bid-ask-history",
    "vn-volume-by-price",
    "vn-latest-foreign-trading",
    "vn-foreign-trading-history",
    "vn-daily-foreign-net-value",
    "vn-money-flow-by-minute",
    "vn-money-flow-by-day",
    "vn-dividend-calendar",
)

_LOCK = threading.RLock()
_BINDINGS: dict[str, tuple[Any, Any, asyncio.AbstractEventLoop, set[Any], Any]] = {}
_SCHEMAS: dict[str, dict[str, Any]] = {}
_ACTIVE_SCOPE: ContextVar[WorkflowStepMCPScope | None] = ContextVar(
    "xnobrain_workflow_mcp_scope", default=None
)
_ACTIVE_COLLECTOR: WorkerWorkflowMCPCollector | None = None


class WorkflowMCPToolError(Exception):
    """Fail-closed error for step-scoped workflow MCP scope or IPC failures."""

    def __init__(
        self, message: str, *, code: str = "workflow_mcp_denied", status: int = 403
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def canonical_step_mcp_tool_name(catalog_tool_id: str) -> str:
    """Map catalog tool slug like ``vn-index-levels-by-date`` to Hermes tool name."""
    cleaned = str(catalog_tool_id or "").strip().lower()
    for prefix in (
        "xno-data:",
        "xno_data:",
        "xno-financial-statements:",
        "xno_financial_statements:",
    ):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            break
    if cleaned.startswith("xno_mcp__"):
        return re.sub(r"[^a-z0-9_]+", "_", cleaned)
    return "xno_mcp__" + re.sub(r"[^a-z0-9]+", "_", cleaned).strip("_")


def catalog_tool_id_from_step_tool(
    tool_name: str, allowed_catalog_tools: Sequence[str]
) -> str | None:
    """Resolve an allowed catalog tool ID from either canonical or raw tool name."""
    cleaned = str(tool_name or "").strip().lower()
    if not cleaned:
        return None
    mapping = {
        canonical_step_mcp_tool_name(t): str(t) for t in allowed_catalog_tools if str(t).strip()
    }
    for t in allowed_catalog_tools:
        raw = str(t).strip()
        if raw.lower() == cleaned:
            return raw
    return mapping.get(cleaned)


def is_read_only_catalog_tool(tool_id: str) -> bool:
    """Return True iff the tool slug contains no mutation/external-send verbs."""
    cleaned = str(tool_id or "").strip()
    return bool(cleaned and not _WRITE_VERB_PATTERN.search(cleaned))


class WorkflowStepMCPScope(BaseModel):
    """Per-step short-lived read-only MCP grant bound by Control."""

    model_config = ConfigDict(extra="ignore")

    run_id: str = Field(min_length=1, max_length=128)
    attempt: int = Field(default=1, ge=1)
    step_id: str = Field(min_length=1, max_length=128)
    catalog_id: str = Field(default="xno-financial-statements", min_length=1, max_length=128)
    grant: str = Field(min_length=16, max_length=512, repr=False)
    allowed_tools: tuple[str, ...] = Field(default_factory=tuple)
    max_rows: int = Field(default=_DEFAULT_MAX_ROWS, ge=1, le=_DEFAULT_MAX_ROWS)
    expires_at: str = Field(default="", max_length=64)
    session_id: str = Field(default="", max_length=128)
    agent_id: str = Field(default="", max_length=128)

    def allowed_hermes_tool_names(self) -> frozenset[str]:
        return frozenset(canonical_step_mcp_tool_name(t) for t in self.allowed_tools)


class MCPToolCallRequest(BaseModel):
    """Flexible read-only argument bag passed to a scoped XNO Data MCP tool."""

    model_config = ConfigDict(extra="allow")

    fields: list[str] | None = Field(default=None, min_length=1, max_length=100)
    from_date: str | None = Field(default=None, max_length=32)
    to_date: str | None = Field(default=None, max_length=32)
    trade_date: str | None = Field(default=None, max_length=32)
    start_date: str | None = Field(default=None, max_length=32)
    end_date: str | None = Field(default=None, max_length=32)
    as_of_date: str | None = Field(default=None, max_length=32)
    symbol: str | None = Field(default=None, max_length=32)
    symbols: list[str] | None = Field(default=None, max_length=100)
    index_code: str | None = Field(default=None, max_length=32)
    limit: int | None = Field(default=None, ge=1, le=_DEFAULT_MAX_ROWS)


class WorkerWorkflowMCPCollector:
    """Thread-safe collector for structured MCP evidence and denials within one step."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._evidence: list[dict[str, Any]] = []
        self._denials: list[dict[str, Any]] = []

    def record_evidence(self, entry: Mapping[str, Any]) -> None:
        with self._lock:
            self._evidence.append(dict(entry))

    def record_denial(self, entry: Mapping[str, Any]) -> None:
        with self._lock:
            self._denials.append(dict(entry))

    def evidence_records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._evidence]

    def denials(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._denials]


def set_worker_mcp_collector(collector: WorkerWorkflowMCPCollector | None) -> None:
    global _ACTIVE_COLLECTOR
    with _LOCK:
        _ACTIVE_COLLECTOR = collector


def current_workflow_mcp_scope(session_id: str | None = None) -> WorkflowStepMCPScope | None:
    scope = _ACTIVE_SCOPE.get()
    if scope is not None:
        return scope
    sid = str(session_id or "").strip()
    if sid:
        with _LOCK:
            binding = _BINDINGS.get(sid)
            if binding is not None:
                return binding[0]
    return None


def workflow_mcp_evidence_records(session_id: str | None = None) -> list[dict[str, Any]]:
    sid = str(session_id or "").strip()
    with _LOCK:
        if sid and sid in _BINDINGS:
            collector = _BINDINGS[sid][4]
            if collector is not None:
                return collector.evidence_records()
        if _ACTIVE_COLLECTOR is not None:
            return _ACTIVE_COLLECTOR.evidence_records()
    return []


def has_active_binding() -> bool:
    return bool(_BINDINGS)


def _compute_ipc_mac(body: Mapping[str, Any], nonce: str) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hmac.new(nonce.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


class WorkerWorkflowMCPIPCChannel:
    """Parent-side HMAC-authenticated IPC channel capturing real step MCP evidence."""

    def __init__(
        self,
        *,
        temp_dir: Path,
        report_path: Path,
        nonce: str,
        scope: WorkflowStepMCPScope,
    ) -> None:
        self.temp_dir = temp_dir
        self.report_path = report_path
        self.nonce = nonce
        self.scope = scope

    def env_value(self) -> str:
        return json.dumps(
            {"path": str(self.report_path), "nonce": self.nonce},
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def scope_env_value(self) -> str:
        body = {
            "schema_version": WORKFLOW_MCP_IPC_SCHEMA_VERSION,
            "nonce": self.nonce,
            **self.scope.model_dump(mode="json"),
        }
        return json.dumps(
            {**body, "mac": _compute_ipc_mac(body, self.nonce)},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def read_and_validate(self) -> dict[str, Any]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(self.report_path), flags)
        except OSError as error:
            raise WorkflowMCPToolError(
                "Missing workflow MCP worker IPC report", code="workflow_mcp_ipc_failed"
            ) from error
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_size <= 0
                or st.st_size > _MAX_IPC_REPORT_BYTES
            ):
                raise WorkflowMCPToolError(
                    "Invalid workflow MCP worker IPC report file", code="workflow_mcp_ipc_failed"
                )
            chunks: list[bytes] = []
            remaining = _MAX_IPC_REPORT_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
        finally:
            os.close(fd)
        if not raw or len(raw) > _MAX_IPC_REPORT_BYTES:
            raise WorkflowMCPToolError(
                "Workflow MCP worker IPC report size exceeded limit", code="workflow_mcp_ipc_failed"
            )
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WorkflowMCPToolError(
                "Malformed workflow MCP worker IPC JSON", code="workflow_mcp_ipc_failed"
            ) from error
        if not isinstance(payload, dict):
            raise WorkflowMCPToolError(
                "Workflow MCP worker IPC report must be an object", code="workflow_mcp_ipc_failed"
            )
        mac = payload.get("mac")
        body = {k: v for k, v in payload.items() if k != "mac"}
        if not isinstance(mac, str) or not hmac.compare_digest(
            mac, _compute_ipc_mac(body, self.nonce)
        ):
            raise WorkflowMCPToolError(
                "Workflow MCP worker IPC report MAC check failed", code="workflow_mcp_ipc_failed"
            )
        if (
            body.get("schema_version") != WORKFLOW_MCP_IPC_SCHEMA_VERSION
            or not isinstance(body.get("nonce"), str)
            or not hmac.compare_digest(body["nonce"], self.nonce)
            or body.get("run_id") != self.scope.run_id
            or body.get("step_id") != self.scope.step_id
            or body.get("catalog_id") != self.scope.catalog_id
        ):
            raise WorkflowMCPToolError(
                "Workflow MCP worker IPC report scope mismatch", code="workflow_mcp_ipc_failed"
            )
        evidence = body.get("evidence_records")
        denials = body.get("denials")
        if not isinstance(evidence, list) or not isinstance(denials, list):
            raise WorkflowMCPToolError(
                "Workflow MCP worker IPC report lists invalid", code="workflow_mcp_ipc_failed"
            )
        return {
            "evidence_records": [dict(x) for x in evidence if isinstance(x, Mapping)],
            "denials": [dict(x) for x in denials if isinstance(x, Mapping)],
        }

    def cleanup(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)


def create_worker_mcp_ipc_channel(scope: WorkflowStepMCPScope) -> WorkerWorkflowMCPIPCChannel:
    temp_dir = Path(tempfile.mkdtemp(prefix="xnobrain-wf-mcp-ipc-"))
    os.chmod(temp_dir, 0o700)
    return WorkerWorkflowMCPIPCChannel(
        temp_dir=temp_dir,
        report_path=temp_dir / "report.json",
        nonce=secrets.token_hex(32),
        scope=scope,
    )


def parse_worker_mcp_ipc_config(raw: str) -> tuple[Path, str]:
    try:
        parsed = json.loads(str(raw or "").strip())
    except json.JSONDecodeError as error:
        raise WorkflowMCPToolError("Invalid workflow MCP IPC config") from error
    if not isinstance(parsed, Mapping):
        raise WorkflowMCPToolError("Invalid workflow MCP IPC config")
    path = parsed.get("path")
    nonce = parsed.get("nonce")
    if (
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or not isinstance(nonce, str)
        or len(nonce) < 16
    ):
        raise WorkflowMCPToolError("Incomplete workflow MCP IPC config")
    return Path(path), nonce


def deserialize_worker_mcp_scope(raw: str, *, nonce: str) -> WorkflowStepMCPScope:
    try:
        payload = json.loads(str(raw or "").strip())
    except json.JSONDecodeError as error:
        raise WorkflowMCPToolError("Invalid workflow MCP scope JSON") from error
    if not isinstance(payload, Mapping):
        raise WorkflowMCPToolError("Workflow MCP scope must be an object")
    mac = payload.get("mac")
    body = {k: v for k, v in payload.items() if k != "mac"}
    if not isinstance(mac, str) or not hmac.compare_digest(mac, _compute_ipc_mac(body, nonce)):
        raise WorkflowMCPToolError("Workflow MCP scope MAC verification failed")
    if body.get("schema_version") != WORKFLOW_MCP_IPC_SCHEMA_VERSION or not hmac.compare_digest(
        str(body.get("nonce") or ""), nonce
    ):
        raise WorkflowMCPToolError("Workflow MCP scope nonce mismatch")
    cleaned = {k: v for k, v in body.items() if k not in {"schema_version", "nonce"}}
    return WorkflowStepMCPScope.model_validate(cleaned)


def write_worker_mcp_ipc_report(
    report_path: Path,
    nonce: str,
    scope: WorkflowStepMCPScope,
    collector: WorkerWorkflowMCPCollector,
) -> None:
    body: dict[str, Any] = {
        "schema_version": WORKFLOW_MCP_IPC_SCHEMA_VERSION,
        "nonce": nonce,
        "run_id": scope.run_id,
        "step_id": scope.step_id,
        "catalog_id": scope.catalog_id,
        "evidence_records": collector.evidence_records(),
        "denials": collector.denials(),
    }
    payload = {**body, "mac": _compute_ipc_mac(body, nonce)}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(report_path), flags, 0o600)
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def _extract_jsonrpc_result(content_type: str, raw: bytes) -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace").strip()
    if "text/event-stream" in content_type.lower() or text.startswith(("event:", "data:")):
        last_json: dict[str, Any] | None = None
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                candidate = line[5:].strip()
                if candidate.startswith("{"):
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict):
                        last_json = parsed
        if last_json is not None:
            return last_json
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("MCP response is not a JSON object")
    return parsed


def _extract_parsed_rows(rpc_payload: Mapping[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    result = rpc_payload.get("result")
    if not isinstance(result, Mapping):
        return [], False
    truncated = bool(result.get("has_more") or result.get("truncated"))
    if isinstance(result.get("structuredContent"), Mapping):
        sc = result["structuredContent"]
        if isinstance(sc.get("rows"), list):
            return [dict(r) for r in sc["rows"] if isinstance(r, Mapping)], truncated or bool(
                sc.get("has_more")
            )
    if isinstance(result.get("rows"), list):
        return [dict(r) for r in result["rows"] if isinstance(r, Mapping)], truncated
    content = result.get("content")
    rows: list[dict[str, Any]] = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                txt = item["text"].strip()
                if txt.startswith("[") or txt.startswith("{"):
                    try:
                        decoded = json.loads(txt)
                    except ValueError:
                        decoded = None
                    if isinstance(decoded, list):
                        rows.extend(dict(r) for r in decoded if isinstance(r, Mapping))
                    elif isinstance(decoded, Mapping):
                        if isinstance(decoded.get("rows"), list):
                            rows.extend(dict(r) for r in decoded["rows"] if isinstance(r, Mapping))
                            truncated = truncated or bool(decoded.get("has_more"))
                        elif isinstance(decoded.get("result"), list):
                            rows.extend(
                                dict(r) for r in decoded["result"] if isinstance(r, Mapping)
                            )
                        else:
                            rows.append(dict(decoded))
    return rows, truncated


class DefaultControlMCPTransport:
    """Async transport calling Control's internal platform MCP proxy with step bearer grant."""

    async def call_tool(
        self,
        scope: WorkflowStepMCPScope,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        control_url = os.getenv("RUNTIME_CONTROL_URL", "").rstrip("/")
        if not control_url:
            raise WorkflowMCPToolError(
                "Control URL unavailable", code="mcp_platform_unconfigured", status=503
            )
        url = f"{control_url}/xnobrain/api/control/internal/v1/mcp/platform/{scope.catalog_id}"
        rpc_body = {
            "jsonrpc": "2.0",
            "id": f"wf_{scope.run_id}_{scope.step_id}_{secrets.token_hex(4)}",
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": dict(arguments)},
        }
        async with httpx.AsyncClient(
            timeout=35.0, trust_env=False, follow_redirects=False
        ) as client:
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {scope.grant}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Mcp-Protocol-Version": "2025-06-18",
                },
                json=rpc_body,
            )
        raw = resp.content
        if scope.grant.encode("utf-8") in raw:
            raise WorkflowMCPToolError(
                "MCP response echoed step grant", code="workflow_mcp_security_error", status=502
            )
        if resp.status_code != 200:
            code = "mcp_upstream_unavailable"
            try:
                err_doc = json.loads(raw)
                if isinstance(err_doc, Mapping):
                    code = str(
                        err_doc.get("message") or (err_doc.get("data") or {}).get("code") or code
                    )
            except Exception:
                pass
            raise WorkflowMCPToolError(
                f"Control MCP proxy rejected call ({code})", code=code, status=resp.status_code
            )
        rpc_payload = _extract_jsonrpc_result(resp.headers.get("Content-Type", ""), raw)
        result = rpc_payload.get("result")
        if rpc_payload.get("error") or not isinstance(result, Mapping) or result.get("isError"):
            raise WorkflowMCPToolError(
                "MCP tool execution failed", code="mcp_tool_execution_failed", status=502
            )
        rows, truncated = _extract_parsed_rows(rpc_payload)
        payload_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        return {
            "payload_sha256": payload_digest,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated or len(rows) >= scope.max_rows,
            "raw_result": rpc_payload.get("result"),
        }


async def _execute_scoped_call(
    scope: WorkflowStepMCPScope,
    transport: Any,
    collector: WorkerWorkflowMCPCollector,
    catalog_tool: str,
    arguments: Mapping[str, Any],
) -> str:
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    if catalog_tool not in scope.allowed_tools or not is_read_only_catalog_tool(catalog_tool):
        collector.record_denial(
            {
                "step_id": scope.step_id,
                "tool_name": catalog_tool,
                "reason": "mcp_tool_not_allowed",
                "occurred_at": now_iso,
            }
        )
        return json.dumps({"success": False, "error": {"code": "mcp_tool_not_allowed"}})
    if scope.expires_at:
        try:
            exp = datetime.fromisoformat(scope.expires_at.replace("Z", "+00:00"))
            if datetime.now(UTC) >= exp:
                collector.record_denial(
                    {
                        "step_id": scope.step_id,
                        "tool_name": catalog_tool,
                        "reason": "mcp_grant_expired",
                        "occurred_at": now_iso,
                    }
                )
                return json.dumps({"success": False, "error": {"code": "mcp_grant_expired"}})
        except ValueError:
            pass
    # Toolbox defaults to three columns, omitting the actual index or net value.
    if catalog_tool in {"vn-market-breadth-by-date", "vn-daily-foreign-net-value"}:
        arguments = dict(arguments)
        arguments.setdefault(
            "fields",
            ["symbol", "time", "value", "prior", "change_pct", "total_val"]
            if catalog_tool == "vn-market-breadth-by-date"
            else ["symbol", "bucket_time", "last_buy_val", "last_sell_val", "net_val"],
        )
        for key, alias in (("from_date", "start_date"), ("to_date", "end_date")):
            date = arguments.pop(alias, None) or arguments.get("trade_date")
            if date and arguments.setdefault(key, date) != date:
                return json.dumps(
                    {"success": False, "error": {"code": "mcp_tool_arguments_invalid"}}
                )
        arguments.pop("trade_date", None)
    if catalog_tool in {"vn-latest-index-levels", "vn-index-levels-by-date"}:
        # The workflow schema also exposes index_code, but Toolbox requires symbol.
        arguments = dict(arguments)
        index = arguments.pop("index_code", None)
        if index:
            if arguments.setdefault("symbol", index) != index:
                return json.dumps(
                    {"success": False, "error": {"code": "mcp_tool_arguments_invalid"}}
                )
        arguments.setdefault("fields", ["symbol", "time", "name", "value"])
    raw_limit = arguments.get("limit")
    if raw_limit is not None:
        try:
            if int(raw_limit) < 1 or int(raw_limit) > scope.max_rows:
                return json.dumps(
                    {"success": False, "error": {"code": "mcp_tool_arguments_invalid"}}
                )
        except (TypeError, ValueError):
            return json.dumps({"success": False, "error": {"code": "mcp_tool_arguments_invalid"}})
    try:
        res = await transport.call_tool(scope, catalog_tool, arguments)
    except WorkflowMCPToolError as error:
        collector.record_denial(
            {
                "step_id": scope.step_id,
                "tool_name": catalog_tool,
                "reason": error.code,
                "occurred_at": now_iso,
            }
        )
        return json.dumps(
            {"success": False, "error": {"code": error.code, "message": error.message}}
        )
    except Exception:
        collector.record_denial(
            {
                "step_id": scope.step_id,
                "tool_name": catalog_tool,
                "reason": "mcp_upstream_unavailable",
                "occurred_at": now_iso,
            }
        )
        return json.dumps({"success": False, "error": {"code": "mcp_upstream_unavailable"}})

    evidence = {
        "evidence_id": f"ev_{scope.run_id}_{scope.step_id}_{secrets.token_hex(4)}",
        "step_id": scope.step_id,
        "catalog_id": scope.catalog_id,
        "tool_name": catalog_tool,
        "hermes_tool_name": canonical_step_mcp_tool_name(catalog_tool),
        "arguments": dict(arguments),
        "executed_at": now_iso,
        "row_count": int(res.get("row_count") or len(res.get("rows") or ())),
        "truncated": bool(res.get("truncated", False)),
        "payload_sha256": str(res.get("payload_sha256") or ""),
        "status": "succeeded",
        "rows": list(res.get("rows") or ()),
    }
    collector.record_evidence(evidence)
    return json.dumps(
        {
            "success": True,
            "provenance": {
                "evidence_id": evidence["evidence_id"],
                "catalog_id": scope.catalog_id,
                "tool_name": catalog_tool,
                "executed_at": now_iso,
                "row_count": evidence["row_count"],
                "truncated": evidence["truncated"],
                "payload_sha256": evidence["payload_sha256"],
            },
            "rows": evidence["rows"],
        },
        ensure_ascii=False,
    )


def _make_handler(catalog_tool: str) -> Callable[..., str]:
    def _handler(args: Any, **kwargs: Any) -> str:
        session = str(kwargs.get("session_id") or "").strip()
        try:
            parsed = MCPToolCallRequest.model_validate(args or {})
            cleaned_args = parsed.model_dump(exclude_none=True)
        except ValidationError:
            return json.dumps({"success": False, "error": {"code": "mcp_tool_arguments_invalid"}})
        with _LOCK:
            binding = _BINDINGS.get(session)
            if binding is None and len(_BINDINGS) == 1 and not session:
                binding = next(iter(_BINDINGS.values()))
            if binding is None:
                return json.dumps(
                    {"success": False, "error": {"code": "workflow_mcp_scope_required"}}
                )
            scope, transport, loop, pending, collector = binding
            future = asyncio.run_coroutine_threadsafe(
                _execute_scoped_call(scope, transport, collector, catalog_tool, cleaned_args),
                loop,
            )
            pending.add(future)
        try:
            return future.result(timeout=40.0)
        except CancelledError:
            return json.dumps({"success": False, "error": {"code": "workflow_run_cancelled"}})
        except Exception:
            future.cancel()
            return json.dumps({"success": False, "error": {"code": "mcp_upstream_unavailable"}})
        finally:
            with _LOCK:
                pending.discard(future)

    return _handler


def register_tools(tool_ids: Sequence[str] = _KNOWN_CATALOG_TOOL_NAMES) -> None:
    from tools.registry import registry

    schema_params = MCPToolCallRequest.model_json_schema()
    with _LOCK:
        registered_tools = getattr(registry, "_tools", None)
        for tool_id in tool_ids:
            if not is_read_only_catalog_tool(tool_id):
                continue
            hermes_name = canonical_step_mcp_tool_name(tool_id)
            function = {
                "name": hermes_name,
                "description": (
                    f"Read-only XNO Data MCP tool '{tool_id}' bound strictly to the current "
                    "workflow step's Control-issued grant. Cite provenance and never alter units."
                ),
                "parameters": schema_params,
            }
            if not isinstance(registered_tools, dict) or hermes_name not in registered_tools:
                registry.register(
                    name=hermes_name,
                    toolset=WORKFLOW_MCP_TOOLSET,
                    schema=function,
                    handler=_make_handler(tool_id),
                    check_fn=has_active_binding,
                )
            _SCHEMAS[hermes_name] = {"type": "function", "function": function}


def install_tools(agent: Any, session_id: str) -> bool:
    """Attach ONLY the step's allowed read-only XNO MCP tool schemas onto agent."""
    cleaned_session = str(session_id or "").strip()
    if not cleaned_session:
        return False
    with _LOCK:
        binding = _BINDINGS.get(cleaned_session)
        if binding is None:
            return False
        scope = binding[0]
        register_tools(scope.allowed_tools)
        allowed_hermes = sorted(scope.allowed_hermes_tool_names())
        schemas = [copy.deepcopy(_SCHEMAS[name]) for name in allowed_hermes if name in _SCHEMAS]
    if not schemas:
        return False
    existing_tools = list(getattr(agent, "tools", []) or [])
    existing_names = {
        tool.get("function", {}).get("name") for tool in existing_tools if isinstance(tool, dict)
    }
    for schema in schemas:
        name = schema.get("function", {}).get("name")
        if name and name not in existing_names:
            existing_tools.append(schema)
            existing_names.add(name)
    agent.tools = existing_tools
    agent.valid_tool_names = set(getattr(agent, "valid_tool_names", set()) or set()) | set(
        allowed_hermes
    )
    return True


def strip_tools(agent: Any) -> None:
    """Remove all xno_mcp__* tools from an unbound or auxiliary Hermes agent."""
    existing_tools = getattr(agent, "tools", None)
    if isinstance(existing_tools, list):
        agent.tools = [
            tool
            for tool in existing_tools
            if not (
                isinstance(tool, dict)
                and str(tool.get("function", {}).get("name") or "").startswith("xno_mcp__")
            )
        ]
    valid_names = getattr(agent, "valid_tool_names", None)
    if isinstance(valid_names, set):
        agent.valid_tool_names = {
            name for name in valid_names if not str(name).startswith("xno_mcp__")
        }


def _start_background_loop() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _runner() -> None:
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    thread = threading.Thread(target=_runner, name="xnobrain-wf-mcp-loop", daemon=True)
    thread.start()
    ready.wait(timeout=5.0)
    return loop, thread


def _stop_background_loop(loop: asyncio.AbstractEventLoop, thread: threading.Thread) -> None:
    try:
        loop.call_soon_threadsafe(loop.stop)
    except RuntimeError:
        pass
    thread.join(timeout=2.0)
    try:
        loop.close()
    except RuntimeError:
        pass


@contextmanager
def bind_run(
    scope: WorkflowStepMCPScope | None,
    *,
    session_id: str | None = None,
    transport: Any = None,
    collector: WorkerWorkflowMCPCollector | None = None,
    register_with_engine: bool = True,
) -> Iterator[WorkerWorkflowMCPCollector | None]:
    if scope is None:
        yield None
        return
    resolved_session = str(session_id or scope.session_id or "").strip()
    if not resolved_session:
        raise WorkflowMCPToolError("Workflow MCP step binding requires session_id")
    if register_with_engine:
        register_tools(scope.allowed_tools)
    active_transport = transport if transport is not None else DefaultControlMCPTransport()
    active_collector = collector if collector is not None else WorkerWorkflowMCPCollector()
    try:
        loop = asyncio.get_running_loop()
        bg_thread: threading.Thread | None = None
    except RuntimeError:
        loop, bg_thread = _start_background_loop()
    pending: set[Any] = set()
    scoped = scope.model_copy(update={"session_id": resolved_session})
    with _LOCK:
        previous = _BINDINGS.get(resolved_session)
        _BINDINGS[resolved_session] = (scoped, active_transport, loop, pending, active_collector)
    token = _ACTIVE_SCOPE.set(scoped)
    try:
        yield active_collector
    finally:
        _ACTIVE_SCOPE.reset(token)
        with _LOCK:
            if previous is None:
                _BINDINGS.pop(resolved_session, None)
            else:
                _BINDINGS[resolved_session] = previous
            for future in list(pending):
                future.cancel()
        if bg_thread is not None:
            _stop_background_loop(loop, bg_thread)
