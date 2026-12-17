"""Hermes read-only project document tools bound to a verified R2/K4 execution context."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import os
import secrets
import shutil
import stat
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import CancelledError
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..models.project_documents import (
    DocumentAccessError,
    DocumentDenyCode,
    DocumentReference,
    ProjectDocumentCiteRequest,
    ProjectDocumentContext,
    ProjectDocumentDownloadRequest,
    ProjectDocumentReadRequest,
    ProjectDocumentSearchRequest,
)
from .project_document_access import (
    ProjectDocumentContentTransport,
    ProjectDocumentPolicyClient,
    ReverifiedDocumentCache,
    current_project_document_context,
    default_content_transport,
    project_document_scope,
)
from .project_document_policy import ProjectDocumentPolicyEnforcer

TOOLSET_NAME = "xnobrain_project_documents"
TOOL_SEARCH = "project_document_search"
TOOL_READ = "project_document_read"
TOOL_DOWNLOAD = "project_document_download"
TOOL_CITE = "project_document_cite"
READ_ONLY_TOOL_NAMES = frozenset({TOOL_SEARCH, TOOL_READ, TOOL_DOWNLOAD, TOOL_CITE})

ENV_PROJECT_DOCUMENT_IPC = "XNOBRAIN_PROJECT_DOCUMENT_IPC_JSON"
IPC_SCHEMA_VERSION = 1
_MAX_IPC_REPORT_BYTES = 1024 * 1024
_VALID_DENY_CODES = frozenset(code.value for code in DocumentDenyCode)


class WorkerReportCollector:
    """Thread-safe process-local collector for accessed document refs and sticky auth failures."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._accessed: list[dict[str, str]] = []
        self._seen: set[tuple[str, str]] = set()
        self._sticky_failure: dict[str, Any] | None = None

    def record_accessed(self, file_id: str, version_id: str) -> None:
        cleaned_file = str(file_id or "").strip()
        cleaned_ver = str(version_id or "").strip()
        if not cleaned_file or not cleaned_ver:
            return
        try:
            ref = DocumentReference(file_id=cleaned_file, version_id=cleaned_ver)
        except ValidationError:
            return
        with self._lock:
            if ref.dedupe_key in self._seen:
                return
            self._seen.add(ref.dedupe_key)
            self._accessed.append({"file_id": ref.file_id, "version_id": ref.version_id})

    def record_failure(self, error: DocumentAccessError) -> None:
        payload = _failure_record_from_error(error)
        with self._lock:
            if self._sticky_failure is None:
                self._sticky_failure = payload

    def accessed_references(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(item) for item in self._accessed]

    def authorization_failure(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._sticky_failure) if self._sticky_failure is not None else None


def _failure_record_from_error(error: DocumentAccessError) -> dict[str, Any]:
    return {
        "code": error.code.value,
        "message": str(error.message or "Project document verification failed"),
        "step_blocked": bool(error.step_blocked),
        "retryable": bool(error.retryable),
    }


def _compute_ipc_mac(body: Mapping[str, Any], nonce: str) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hmac.new(nonce.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def _ipc_verification_error(
    message: str = "Project document worker IPC report is invalid",
) -> DocumentAccessError:
    return DocumentAccessError(
        DocumentDenyCode.VERIFICATION_FAILED,
        message,
        step_blocked=True,
        retryable=False,
    )


def _validate_ipc_references(raw_refs: Any) -> list[dict[str, str]]:
    if not isinstance(raw_refs, list):
        raise _ipc_verification_error("Malformed accessed_references in worker IPC report")
    validated: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_refs:
        if not isinstance(item, dict) or set(item.keys()) != {"file_id", "version_id"}:
            raise _ipc_verification_error("Malformed document reference entry in worker IPC report")
        file_id = item.get("file_id")
        version_id = item.get("version_id")
        if not isinstance(file_id, str) or not isinstance(version_id, str):
            raise _ipc_verification_error("Non-string document reference in worker IPC report")
        try:
            ref = DocumentReference(file_id=file_id, version_id=version_id)
        except ValidationError as error:
            raise _ipc_verification_error(
                "Invalid document reference identifier in worker IPC report"
            ) from error
        if ref.dedupe_key in seen:
            continue
        seen.add(ref.dedupe_key)
        validated.append({"file_id": ref.file_id, "version_id": ref.version_id})
    return validated


def _validate_ipc_failure(raw_failure: Any) -> dict[str, Any] | None:
    if raw_failure is None:
        return None
    if not isinstance(raw_failure, dict):
        raise _ipc_verification_error("Malformed authorization_failure in worker IPC report")
    allowed_keys = {"code", "message", "step_blocked", "retryable"}
    if set(raw_failure.keys()) != allowed_keys:
        raise _ipc_verification_error("Unexpected authorization_failure keys in worker IPC report")
    code = raw_failure.get("code")
    message = raw_failure.get("message")
    step_blocked = raw_failure.get("step_blocked")
    retryable = raw_failure.get("retryable")
    if (
        not isinstance(code, str)
        or code not in _VALID_DENY_CODES
        or not isinstance(message, str)
        or not message.strip()
        or not isinstance(step_blocked, bool)
        or not isinstance(retryable, bool)
    ):
        raise _ipc_verification_error("Invalid authorization_failure fields in worker IPC report")
    return {
        "code": code,
        "message": message.strip(),
        "step_blocked": step_blocked,
        "retryable": retryable,
    }


class WorkerDocumentIPCChannel:
    """Parent-side private IPC report channel for one worker subprocess."""

    def __init__(
        self,
        *,
        temp_dir: Path,
        report_path: Path,
        nonce: str,
        context: ProjectDocumentContext,
    ) -> None:
        self.temp_dir = temp_dir
        self.report_path = report_path
        self.nonce = nonce
        self.context = context

    def env_value(self) -> str:
        return json.dumps(
            {"path": str(self.report_path), "nonce": self.nonce},
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def read_and_validate(self) -> dict[str, Any]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(self.report_path), flags)
        except OSError as error:
            raise _ipc_verification_error("Missing project document worker IPC report") from error
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise _ipc_verification_error("Worker IPC report is not a regular file")
            if st.st_size <= 0 or st.st_size > _MAX_IPC_REPORT_BYTES:
                raise _ipc_verification_error("Worker IPC report size is invalid")
            chunks: list[bytes] = []
            remaining = _MAX_IPC_REPORT_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw_bytes = b"".join(chunks)
        finally:
            os.close(fd)
        if not raw_bytes or len(raw_bytes) > _MAX_IPC_REPORT_BYTES:
            raise _ipc_verification_error("Worker IPC report size is invalid")
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _ipc_verification_error("Malformed JSON in worker IPC report") from error
        if not isinstance(payload, dict):
            raise _ipc_verification_error("Worker IPC report must be a JSON object")
        mac = payload.get("mac")
        if not isinstance(mac, str) or not mac:
            raise _ipc_verification_error("Missing MAC in worker IPC report")
        body = {k: v for k, v in payload.items() if k != "mac"}
        expected_mac = _compute_ipc_mac(body, self.nonce)
        if not hmac.compare_digest(mac, expected_mac):
            raise _ipc_verification_error("Worker IPC report MAC verification failed")
        schema_version = body.get("schema_version")
        if type(schema_version) is not int or schema_version != IPC_SCHEMA_VERSION:
            raise _ipc_verification_error("Unsupported worker IPC report schema_version")
        nonce = body.get("nonce")
        if not isinstance(nonce, str) or not hmac.compare_digest(nonce, self.nonce):
            raise _ipc_verification_error("Worker IPC report nonce mismatch")
        if (
            body.get("organization_id") != self.context.organization_id
            or body.get("project_id") != self.context.project_id
            or body.get("run_id") != self.context.run_id
        ):
            raise _ipc_verification_error("Worker IPC report execution scope mismatch")
        accessed = _validate_ipc_references(body.get("accessed_references"))
        failure = _validate_ipc_failure(body.get("authorization_failure"))
        return {
            "accessed_references": accessed,
            "authorization_failure": failure,
        }

    def cleanup(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)


def create_worker_ipc_channel(context: ProjectDocumentContext) -> WorkerDocumentIPCChannel:
    """Create a private 0700 temp directory and random nonce for trusted worker IPC."""
    temp_dir = Path(tempfile.mkdtemp(prefix="xnobrain-doc-ipc-"))
    os.chmod(temp_dir, 0o700)
    return WorkerDocumentIPCChannel(
        temp_dir=temp_dir,
        report_path=temp_dir / "report.json",
        nonce=secrets.token_hex(32),
        context=context,
    )


def parse_worker_ipc_config(raw: str) -> tuple[Path, str]:
    """Validate and unpack parent-supplied worker IPC config."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Project document worker IPC configuration is required",
            step_blocked=True,
        )
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as error:
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Project document worker IPC configuration is invalid",
            step_blocked=True,
        ) from error
    if not isinstance(parsed, dict):
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Project document worker IPC configuration must be an object",
            step_blocked=True,
        )
    raw_path = parsed.get("path")
    nonce = parsed.get("nonce")
    if (
        not isinstance(raw_path, str)
        or not raw_path.strip()
        or not isinstance(nonce, str)
        or len(nonce.strip()) < 16
    ):
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Project document worker IPC configuration is incomplete",
            step_blocked=True,
        )
    report_path = Path(raw_path.strip())
    if not report_path.is_absolute():
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Project document worker IPC report path must be absolute",
            step_blocked=True,
        )
    return report_path, nonce.strip()


def write_worker_ipc_report(
    report_path: Path,
    nonce: str,
    context: ProjectDocumentContext,
    *,
    accessed_references: Sequence[Mapping[str, str]] = (),
    authorization_failure: Mapping[str, Any] | None = None,
) -> None:
    """Write a MAC-authenticated structured document report to the parent's private IPC file."""
    cleaned_refs = _validate_ipc_references(
        [
            {
                "file_id": str(item.get("file_id") or ""),
                "version_id": str(item.get("version_id") or ""),
            }
            for item in accessed_references
            if isinstance(item, Mapping)
        ]
    )
    cleaned_failure = (
        _validate_ipc_failure(dict(authorization_failure))
        if authorization_failure is not None
        else None
    )
    body: dict[str, Any] = {
        "schema_version": IPC_SCHEMA_VERSION,
        "nonce": nonce,
        "organization_id": context.organization_id,
        "project_id": context.project_id,
        "run_id": context.run_id,
        "accessed_references": cleaned_refs,
        "authorization_failure": cleaned_failure,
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


_LOCK = threading.RLock()
_ACTIVE_COLLECTOR: WorkerReportCollector | None = None
_BINDINGS: dict[
    str,
    tuple[
        ProjectDocumentContext,
        ProjectDocumentPolicyEnforcer,
        asyncio.AbstractEventLoop,
        set[Any],
        list[dict[str, str]],
        list[dict[str, Any]],
        WorkerReportCollector | None,
    ],
] = {}
_SCHEMAS: dict[str, dict[str, Any]] = {}


def set_worker_collector(collector: WorkerReportCollector | None) -> WorkerReportCollector | None:
    """Install or clear the process-wide worker report collector, returning the previous one."""
    global _ACTIVE_COLLECTOR
    with _LOCK:
        previous = _ACTIVE_COLLECTOR
        _ACTIVE_COLLECTOR = collector
        return previous


def has_active_binding() -> bool:
    """Return True when a verified project document context is bound for tool execution."""
    with _LOCK:
        if _BINDINGS:
            return True
    return current_project_document_context() is not None


def _record_accessed_reference(session_id: str, file_id: str, version_id: str) -> None:
    if not file_id or not version_id:
        return
    with _LOCK:
        binding = _BINDINGS.get(session_id) if session_id else None
        collector = binding[6] if binding is not None else _ACTIVE_COLLECTOR
        if binding is not None:
            accessed = binding[4]
            key = (file_id, version_id)
            if not any((item["file_id"], item["version_id"]) == key for item in accessed):
                accessed.append({"file_id": file_id, "version_id": version_id})
        if collector is not None:
            collector.record_accessed(file_id, version_id)


def _record_authorization_failure(session_id: str, error: DocumentAccessError) -> None:
    record = _failure_record_from_error(error)
    with _LOCK:
        binding = _BINDINGS.get(session_id) if session_id else None
        collector = binding[6] if binding is not None else _ACTIVE_COLLECTOR
        if binding is not None:
            failures = binding[5]
            if not failures:
                failures.append(record)
        if collector is not None:
            collector.record_failure(error)


def accessed_references(session_id: str) -> list[dict[str, str]]:
    """Return exact (file_id, version_id) pairs accessed during the active session."""
    if not session_id:
        return []
    with _LOCK:
        binding = _BINDINGS.get(session_id)
        if binding is None:
            return []
        return [dict(item) for item in binding[4]]


def authorization_failure(session_id: str) -> dict[str, Any] | None:
    """Return the sticky authorization failure recorded during the active session, if any."""
    if not session_id:
        return None
    with _LOCK:
        binding = _BINDINGS.get(session_id)
        if binding is None or not binding[5]:
            return None
        return dict(binding[5][0])


def _error_json(error: DocumentAccessError) -> str:
    return json.dumps(error.to_payload(), ensure_ascii=False)


def _ok_json(data: Any) -> str:
    return json.dumps({"success": True, "data": data}, ensure_ascii=False)


def _dispatch(
    session_id: str,
    coro_factory: Any,
) -> str:
    if not session_id:
        error = DocumentAccessError(
            DocumentDenyCode.CONTEXT_REQUIRED,
            "Verified project document session is required",
            step_blocked=True,
        )
        _record_authorization_failure("", error)
        return _error_json(error)
    with _LOCK:
        binding = _BINDINGS.get(session_id)
        if binding is None:
            error = DocumentAccessError(
                DocumentDenyCode.SESSION_MISMATCH,
                "No verified project document policy is bound to this session",
                step_blocked=True,
            )
            _record_authorization_failure(session_id, error)
            return _error_json(error)
        context, service, loop, pending, _accessed, _failures, _collector = binding
        future = asyncio.run_coroutine_threadsafe(coro_factory(context, service), loop)
        pending.add(future)
    try:
        return future.result(timeout=30.0)
    except CancelledError:
        error = DocumentAccessError(
            DocumentDenyCode.CONTEXT_REQUIRED,
            "Project document run is no longer active",
            step_blocked=True,
        )
        _record_authorization_failure(session_id, error)
        return _error_json(error)
    except DocumentAccessError as error:
        if error.step_blocked:
            _record_authorization_failure(session_id, error)
        return _error_json(error)
    except Exception:
        future.cancel()
        error = DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Project document verification failed",
            step_blocked=True,
            retryable=True,
        )
        _record_authorization_failure(session_id, error)
        return _error_json(error)
    finally:
        with _LOCK:
            pending.discard(future)


def call_search(args: Any, **kwargs: Any) -> str:
    try:
        request = ProjectDocumentSearchRequest.model_validate(args or {})
    except ValidationError:
        return _error_json(
            DocumentAccessError(
                DocumentDenyCode.INVALID_REQUEST,
                "Invalid project document search arguments",
                step_blocked=False,
            )
        )

    async def _run(context: ProjectDocumentContext, service: ProjectDocumentPolicyEnforcer) -> str:
        try:
            result = await service.search(
                context,
                query=request.query,
                limit=request.limit,
                cursor=request.cursor,
            )
        except DocumentAccessError as error:
            if error.code == DocumentDenyCode.ACCESS_DENIED and not error.step_blocked:
                raise DocumentAccessError(
                    error.code,
                    error.message,
                    step_blocked=True,
                    retryable=error.retryable,
                ) from error
            raise
        items = result.get("items") if isinstance(result, Mapping) else None
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                file_id = str(item.get("file_id") or "").strip()
                version_id = str(item.get("version_id") or "").strip()
                if file_id and version_id:
                    _record_accessed_reference(context.session_id, file_id, version_id)
        return _ok_json(result)

    return _dispatch(str(kwargs.get("session_id") or ""), _run)


def call_read(args: Any, **kwargs: Any) -> str:
    try:
        request = ProjectDocumentReadRequest.model_validate(args or {})
    except ValidationError:
        return _error_json(
            DocumentAccessError(
                DocumentDenyCode.INVALID_REQUEST,
                "Invalid project document read arguments",
                step_blocked=False,
            )
        )

    async def _run(context: ProjectDocumentContext, service: ProjectDocumentPolicyEnforcer) -> str:
        doc = await service.read(
            context,
            file_id=request.file_id,
            version_id=request.version_id,
            include_content=request.include_content,
        )
        _record_accessed_reference(context.session_id, doc.file_id, doc.version_id)
        return _ok_json(doc.model_dump(mode="json"))

    return _dispatch(str(kwargs.get("session_id") or ""), _run)


def call_download(args: Any, **kwargs: Any) -> str:
    try:
        request = ProjectDocumentDownloadRequest.model_validate(args or {})
    except ValidationError:
        return _error_json(
            DocumentAccessError(
                DocumentDenyCode.INVALID_REQUEST,
                "Invalid project document download arguments",
                step_blocked=False,
            )
        )

    async def _run(context: ProjectDocumentContext, service: ProjectDocumentPolicyEnforcer) -> str:
        grant = await service.authorize_download(
            context,
            file_id=request.file_id,
            version_id=request.version_id,
        )
        _record_accessed_reference(context.session_id, grant.file_id, grant.version_id)
        return _ok_json(grant.model_dump(mode="json"))

    return _dispatch(str(kwargs.get("session_id") or ""), _run)


def call_cite(args: Any, **kwargs: Any) -> str:
    try:
        request = ProjectDocumentCiteRequest.model_validate(args or {})
    except ValidationError:
        return _error_json(
            DocumentAccessError(
                DocumentDenyCode.INVALID_REQUEST,
                "Invalid project document citation arguments",
                step_blocked=False,
            )
        )

    async def _run(context: ProjectDocumentContext, service: ProjectDocumentPolicyEnforcer) -> str:
        citations = await service.verify_citations(context, references=request.references)
        for item in citations:
            _record_accessed_reference(context.session_id, item.file_id, item.version_id)
        return _ok_json({"citations": [item.model_dump(mode="json") for item in citations]})

    return _dispatch(str(kwargs.get("session_id") or ""), _run)


def _tool_definitions() -> list[tuple[str, dict[str, Any], Any]]:
    return [
        (
            TOOL_SEARCH,
            {
                "name": TOOL_SEARCH,
                "description": (
                    "Search project documents permitted by the current Control-verified "
                    "read policy. Read-only; scope and identity are platform-enforced."
                ),
                "parameters": ProjectDocumentSearchRequest.model_json_schema(),
            },
            call_search,
        ),
        (
            TOOL_READ,
            {
                "name": TOOL_READ,
                "description": (
                    "Read a specific project document by file_id (and optional version_id) "
                    "after live permission verification. Read-only."
                ),
                "parameters": ProjectDocumentReadRequest.model_json_schema(),
            },
            call_read,
        ),
        (
            TOOL_DOWNLOAD,
            {
                "name": TOOL_DOWNLOAD,
                "description": (
                    "Request a fresh, short-lived download reference for one permitted "
                    "project document version. Never cached; read-only."
                ),
                "parameters": ProjectDocumentDownloadRequest.model_json_schema(),
            },
            call_download,
        ),
        (
            TOOL_CITE,
            {
                "name": TOOL_CITE,
                "description": (
                    "Verify and return citations for referenced (file_id, version_id) pairs "
                    "under current permissions, preserving source and version disambiguation."
                ),
                "parameters": ProjectDocumentCiteRequest.model_json_schema(),
            },
            call_cite,
        ),
    ]


def register_tools() -> None:
    """Register read-only project document tools with the embedded Hermes tool registry."""
    from tools.registry import registry

    with _LOCK:
        registered_tools = getattr(registry, "_tools", None)
        for name, function, handler in _tool_definitions():
            if not isinstance(registered_tools, dict) or name not in registered_tools:
                registry.register(
                    name=name,
                    toolset=TOOLSET_NAME,
                    schema=function,
                    handler=handler,
                    check_fn=has_active_binding,
                )
            _SCHEMAS[name] = {"type": "function", "function": function}


def install_tools(agent: Any, session_id: str) -> bool:
    """Attach bound read-only project document tools directly onto an active Hermes AIAgent."""
    cleaned_session = str(session_id or "").strip()
    if not cleaned_session:
        return False
    with _LOCK:
        if cleaned_session not in _BINDINGS:
            return False
        if _SCHEMAS:
            schemas = [copy.deepcopy(_SCHEMAS[name]) for name in sorted(_SCHEMAS)]
        else:
            schemas = [
                {"type": "function", "function": copy.deepcopy(function)}
                for _, function, _ in _tool_definitions()
            ]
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
        READ_ONLY_TOOL_NAMES
    )
    return True


def strip_tools(agent: Any) -> None:
    """Remove project document tools from an unbound or auxiliary Hermes AIAgent."""
    existing_tools = getattr(agent, "tools", None)
    if isinstance(existing_tools, list):
        agent.tools = [
            tool
            for tool in existing_tools
            if not (
                isinstance(tool, dict)
                and tool.get("function", {}).get("name") in READ_ONLY_TOOL_NAMES
            )
        ]
    valid_names = getattr(agent, "valid_tool_names", None)
    if isinstance(valid_names, set):
        agent.valid_tool_names = valid_names - set(READ_ONLY_TOOL_NAMES)


def _start_background_loop() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _runner() -> None:
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    thread = threading.Thread(
        target=_runner,
        name="xnobrain-project-doc-loop",
        daemon=True,
    )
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


def tool_schemas() -> list[dict[str, Any]]:
    """Return copies of the read-only tool schemas for R2 to attach to bound runs."""
    with _LOCK:
        if _SCHEMAS:
            return [copy.deepcopy(_SCHEMAS[name]) for name in sorted(_SCHEMAS)]
    return [
        {"type": "function", "function": copy.deepcopy(function)}
        for _, function, _ in _tool_definitions()
    ]


@contextmanager
def bind_run(
    context: ProjectDocumentContext,
    *,
    client: ProjectDocumentPolicyClient | None = None,
    content_transport: ProjectDocumentContentTransport | None = None,
    cache: ReverifiedDocumentCache | None = None,
    register_with_engine: bool = True,
    collector: WorkerReportCollector | None = None,
) -> Iterator[ProjectDocumentPolicyEnforcer]:
    """R2 integration hook: bind a verified project document context for one run/step/retry.

    Binds both ContextVars (for async in-process callers) and the session table
    (for Hermes tool threads), and cancels any in-flight reads when the scope exits.
    """
    if not isinstance(context, ProjectDocumentContext):
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Verified project document context is required",
            step_blocked=True,
        )
    if not context.session_id:
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Project document tool binding requires a non-empty session_id",
            step_blocked=True,
        )
    if register_with_engine:
        register_tools()

    resolved_transport = (
        content_transport if content_transport is not None else default_content_transport(client)
    )
    service = ProjectDocumentPolicyEnforcer(
        client=client,
        content_transport=resolved_transport,
        cache=cache,
    )
    try:
        loop = asyncio.get_running_loop()
        bg_thread: threading.Thread | None = None
    except RuntimeError:
        loop, bg_thread = _start_background_loop()
    pending: set[Any] = set()
    accessed: list[dict[str, str]] = []
    sticky_failures: list[dict[str, Any]] = []
    previous = None
    with _LOCK:
        active_collector = collector if collector is not None else _ACTIVE_COLLECTOR
        previous = _BINDINGS.get(context.session_id)
        _BINDINGS[context.session_id] = (
            context,
            service,
            loop,
            pending,
            accessed,
            sticky_failures,
            active_collector,
        )

    try:
        with project_document_scope(
            context,
            client=client,
            content_transport=resolved_transport,
        ):
            yield service
    finally:
        with _LOCK:
            if previous is None:
                _BINDINGS.pop(context.session_id, None)
            else:
                _BINDINGS[context.session_id] = previous
            for future in list(pending):
                future.cancel()
        if bg_thread is not None:
            _stop_background_loop(loop, bg_thread)
