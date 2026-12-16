"""Invocation-level tool guard for workflow delivery gating and test isolation."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import stat
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..services.workflow_delivery_gate import WorkflowInvocationGate

ENV_WORKFLOW_INVOCATION_POLICY = "XNOBRAIN_WORKFLOW_INVOCATION_POLICY_JSON"
ENV_WORKFLOW_INVOCATION_IPC = "XNOBRAIN_WORKFLOW_INVOCATION_IPC_JSON"
WORKFLOW_IPC_SCHEMA_VERSION = 1
_MAX_WORKFLOW_IPC_REPORT_BYTES = 1024 * 1024
_VALID_INVOCATION_CATEGORIES = frozenset({"fetch", "process", "external_send"})
_VALID_INVOCATION_STATUSES = frozenset({"succeeded", "failed", "blocked", "dry_run"})
_VALID_BLOCKED_STATUSES = frozenset({"blocked", "dry_run"})

_ACTIVE_GATE: ContextVar[WorkflowInvocationGate | None] = ContextVar(
    "workflow_delivery_invocation_gate", default=None
)
_ACTIVE_EVALUATION: ContextVar[tuple[int, str, str | None] | None] = ContextVar(
    "workflow_delivery_active_evaluation", default=None
)
_SESSION_LOCK = Lock()
_SESSION_GATES: dict[str, WorkflowInvocationGate] = {}
_PROCESS_GATE: WorkflowInvocationGate | None = None
_INSTALL_LOCK = Lock()


class WorkflowInvocationGuardError(Exception):
    """Fail-closed error for workflow invocation policy or worker IPC failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "workflow_invocation_ipc_failed",
        status: int = 403,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def set_process_invocation_gate(
    gate: WorkflowInvocationGate | None,
) -> WorkflowInvocationGate | None:
    """Install or clear the single-stage worker process fallback gate."""
    global _PROCESS_GATE
    with _SESSION_LOCK:
        previous = _PROCESS_GATE
        _PROCESS_GATE = gate
        return previous


def current_invocation_gate(session_id: str | None = None) -> WorkflowInvocationGate | None:
    """Return the active WorkflowInvocationGate for this context, session, or worker process."""
    gate = _ACTIVE_GATE.get()
    if gate is not None:
        return gate
    sid = str(session_id or "").strip()
    with _SESSION_LOCK:
        if sid:
            found = _SESSION_GATES.get(sid)
            if found is not None:
                return found
        return _PROCESS_GATE


@contextmanager
def bind_invocation_gate(
    gate: WorkflowInvocationGate | None,
    *,
    session_id: str | None = None,
) -> Iterator[WorkflowInvocationGate | None]:
    """Bind an invocation-level delivery/isolation gate to the current execution scope."""
    if gate is None:
        yield None
        return
    token = _ACTIVE_GATE.set(gate)
    sid = str(session_id or "").strip()
    if sid:
        with _SESSION_LOCK:
            _SESSION_GATES[sid] = gate
    try:
        yield gate
    finally:
        _ACTIVE_GATE.reset(token)
        if sid:
            with _SESSION_LOCK:
                if _SESSION_GATES.get(sid) is gate:
                    _SESSION_GATES.pop(sid, None)


def _coerce_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, Mapping):
                    return dict(parsed)
            except ValueError:
                return {}
    return {}


def guard_tool_call(
    tool_name: str,
    arguments: Any = None,
    *,
    session_id: str | None = None,
    call_id: str | None = None,
    mcp_connection_id: str | None = None,
    mcp_server: str | None = None,
    skill_id: str | None = None,
    files: list[Mapping[str, Any]] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Check and record an actual tool invocation against the active workflow gate.

    Returns ``(True, None)`` when allowed (or when no workflow gate is bound),
    or ``(False, blocked_payload)`` when intercepted/denied.
    """
    gate = current_invocation_gate(session_id=session_id)
    if gate is None or not gate.policy_active:
        return True, None
    args_dict = _coerce_arguments(arguments)
    return gate.evaluate_invocation(
        tool_name,
        args_dict,
        call_id=call_id,
        mcp_connection_id=mcp_connection_id,
        mcp_server=mcp_server,
        skill_id=skill_id,
        files=files,
    )


def enforce_agent_tool_policy(agent: Any, gate: WorkflowInvocationGate) -> Any:
    """Enforce invocation-level tool policy on a Hermes AIAgent instance.

    - Empty allowed toolsets (``gate.deny_all``) clear ``agent.tools``,
      ``agent.valid_tool_names``, and ``agent.enabled_toolsets``.
    - Strips general-purpose bypass tools and non-allowed tools from ``agent.tools``.
    - Wraps ``agent._invoke_tool`` so every invocation is checked before execution.
    """
    if gate is None or not gate.policy_active:
        return agent

    if gate.deny_all or (not gate.allowed_toolsets and not gate.scoped_mcp_tools):
        if hasattr(agent, "tools"):
            agent.tools = []
        if hasattr(agent, "valid_tool_names"):
            agent.valid_tool_names = set()
        if hasattr(agent, "enabled_toolsets"):
            agent.enabled_toolsets = []
    else:
        existing_tools = list(getattr(agent, "tools", None) or [])
        filtered_tools = []
        for tool in existing_tools:
            if not isinstance(tool, Mapping):
                continue
            fn = tool.get("function")
            name = str(
                fn.get("name") if isinstance(fn, Mapping) else tool.get("name") or ""
            ).strip()
            if name and gate.is_tool_allowed(name):
                filtered_tools.append(tool)
        if hasattr(agent, "tools"):
            agent.tools = filtered_tools
        if hasattr(agent, "valid_tool_names"):
            agent.valid_tool_names = {
                str(
                    (t.get("function") or {}).get("name")
                    if isinstance(t.get("function"), Mapping)
                    else t.get("name") or ""
                ).strip()
                for t in filtered_tools
                if isinstance(t, Mapping)
            } - {""}
        if hasattr(agent, "enabled_toolsets"):
            agent.enabled_toolsets = list(gate.allowed_toolsets)

    original_invoke = getattr(agent, "_invoke_tool", None)
    if callable(original_invoke) and not getattr(
        original_invoke, "_xnobrain_delivery_guarded", False
    ):

        @wraps(original_invoke)
        def guarded_invoke(
            function_name: str, function_args: Any = None, *args: Any, **kwargs: Any
        ):
            call_id = kwargs.get("call_id") or kwargs.get("tool_call_id")
            return _execute_guarded_call(
                gate,
                function_name,
                function_args,
                call_id=call_id,
                invoke=lambda: original_invoke(function_name, function_args, *args, **kwargs),
            )

        guarded_invoke._xnobrain_delivery_guarded = True  # type: ignore[attr-defined]
        agent._invoke_tool = guarded_invoke

    original_delegate = getattr(agent, "_dispatch_delegate_task", None)
    if callable(original_delegate) and not getattr(
        original_delegate, "_xnobrain_delivery_guarded", False
    ):

        @wraps(original_delegate)
        def guarded_delegate(function_args: Any = None, *args: Any, **kwargs: Any):
            call_id = kwargs.get("call_id") or kwargs.get("tool_call_id")
            return _execute_guarded_call(
                gate,
                "delegate_task",
                function_args,
                call_id=call_id,
                invoke=lambda: original_delegate(function_args, *args, **kwargs),
            )

        guarded_delegate._xnobrain_delivery_guarded = True  # type: ignore[attr-defined]
        agent._dispatch_delegate_task = guarded_delegate

    return agent


def _execute_guarded_call(
    gate: WorkflowInvocationGate,
    function_name: str,
    function_args: Any,
    *,
    call_id: Any = None,
    invoke: Any,
) -> Any:
    """Evaluate one tool invocation against ``gate`` without double-recording nested dispatch."""
    resolved_call_id = (
        str(call_id).strip() if call_id is not None and str(call_id).strip() else None
    )
    marker = (id(gate), str(function_name or "").strip(), resolved_call_id)
    if _ACTIVE_EVALUATION.get() == marker:
        return invoke()
    allowed, blocked = gate.evaluate_invocation(
        function_name,
        _coerce_arguments(function_args),
        call_id=resolved_call_id,
    )
    if not allowed:
        return json.dumps(blocked or {"blocked": True, "code": "tool_not_allowed"})
    recorded_index = len(gate.invocations) - 1
    token = _ACTIVE_EVALUATION.set(marker)
    try:
        return invoke()
    except Exception:
        if 0 <= recorded_index < len(gate.invocations):
            gate.invocations[recorded_index]["status"] = "failed"
        raise
    finally:
        _ACTIVE_EVALUATION.reset(token)


def _install_inline_tool_executor_guards() -> bool:
    """Wrap Hermes inline tool executors so inline dispatch cannot bypass the invocation gate."""
    try:
        inline_mod = __import__(
            "agent.inline_tool_executors",
            fromlist=["INLINE_TOOL_EXECUTORS"],
        )
    except ImportError:
        return False
    executors = getattr(inline_mod, "INLINE_TOOL_EXECUTORS", None)
    if not isinstance(executors, dict):
        return False
    wrapped_any = False
    for tool_name, original_exec in list(executors.items()):
        if not callable(original_exec):
            continue
        if getattr(original_exec, "_xnobrain_delivery_guarded", False):
            wrapped_any = True
            continue

        @wraps(original_exec)
        def wrapped_inline(
            agent: Any,
            args: Any,
            ctx: Any,
            _tool_name: str = str(tool_name),
            _orig: Any = original_exec,
        ):
            session_id = str(getattr(agent, "session_id", "") or "").strip() or None
            gate = current_invocation_gate(session_id=session_id)
            if gate is not None and gate.policy_active:
                call_id = getattr(ctx, "tool_call_id", None)
                return _execute_guarded_call(
                    gate,
                    _tool_name,
                    args,
                    call_id=call_id,
                    invoke=lambda: _orig(agent, args, ctx),
                )
            return _orig(agent, args, ctx)

        wrapped_inline._xnobrain_delivery_guarded = True  # type: ignore[attr-defined]
        wrapped_inline._xnobrain_delivery_original = original_exec  # type: ignore[attr-defined]
        executors[tool_name] = wrapped_inline
        wrapped_any = True
    return wrapped_any


def install_handle_function_call_guard() -> bool:
    """Install an idempotent invocation-level guard on Hermes handle_function_call."""
    with _INSTALL_LOCK:
        installed = False
        for module_name in ("model_tools", "run_agent"):
            try:
                module = __import__(module_name, fromlist=["handle_function_call"])
            except ImportError:
                continue
            original = getattr(module, "handle_function_call", None)
            if not callable(original):
                continue
            if getattr(original, "_xnobrain_delivery_guarded", False):
                installed = True
                continue

            @wraps(original)
            def wrapped_handle(
                function_name: str,
                function_args: Any,
                *args: Any,
                _orig=original,
                **kwargs: Any,
            ):
                session_id = str(kwargs.get("session_id") or "").strip() or None
                gate = current_invocation_gate(session_id=session_id)
                if gate is not None and gate.policy_active:
                    call_id = kwargs.get("call_id") or kwargs.get("tool_call_id")
                    return _execute_guarded_call(
                        gate,
                        function_name,
                        function_args,
                        call_id=call_id,
                        invoke=lambda: _orig(function_name, function_args, *args, **kwargs),
                    )
                return _orig(function_name, function_args, *args, **kwargs)

            wrapped_handle._xnobrain_delivery_guarded = True  # type: ignore[attr-defined]
            wrapped_handle._xnobrain_delivery_original = original  # type: ignore[attr-defined]
            module.handle_function_call = wrapped_handle
            installed = True
        _install_inline_tool_executor_guards()
        return installed


def _compute_ipc_mac(body: Mapping[str, Any], nonce: str) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hmac.new(nonce.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def _validate_string_list(raw: Any, field_name: str) -> list[str]:
    if not isinstance(raw, list):
        raise WorkflowInvocationGuardError(
            f"Malformed {field_name} in workflow invocation policy",
            code="workflow_invocation_policy_invalid",
        )
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise WorkflowInvocationGuardError(
                f"Non-string entry in {field_name}",
                code="workflow_invocation_policy_invalid",
            )
        value = item.strip()
        if value:
            cleaned.append(value)
    return cleaned


def _validate_ipc_invocations(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise WorkflowInvocationGuardError("Malformed invocations in workflow guard IPC report")
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise WorkflowInvocationGuardError(
                "Malformed invocation entry in workflow guard IPC report"
            )
        call_id = item.get("id")
        name = item.get("name")
        category = item.get("category")
        status = item.get("status")
        if (
            not isinstance(call_id, str)
            or not call_id.strip()
            or not isinstance(name, str)
            or not name.strip()
            or not isinstance(category, str)
            or category not in _VALID_INVOCATION_CATEGORIES
            or not isinstance(status, str)
            or status not in _VALID_INVOCATION_STATUSES
        ):
            raise WorkflowInvocationGuardError(
                "Invalid invocation fields in workflow guard IPC report"
            )
        cleaned_id = call_id.strip()
        if cleaned_id in seen_ids:
            continue
        seen_ids.add(cleaned_id)
        entry: dict[str, Any] = {
            "id": cleaned_id,
            "name": name.strip(),
            "category": category,
            "step_id": str(item["step_id"]).strip() if item.get("step_id") is not None else None,
            "skill_id": str(item["skill_id"]).strip() if item.get("skill_id") is not None else None,
            "mcp_connection_id": (
                str(item["mcp_connection_id"]).strip()
                if item.get("mcp_connection_id") is not None
                else None
            ),
            "mcp_server": (
                str(item["mcp_server"]).strip() if item.get("mcp_server") is not None else None
            ),
            "status": status,
            "occurred_at": str(item.get("occurred_at") or "").strip(),
        }
        validated.append(entry)
    return validated


def _validate_ipc_blocked_actions(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise WorkflowInvocationGuardError("Malformed blocked_actions in workflow guard IPC report")
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise WorkflowInvocationGuardError(
                "Malformed blocked action entry in workflow guard IPC report"
            )
        action_id = item.get("action_id")
        tool_name = item.get("tool_name")
        dest_digest = item.get("destination_digest")
        status = item.get("status")
        target = item.get("target")
        payload = item.get("payload")
        files = item.get("files")
        artifact_digests = item.get("artifact_digests")
        if (
            not isinstance(action_id, str)
            or not action_id.strip()
            or not isinstance(tool_name, str)
            or not tool_name.strip()
            or not isinstance(dest_digest, str)
            or not dest_digest.strip()
            or not isinstance(status, str)
            or status not in _VALID_BLOCKED_STATUSES
            or not isinstance(target, dict)
            or not isinstance(payload, dict)
            or not isinstance(files, list)
            or not isinstance(artifact_digests, list)
            or not all(isinstance(d, str) for d in artifact_digests)
        ):
            raise WorkflowInvocationGuardError(
                "Invalid blocked action fields in workflow guard IPC report"
            )
        cleaned_id = action_id.strip()
        if cleaned_id in seen_ids:
            continue
        seen_ids.add(cleaned_id)
        validated.append(dict(item))
    return validated


def serialize_worker_invocation_policy(
    gate: WorkflowInvocationGate,
    *,
    nonce: str,
    session_id: str | None = None,
) -> str:
    """Serialize and MAC-authenticate a WorkflowInvocationGate for a worker subprocess."""
    body: dict[str, Any] = {
        "schema_version": WORKFLOW_IPC_SCHEMA_VERSION,
        "nonce": nonce,
        "run_id": str(gate.run_id),
        "step_id": gate.step_id,
        "session_id": str(session_id or "").strip(),
        "is_test_run": bool(gate.is_test_run),
        "require_result_review": bool(gate.require_result_review),
        "allowed_toolsets": list(gate.allowed_toolsets),
        "configured_toolsets": list(gate.configured_toolsets),
        "scoped_mcp_tools": list(gate.scoped_mcp_tools),
        "deny_all": bool(gate.deny_all),
    }
    payload = {**body, "mac": _compute_ipc_mac(body, nonce)}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def deserialize_worker_invocation_policy(
    raw: str,
    *,
    nonce: str,
) -> tuple[WorkflowInvocationGate, str]:
    """Verify MAC and reconstruct a fail-closed WorkflowInvocationGate in the worker."""
    from ..services.workflow_delivery_gate import (
        WorkflowInvocationGate,
        filter_toolsets_for_execution,
    )

    cleaned = str(raw or "").strip()
    if not cleaned:
        raise WorkflowInvocationGuardError(
            "Workflow invocation policy is missing",
            code="workflow_invocation_policy_invalid",
        )
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as error:
        raise WorkflowInvocationGuardError(
            "Workflow invocation policy is malformed JSON",
            code="workflow_invocation_policy_invalid",
        ) from error
    if not isinstance(parsed, dict):
        raise WorkflowInvocationGuardError(
            "Workflow invocation policy must be a JSON object",
            code="workflow_invocation_policy_invalid",
        )
    mac = parsed.get("mac")
    if not isinstance(mac, str) or not mac:
        raise WorkflowInvocationGuardError(
            "Missing MAC in workflow invocation policy",
            code="workflow_invocation_policy_invalid",
        )
    body = {k: v for k, v in parsed.items() if k != "mac"}
    expected_mac = _compute_ipc_mac(body, nonce)
    if not hmac.compare_digest(mac, expected_mac):
        raise WorkflowInvocationGuardError(
            "Workflow invocation policy MAC verification failed",
            code="workflow_invocation_policy_invalid",
        )
    schema_version = body.get("schema_version")
    if type(schema_version) is not int or schema_version != WORKFLOW_IPC_SCHEMA_VERSION:
        raise WorkflowInvocationGuardError(
            "Unsupported workflow invocation policy schema_version",
            code="workflow_invocation_policy_invalid",
        )
    body_nonce = body.get("nonce")
    if not isinstance(body_nonce, str) or not hmac.compare_digest(body_nonce, nonce):
        raise WorkflowInvocationGuardError(
            "Workflow invocation policy nonce mismatch",
            code="workflow_invocation_policy_invalid",
        )
    run_id = body.get("run_id")
    step_id = body.get("step_id")
    session_id = body.get("session_id")
    is_test_run = body.get("is_test_run")
    require_result_review = body.get("require_result_review")
    deny_all = body.get("deny_all")
    if (
        not isinstance(run_id, str)
        or not run_id.strip()
        or (step_id is not None and not isinstance(step_id, str))
        or not isinstance(session_id, str)
        or not isinstance(is_test_run, bool)
        or not isinstance(require_result_review, bool)
        or not isinstance(deny_all, bool)
    ):
        raise WorkflowInvocationGuardError(
            "Invalid fields in workflow invocation policy",
            code="workflow_invocation_policy_invalid",
        )
    allowed_raw = _validate_string_list(body.get("allowed_toolsets"), "allowed_toolsets")
    configured_raw = _validate_string_list(body.get("configured_toolsets"), "configured_toolsets")
    scoped_mcp_raw = (
        _validate_string_list(body.get("scoped_mcp_tools"), "scoped_mcp_tools")
        if body.get("scoped_mcp_tools") is not None
        else []
    )
    scoped_mcp = tuple(
        str(t).strip().casefold()
        for t in scoped_mcp_raw
        if str(t).strip().casefold().startswith("xno_mcp__")
    )
    filtered_allowed, _ = filter_toolsets_for_execution(
        allowed_raw,
        is_test_run=is_test_run,
        require_result_review=require_result_review,
        allow_scoped_mcp=bool(scoped_mcp),
    )
    effective_deny_all = bool(deny_all or (len(filtered_allowed) == 0 and len(scoped_mcp) == 0))
    gate = WorkflowInvocationGate(
        run_id=run_id.strip(),
        step_id=step_id,
        is_test_run=is_test_run,
        require_result_review=require_result_review,
        allowed_toolsets=() if effective_deny_all else tuple(filtered_allowed),
        configured_toolsets=tuple(configured_raw),
        scoped_mcp_tools=scoped_mcp,
        deny_all=effective_deny_all,
    )
    return gate, session_id.strip()


class WorkerInvocationIPCChannel:
    """Parent-side private MAC-authenticated IPC channel for workflow invocation guard reports."""

    def __init__(
        self,
        *,
        temp_dir: Path,
        report_path: Path,
        nonce: str,
        gate: WorkflowInvocationGate,
        session_id: str = "",
    ) -> None:
        self.temp_dir = temp_dir
        self.report_path = report_path
        self.nonce = nonce
        self.gate = gate
        self.session_id = str(session_id or "").strip()

    def env_value(self) -> str:
        return json.dumps(
            {"path": str(self.report_path), "nonce": self.nonce},
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def policy_env_value(self) -> str:
        return serialize_worker_invocation_policy(
            self.gate,
            nonce=self.nonce,
            session_id=self.session_id,
        )

    def read_and_validate(self) -> dict[str, Any]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(self.report_path), flags)
        except OSError as error:
            raise WorkflowInvocationGuardError(
                "Missing workflow invocation guard worker IPC report"
            ) from error
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WorkflowInvocationGuardError(
                    "Workflow invocation guard IPC report is not a regular file"
                )
            if st.st_size <= 0 or st.st_size > _MAX_WORKFLOW_IPC_REPORT_BYTES:
                raise WorkflowInvocationGuardError(
                    "Workflow invocation guard IPC report size is invalid"
                )
            chunks: list[bytes] = []
            remaining = _MAX_WORKFLOW_IPC_REPORT_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw_bytes = b"".join(chunks)
        finally:
            os.close(fd)
        if not raw_bytes or len(raw_bytes) > _MAX_WORKFLOW_IPC_REPORT_BYTES:
            raise WorkflowInvocationGuardError(
                "Workflow invocation guard IPC report size is invalid"
            )
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WorkflowInvocationGuardError(
                "Malformed JSON in workflow invocation guard IPC report"
            ) from error
        if not isinstance(payload, dict):
            raise WorkflowInvocationGuardError(
                "Workflow invocation guard IPC report must be a JSON object"
            )
        mac = payload.get("mac")
        if not isinstance(mac, str) or not mac:
            raise WorkflowInvocationGuardError(
                "Missing MAC in workflow invocation guard IPC report"
            )
        body = {k: v for k, v in payload.items() if k != "mac"}
        expected_mac = _compute_ipc_mac(body, self.nonce)
        if not hmac.compare_digest(mac, expected_mac):
            raise WorkflowInvocationGuardError(
                "Workflow invocation guard IPC report MAC verification failed"
            )
        schema_version = body.get("schema_version")
        if type(schema_version) is not int or schema_version != WORKFLOW_IPC_SCHEMA_VERSION:
            raise WorkflowInvocationGuardError(
                "Unsupported workflow invocation guard IPC schema_version"
            )
        nonce = body.get("nonce")
        if not isinstance(nonce, str) or not hmac.compare_digest(nonce, self.nonce):
            raise WorkflowInvocationGuardError(
                "Workflow invocation guard IPC report nonce mismatch"
            )
        if (
            body.get("run_id") != self.gate.run_id
            or body.get("step_id") != self.gate.step_id
            or body.get("is_test_run") is not bool(self.gate.is_test_run)
            or body.get("require_result_review") is not bool(self.gate.require_result_review)
            or body.get("deny_all") is not bool(self.gate.deny_all)
        ):
            raise WorkflowInvocationGuardError(
                "Workflow invocation guard IPC report execution scope mismatch"
            )
        if body.get("gate_verified") is not True:
            raise WorkflowInvocationGuardError(
                "Worker did not verify invocation guard installation"
            )
        invocations = _validate_ipc_invocations(body.get("invocations"))
        blocked_actions = _validate_ipc_blocked_actions(body.get("blocked_actions"))
        return {
            "invocations": invocations,
            "blocked_actions": blocked_actions,
        }

    def cleanup(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)


def create_worker_invocation_ipc_channel(
    gate: WorkflowInvocationGate,
    *,
    session_id: str | None = None,
) -> WorkerInvocationIPCChannel:
    """Create a private 0700 temp directory and random nonce for workflow guard IPC."""
    temp_dir = Path(tempfile.mkdtemp(prefix="xnobrain-wf-gate-ipc-"))
    os.chmod(temp_dir, 0o700)
    return WorkerInvocationIPCChannel(
        temp_dir=temp_dir,
        report_path=temp_dir / "report.json",
        nonce=secrets.token_hex(32),
        gate=gate,
        session_id=str(session_id or "").strip(),
    )


def parse_worker_invocation_ipc_config(raw: str) -> tuple[Path, str]:
    """Validate and unpack parent-supplied workflow guard IPC config."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise WorkflowInvocationGuardError(
            "Workflow invocation guard IPC configuration is required",
            code="workflow_invocation_policy_invalid",
        )
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as error:
        raise WorkflowInvocationGuardError(
            "Workflow invocation guard IPC configuration is invalid",
            code="workflow_invocation_policy_invalid",
        ) from error
    if not isinstance(parsed, dict):
        raise WorkflowInvocationGuardError(
            "Workflow invocation guard IPC configuration must be an object",
            code="workflow_invocation_policy_invalid",
        )
    raw_path = parsed.get("path")
    nonce = parsed.get("nonce")
    if (
        not isinstance(raw_path, str)
        or not raw_path.strip()
        or not isinstance(nonce, str)
        or len(nonce.strip()) < 16
    ):
        raise WorkflowInvocationGuardError(
            "Workflow invocation guard IPC configuration is incomplete",
            code="workflow_invocation_policy_invalid",
        )
    report_path = Path(raw_path.strip())
    if not report_path.is_absolute():
        raise WorkflowInvocationGuardError(
            "Workflow invocation guard IPC report path must be absolute",
            code="workflow_invocation_policy_invalid",
        )
    return report_path, nonce.strip()


def write_worker_invocation_ipc_report(
    report_path: Path,
    nonce: str,
    gate: WorkflowInvocationGate,
    *,
    gate_verified: bool = True,
) -> None:
    """Write a MAC-authenticated workflow invocation report to the parent's private IPC file."""
    invocations = _validate_ipc_invocations(list(gate.invocations))
    blocked_actions = _validate_ipc_blocked_actions(list(gate.blocked_actions))
    body: dict[str, Any] = {
        "schema_version": WORKFLOW_IPC_SCHEMA_VERSION,
        "nonce": nonce,
        "run_id": str(gate.run_id),
        "step_id": gate.step_id,
        "is_test_run": bool(gate.is_test_run),
        "require_result_review": bool(gate.require_result_review),
        "deny_all": bool(gate.deny_all),
        "gate_verified": bool(gate_verified),
        "invocations": invocations,
        "blocked_actions": blocked_actions,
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


def merge_invocation_report_into_gate(
    gate: WorkflowInvocationGate | None,
    report: Mapping[str, Any] | None,
) -> None:
    """Merge validated worker IPC invocations and blocked actions into the parent gate."""
    if gate is None or not isinstance(report, Mapping):
        return
    seen_inv = {str(item.get("id") or "") for item in gate.invocations if isinstance(item, Mapping)}
    raw_invs = report.get("invocations")
    if isinstance(raw_invs, Sequence):
        for item in raw_invs:
            if not isinstance(item, Mapping):
                continue
            call_id = str(item.get("id") or "").strip()
            if call_id and call_id in seen_inv:
                continue
            if call_id:
                seen_inv.add(call_id)
            gate.invocations.append(dict(item))
    seen_blocked = {
        str(item.get("action_id") or "")
        for item in gate.blocked_actions
        if isinstance(item, Mapping)
    }
    raw_blocked = report.get("blocked_actions")
    if isinstance(raw_blocked, Sequence):
        for item in raw_blocked:
            if not isinstance(item, Mapping):
                continue
            action_id = str(item.get("action_id") or "").strip()
            if action_id and action_id in seen_blocked:
                continue
            if action_id:
                seen_blocked.add(action_id)
            gate.blocked_actions.append(dict(item))
