"""Control K4 v2 authorize-read adapter, context propagation, and re-verified cache for R3."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlparse

import httpx
from pydantic import ValidationError

from ..models.project_documents import (
    PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION,
    AuthorizedDocumentItem,
    AuthorizeReadDecision,
    DocumentAccessError,
    DocumentCandidate,
    DocumentContent,
    DocumentDenyCode,
    DocumentReadAction,
    DocumentReference,
    ExecutionTrigger,
    ProjectDocumentContext,
)

_CURRENT_CONTEXT: ContextVar[ProjectDocumentContext | None] = ContextVar(
    "xnobrain_project_document_context", default=None
)
_CURRENT_CLIENT: ContextVar[ProjectDocumentPolicyClient | None] = ContextVar(
    "xnobrain_project_document_client", default=None
)
_CURRENT_CONTENT_TRANSPORT: ContextVar[ProjectDocumentContentTransport | None] = ContextVar(
    "xnobrain_project_document_content_transport", default=None
)

_CONTROL_V2_INTERNAL_ORGS_PATH = "/xnobrain/api/control/internal/v2/organizations"
ENV_PROJECT_DOCUMENT_CONTEXT = "XNOBRAIN_PROJECT_DOCUMENT_CONTEXT_JSON"
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_DEFAULT_TIMEOUT_SECONDS = 15.0
_DEFAULT_TERMINALIZE_RETRY_DELAY_SECONDS = 1.0
_MAX_TERMINALIZE_RETRY_DELAY_SECONDS = 300.0
_TERMINALIZE_WARN_ATTEMPTS_THRESHOLD = 5
_TERMINALIZATION_JOURNAL_FILENAME = "project-document-terminalizations.json"
_TERMINALIZATION_JOURNAL_LOCK = threading.RLock()
_WORKSPACE_FLUSH_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}
_WORKSPACE_FLUSH_LOCKS_GUARD = threading.Lock()
_logger = logging.getLogger(__name__)


class TerminalizationJournalError(RuntimeError):
    """Raised when the durable terminalization journal is corrupt, unsafe, or unwritable."""


@dataclass(frozen=True)
class _TerminalizeResult:
    outcome: str  # "ack" | "retry" | "hold"
    error_code: str | None = None
    retry_after_seconds: float | None = None
    version_skew: bool = False


def _parse_retry_after(raw: str | None, *, now: float) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
            seconds = dt.timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return None
    if seconds <= 0:
        return None
    return seconds


_DEFAULT_CACHE_MAX_ENTRIES = 256
_DEFAULT_CACHE_TTL_SECONDS = 300.0
_FORBIDDEN_DOWNLOAD_URL_MARKERS = (
    "://",
    "?",
    "#",
    "..",
    "token=",
    "sig=",
    "signature=",
    "x-amz-",
    "x-goog-",
)
_DELEGATION_ERROR_CODES = frozenset(
    {
        "delegator_revoked",
        "delegation_unverified",
        "delegation_revoked",
        "delegation_expired",
    }
)


class ProjectDocumentPolicyClient(Protocol):
    """Decision-only contract between R3 (Runtime) and K4 (Control v2 authorize-read)."""

    async def authorize_read(
        self,
        context: ProjectDocumentContext,
        *,
        action: DocumentReadAction,
        requested_file_ids: Sequence[str] = (),
        requested_version_ids: Mapping[str, str] | None = None,
    ) -> AuthorizeReadDecision: ...


class ProjectDocumentContentTransport(Protocol):
    """Separate content/metadata/download retrieval transport (distinct from authorize-read).

    Must ONLY be invoked after a live ``authorize_read`` decision permits the exact
    ``(file_id, version_id)`` pair. No default implementation is wired until Control
    exposes a supported internal Runtime document retrieval endpoint.
    """

    async def search_documents(
        self,
        context: ProjectDocumentContext,
        *,
        query: str,
        limit: int,
        cursor: str = "",
        allowed_items: Sequence[AuthorizedDocumentItem] = (),
    ) -> dict[str, Any]: ...

    async def fetch_document(
        self,
        context: ProjectDocumentContext,
        *,
        item: AuthorizedDocumentItem,
        include_content: bool = True,
    ) -> dict[str, Any]: ...

    async def issue_download_grant(
        self,
        context: ProjectDocumentContext,
        *,
        item: AuthorizedDocumentItem,
    ) -> dict[str, Any]: ...


def current_project_document_context() -> ProjectDocumentContext | None:
    """Return the active verified project document context, or None if unbound."""
    return _CURRENT_CONTEXT.get()


def current_project_document_client() -> ProjectDocumentPolicyClient | None:
    """Return the active K4 policy client bound for this execution, if any."""
    return _CURRENT_CLIENT.get()


def current_project_document_content_transport() -> ProjectDocumentContentTransport | None:
    """Return the active content retrieval transport bound for this execution, if any."""
    return _CURRENT_CONTENT_TRANSPORT.get()


@contextmanager
def project_document_scope(
    context: ProjectDocumentContext,
    client: ProjectDocumentPolicyClient | None = None,
    content_transport: ProjectDocumentContentTransport | None = None,
) -> Iterator[ProjectDocumentContext]:
    """Bind a verified project document context for the current async/thread scope."""
    if not isinstance(context, ProjectDocumentContext):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Verified project document context is required",
            step_blocked=True,
        )
    ctx_token = _CURRENT_CONTEXT.set(context)
    client_token = _CURRENT_CLIENT.set(client)
    transport_token = _CURRENT_CONTENT_TRANSPORT.set(content_transport)
    try:
        yield context
    finally:
        _CURRENT_CONTENT_TRANSPORT.reset(transport_token)
        _CURRENT_CLIENT.reset(client_token)
        _CURRENT_CONTEXT.reset(ctx_token)


def serialize_worker_context(context: ProjectDocumentContext) -> str:
    """Serialize a verified ProjectDocumentContext for a private worker subprocess."""
    if not isinstance(context, ProjectDocumentContext):
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Verified project document context is required",
            step_blocked=True,
        )
    return context.model_dump_json()


def deserialize_worker_context(raw: str) -> ProjectDocumentContext:
    """Validate a serialized ProjectDocumentContext passed to a worker subprocess."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise DocumentAccessError(
            DocumentDenyCode.CONTEXT_REQUIRED,
            "Verified project document context is required",
            step_blocked=True,
        )
    try:
        return ProjectDocumentContext.model_validate_json(cleaned)
    except ValidationError as error:
        raise DocumentAccessError(
            DocumentDenyCode.INVALID_CONTEXT,
            "Worker project document context is invalid",
            step_blocked=True,
        ) from error


def _control_url(override: str = "") -> str:
    return (override or os.getenv("RUNTIME_CONTROL_URL", "")).strip().rstrip("/")


def _is_valid_control_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _has_trusted_service_credentials(workspace_id: str = "", service_token: str = "") -> bool:
    resolved_workspace = (workspace_id or os.getenv("RUNTIME_WORKSPACE_ID", "")).strip()
    resolved_token = (service_token or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")).strip()
    return bool(
        resolved_workspace and resolved_token and not any(ch.isspace() for ch in resolved_token)
    )


def _safe_error_code(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        return str(code).strip().lower() if isinstance(code, str) else ""
    for key in ("reason", "code", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _parse_decision_payload(parsed: Any) -> AuthorizeReadDecision:
    if not isinstance(parsed, dict):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization response returned an invalid envelope",
            step_blocked=True,
        )
    body = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    if not isinstance(body, dict):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization response is missing decision payload",
            step_blocked=True,
        )
    revision = body.get("policy_revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization response has an invalid policy_revision",
            step_blocked=True,
        )
    raw_items = body.get("allowed_items")
    if not isinstance(raw_items, list):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization response has an invalid allowed_items list",
            step_blocked=True,
        )
    decision_value = body.get("decision")
    if decision_value not in {"allow", "deny"}:
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization response has an invalid decision",
            step_blocked=True,
        )

    parsed_items: list[AuthorizedDocumentItem] = []
    if decision_value == "allow":
        for entry in raw_items:
            if not isinstance(entry, dict):
                raise DocumentAccessError(
                    DocumentDenyCode.VERIFICATION_FAILED,
                    "Document authorization response contains a malformed allowed item",
                    step_blocked=True,
                )
            pinned_raw = entry.get("pinned", False)
            if not isinstance(pinned_raw, bool):
                raise DocumentAccessError(
                    DocumentDenyCode.VERIFICATION_FAILED,
                    "Document authorization response contains an invalid pinned flag",
                    step_blocked=True,
                )
            try:
                parsed_items.append(
                    AuthorizedDocumentItem.model_validate(
                        {
                            "file_id": entry.get("file_id"),
                            "version_id": entry.get("version_id"),
                            "source": entry.get("source"),
                            "pinned": pinned_raw,
                        }
                    )
                )
            except ValidationError as error:
                raise DocumentAccessError(
                    DocumentDenyCode.VERIFICATION_FAILED,
                    "Document authorization response contains an invalid allowed item",
                    step_blocked=True,
                ) from error

    reason_raw = body.get("reason")
    reason = str(reason_raw).strip() if isinstance(reason_raw, str) and reason_raw.strip() else None
    try:
        return AuthorizeReadDecision(
            decision=decision_value,
            policy_revision=revision,
            reason=reason,
            allowed_items=tuple(parsed_items),
        )
    except ValidationError as error:
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization response failed contract validation",
            step_blocked=True,
        ) from error


class ControlProjectDocumentClient:
    """Fail-closed HTTP client for Control K4 internal v2 authorize-read endpoint."""

    def __init__(
        self,
        *,
        base_url: str = "",
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        workspace_id: str = "",
        service_token: str = "",
        data_dir: Path | str | None = None,
        terminalize_retry_delay_seconds: float = _DEFAULT_TERMINALIZE_RETRY_DELAY_SECONDS,
        clock: Callable[[], float] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._workspace_id = workspace_id.strip()
        self._service_token = service_token.strip()
        self._data_dir = Path(data_dir) if data_dir is not None and str(data_dir).strip() else None
        self._terminalize_retry_delay_seconds = max(0.01, float(terminalize_retry_delay_seconds))
        self._clock: Callable[[], float] = clock or time.time
        self._rng: random.Random = rng or random.Random()
        self._memory_pending_terminalizations: dict[str, dict[str, Any]] = {}
        self._terminalize_retry_task: asyncio.Task[None] | None = None

    def _now(self) -> float:
        return float(self._clock())

    def _get_flush_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        path = self._terminalization_store_path()
        scope = str(path.resolve(strict=False)) if path is not None else f"memory:{id(self)}"
        key = (id(loop), scope)
        with _WORKSPACE_FLUSH_LOCKS_GUARD:
            lock = _WORKSPACE_FLUSH_LOCKS.get(key)
            if lock is None:
                lock = asyncio.Lock()
                _WORKSPACE_FLUSH_LOCKS[key] = lock
            return lock

    def _compute_terminalize_backoff(
        self, attempts: int, retry_after_seconds: float | None = None
    ) -> float:
        n = max(1, int(attempts))
        base = (
            self._terminalize_retry_delay_seconds * 2.0
            if self._terminalize_retry_delay_seconds < 1.0
            else 2.0
        )
        cap = min(_MAX_TERMINALIZE_RETRY_DELAY_SECONDS, base * (2 ** min(n - 1, 8)))
        delay = float(self._rng.uniform(cap / 2.0, cap))
        if retry_after_seconds is not None and retry_after_seconds > 0:
            delay = max(delay, float(retry_after_seconds))
        return delay

    def is_configured(self) -> bool:
        """Return True when a Control base URL is configured for live HTTP calls."""
        return bool(_control_url(self._base_url))

    def has_verified_configuration(self) -> bool:
        """Return True only when Control URL and trusted service credentials are configured."""
        return _is_valid_control_url(
            _control_url(self._base_url)
        ) and _has_trusted_service_credentials(self._workspace_id, self._service_token)

    def _endpoint(self, organization_id: str, project_id: str) -> str:
        base = _control_url(self._base_url)
        if not base:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document authorization service is unavailable",
                step_blocked=True,
                retryable=True,
            )
        encoded_org = quote(organization_id, safe="")
        encoded_project = quote(project_id, safe="")
        return (
            f"{base}{_CONTROL_V2_INTERNAL_ORGS_PATH}"
            f"/{encoded_org}/projects/{encoded_project}/authorize-read"
        )

    def _trusted_credentials(self, context: ProjectDocumentContext) -> tuple[str, str]:
        """Resolve trusted Runtime-to-Control credentials (never from tool/LLM args)."""
        workspace_id = (self._workspace_id or os.getenv("RUNTIME_WORKSPACE_ID", "")).strip()
        if context.read_grant:
            return context.read_grant, workspace_id
        service_token = (
            self._service_token or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
        ).strip()
        if service_token and workspace_id and not any(ch.isspace() for ch in service_token):
            return service_token, workspace_id
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Trusted credentials for document access verification are unavailable",
            step_blocked=True,
            retryable=False,
        )

    def _build_payload(
        self,
        context: ProjectDocumentContext,
        *,
        action: DocumentReadAction,
        requested_file_ids: Sequence[str],
        requested_version_ids: Mapping[str, str] | None,
    ) -> dict[str, Any]:
        # Never place bearer credentials in the JSON body; they travel only in Authorization.
        if context.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
            if not context.delegator_user_id:
                raise DocumentAccessError(
                    DocumentDenyCode.DELEGATION_UNVERIFIED,
                    "Scheduled runs require a verified delegator",
                    step_blocked=True,
                )
            delegator_user_id = context.delegator_user_id
        else:
            delegator_user_id = (
                context.delegator_user_id
                if context.delegator_user_id is not None
                else context.actor_user_id
            )
        binding_id = (context.binding_id or context.delegation_id or "").strip()
        attempt = int(context.attempt or 0)
        if not binding_id or attempt < 1:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Execution binding_id and attempt are required for document read authorization",
                step_blocked=True,
            )
        return {
            "execution_kind": context.trigger.value,
            "organization_id": context.organization_id,
            "project_id": context.project_id,
            "binding_id": binding_id,
            "attempt": attempt,
            "actor_user_id": context.actor_user_id,
            "delegator_user_id": delegator_user_id,
            "agent_id": context.agent_id,
            "run_id": context.run_id,
            "action": action.value,
            "requested_file_ids": list(requested_file_ids),
            "requested_version_ids": dict(requested_version_ids or {}),
        }

    def _execution_lifecycle_endpoint(
        self, organization_id: str, project_id: str, suffix: str
    ) -> str:
        base = _control_url(self._base_url)
        if not base:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document authorization service is unavailable",
                step_blocked=True,
                retryable=True,
            )
        encoded_org = quote(organization_id, safe="")
        encoded_project = quote(project_id, safe="")
        return (
            f"{base}{_CONTROL_V2_INTERNAL_ORGS_PATH}"
            f"/{encoded_org}/projects/{encoded_project}{suffix}"
        )

    async def activate_execution(
        self,
        context: ProjectDocumentContext,
        *,
        schedule_task_id: str = "",
    ) -> ProjectDocumentContext:
        """Per-workspace authenticated activation ack before starting a run/occurrence/attempt."""
        binding_id = (context.binding_id or context.delegation_id or "").strip()
        attempt = int(context.attempt or 0)
        if not binding_id or attempt < 1:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Execution binding_id and attempt are required for activation",
                step_blocked=True,
            )
        url = self._execution_lifecycle_endpoint(
            context.organization_id, context.project_id, "/executions/activate"
        )
        service_token = (
            self._service_token or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
        ).strip()
        workspace_id = (self._workspace_id or os.getenv("RUNTIME_WORKSPACE_ID", "")).strip()
        if not service_token or not workspace_id or any(ch.isspace() for ch in service_token):
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Trusted workspace credentials for execution activation are unavailable",
                step_blocked=True,
                retryable=False,
            )
        headers = {
            "Authorization": f"Bearer {service_token}",
            "Accept": "application/json",
            "X-XNOBrain-Workspace-ID": workspace_id,
            "X-XNOBrain-Contract-Version": PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION,
        }
        payload: dict[str, Any] = {
            "execution_kind": context.trigger.value,
            "organization_id": context.organization_id,
            "project_id": context.project_id,
            "binding_id": binding_id,
            "run_id": context.run_id,
            "attempt": attempt,
            "agent_id": context.agent_id,
        }
        resolved_sched = (schedule_task_id or context.schedule_task_id or "").strip()
        if resolved_sched:
            payload["schedule_task_id"] = resolved_sched
        token_bytes = service_token.encode("utf-8")

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > _MAX_RESPONSE_BYTES:
                            raise DocumentAccessError(
                                DocumentDenyCode.RESPONSE_TOO_LARGE,
                                "Execution activation response exceeded maximum allowed size",
                                step_blocked=True,
                            )
                    if token_bytes in chunks:
                        raise DocumentAccessError(
                            DocumentDenyCode.VERIFICATION_FAILED,
                            "Execution activation response failed safety check",
                            step_blocked=True,
                        )
                    if response.status_code != 200:
                        self._raise_for_status(context, response.status_code, bytes(chunks))
                    parsed = json.loads(chunks.decode("utf-8"))
        except DocumentAccessError:
            raise
        except (httpx.HTTPError, OSError, ValueError, TypeError) as error:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Execution activation service is unavailable",
                step_blocked=True,
                retryable=True,
            ) from error

        body = _unwrap_envelope(parsed)
        confirmed_binding_id = str(body.get("binding_id") or "").strip()
        confirmed_run_id = str(body.get("run_id") or "").strip()
        confirmed_status = str(body.get("status") or "").strip().lower()
        confirmed_attempt = body.get("attempt")
        if (
            not confirmed_binding_id
            or confirmed_run_id != context.run_id
            or confirmed_status != "active"
            or isinstance(confirmed_attempt, bool)
            or not isinstance(confirmed_attempt, int)
            or confirmed_attempt != attempt
        ):
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Execution activation returned an invalid confirmation",
                step_blocked=True,
            )
        if self._has_retryable_terminalizations():
            self._schedule_terminalize_retry()
        return context.model_copy(
            update={
                "binding_id": confirmed_binding_id,
                "delegation_id": confirmed_binding_id,
            }
        )

    def _terminalization_store_path(self) -> Path | None:
        if self._data_dir is not None:
            return self._data_dir / _TERMINALIZATION_JOURNAL_FILENAME
        raw_data_dir = (
            os.getenv("DATA_DIR", "").strip() or os.getenv("RUNTIME_DATA_DIR", "").strip()
        )
        if raw_data_dir:
            return Path(raw_data_dir) / _TERMINALIZATION_JOURNAL_FILENAME
        raw_home = (
            os.getenv("HERMES_ROOT_PROFILE", "").strip() or os.getenv("HERMES_HOME", "").strip()
        )
        if raw_home:
            return Path(raw_home) / "xnobrain" / _TERMINALIZATION_JOURNAL_FILENAME
        return None

    @staticmethod
    def _terminalization_key(entry: Mapping[str, Any]) -> str:
        return "|".join(
            (
                str(entry.get("organization_id") or "").strip(),
                str(entry.get("project_id") or "").strip(),
                str(entry.get("binding_id") or "").strip(),
                str(entry.get("run_id") or "").strip(),
                str(int(entry.get("attempt") or 0)),
            )
        )

    @staticmethod
    def _is_valid_terminalize_entry(entry: Mapping[str, Any]) -> bool:
        if not isinstance(entry, Mapping):
            return False
        for field in (
            "organization_id",
            "project_id",
            "binding_id",
            "run_id",
            "execution_kind",
            "status",
        ):
            val = entry.get(field)
            if not isinstance(val, str) or not val.strip():
                return False
        attempt = entry.get("attempt")
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            return False
        return True

    def _load_pending_terminalizations_locked(self) -> dict[str, dict[str, Any]]:
        path = self._terminalization_store_path()
        if path is None:
            return {k: dict(v) for k, v in self._memory_pending_terminalizations.items()}
        if path.is_symlink():
            raise TerminalizationJournalError("Refusing to read symlink terminalization journal")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(path), flags)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise TerminalizationJournalError(
                f"Unable to open terminalization journal: {type(exc).__name__}"
            ) from exc
        try:
            with os.fdopen(fd, "rb") as handle:
                raw_bytes = handle.read()
        except OSError as exc:
            raise TerminalizationJournalError(
                f"Unable to read terminalization journal: {type(exc).__name__}"
            ) from exc
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeError, ValueError, TypeError) as exc:
            raise TerminalizationJournalError(
                "Terminalization journal contains invalid JSON"
            ) from exc
        if not isinstance(raw, dict):
            raise TerminalizationJournalError("Terminalization journal root must be a JSON object")
        items = raw.get("pending")
        if not isinstance(items, dict):
            raise TerminalizationJournalError(
                "Terminalization journal is missing a valid pending map"
            )
        result: dict[str, dict[str, Any]] = {}
        for key, value in items.items():
            if (
                not isinstance(key, str)
                or not key.strip()
                or not isinstance(value, dict)
                or not self._is_valid_terminalize_entry(value)
            ):
                raise TerminalizationJournalError(
                    "Terminalization journal contains a malformed pending entry"
                )
            result[key] = dict(value)
        return result

    def _save_pending_terminalizations_locked(self, pending: Mapping[str, dict[str, Any]]) -> None:
        path = self._terminalization_store_path()
        if path is None:
            self._memory_pending_terminalizations = {k: dict(v) for k, v in pending.items()}
            return
        if path.is_symlink():
            raise TerminalizationJournalError(
                "Refusing to overwrite symlink terminalization journal"
            )
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        encoded = json.dumps(
            {"pending": dict(pending)},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
            try:
                dir_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except BaseException:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise

    def _upsert_pending_terminalization_with_revision(
        self, entry: dict[str, Any]
    ) -> tuple[str, str]:
        if not self._is_valid_terminalize_entry(entry):
            raise ValueError("Terminalization entry is missing required fields")
        key = self._terminalization_key(entry)
        revision = uuid.uuid4().hex
        now = self._now()
        with _TERMINALIZATION_JOURNAL_LOCK:
            pending = self._load_pending_terminalizations_locked()
            existing = pending.get(key)
            merged = dict(existing or {})
            merged.update(entry)
            merged["attempts"] = int(entry.get("attempts") or merged.get("attempts") or 0)
            entry_last_attempt = float(entry.get("last_attempt_at") or 0.0)
            existing_last_attempt = float((existing or {}).get("last_attempt_at") or 0.0)
            merged["last_attempt_at"] = max(entry_last_attempt, existing_last_attempt)
            merged["next_retry_at"] = float(entry.get("next_retry_at") or 0.0)
            merged["held"] = False
            merged.pop("held_reason", None)
            merged["revision"] = revision
            merged["updated_at"] = now
            pending[key] = merged
            self._save_pending_terminalizations_locked(pending)
        return key, revision

    def _upsert_pending_terminalization(self, entry: dict[str, Any]) -> str:
        key, _revision = self._upsert_pending_terminalization_with_revision(entry)
        return key

    def _remove_pending_terminalization(
        self, key: str, *, expected_revision: str | None = None
    ) -> None:
        with _TERMINALIZATION_JOURNAL_LOCK:
            pending = self._load_pending_terminalizations_locked()
            current = pending.get(key)
            if current is None:
                return
            if expected_revision is not None and current.get("revision") != expected_revision:
                return
            pending.pop(key, None)
            self._save_pending_terminalizations_locked(pending)

    def pending_terminalizations(self) -> list[dict[str, Any]]:
        """Return durably queued execution terminalizations awaiting retry or reconciliation."""
        with _TERMINALIZATION_JOURNAL_LOCK:
            pending = self._load_pending_terminalizations_locked()
        return [dict(item) for item in pending.values()]

    def _has_retryable_terminalizations(self) -> bool:
        try:
            pending = self.pending_terminalizations()
        except TerminalizationJournalError:
            return False
        return any(not bool(item.get("held")) for item in pending)

    def _next_retry_delay_seconds(self) -> float | None:
        try:
            pending = self.pending_terminalizations()
        except TerminalizationJournalError:
            return None
        retryable = [item for item in pending if not bool(item.get("held"))]
        if not retryable:
            return None
        now = self._now()
        earliest = min(float(item.get("next_retry_at") or 0.0) for item in retryable)
        wait = max(0.0, earliest - now)
        if wait == 0.0:
            return 0.0
        return min(_MAX_TERMINALIZE_RETRY_DELAY_SECONDS, wait)

    def release_held_terminalizations(self, keys: Sequence[str] | None = None) -> int:
        """Release held entries back to pending/due after payload or auth repair."""
        target_keys = set(keys) if keys is not None else None
        now = self._now()
        released = 0
        with _TERMINALIZATION_JOURNAL_LOCK:
            pending = self._load_pending_terminalizations_locked()
            for key, item in pending.items():
                if target_keys is not None and key not in target_keys:
                    continue
                if bool(item.get("held")):
                    item["held"] = False
                    item.pop("held_reason", None)
                    item["next_retry_at"] = 0.0
                    item["revision"] = uuid.uuid4().hex
                    item["updated_at"] = now
                    released += 1
            if released > 0:
                self._save_pending_terminalizations_locked(pending)
        return released

    def _snapshot_due_terminalizations(
        self, max_items: int
    ) -> list[tuple[str, dict[str, Any], str | None]]:
        now = self._now()
        with _TERMINALIZATION_JOURNAL_LOCK:
            pending = self._load_pending_terminalizations_locked()
        due: list[tuple[str, dict[str, Any]]] = []
        for key, item in pending.items():
            if bool(item.get("held")):
                continue
            next_retry_at = float(item.get("next_retry_at") or 0.0)
            if next_retry_at > now:
                continue
            due.append((key, dict(item)))
        ordered = sorted(
            due,
            key=lambda pair: (
                int(pair[1].get("attempts") or 0),
                float(pair[1].get("last_attempt_at") or 0.0),
                pair[0],
            ),
        )
        return [
            (key, entry, entry.get("revision")) for key, entry in ordered[: max(1, int(max_items))]
        ]

    def _apply_terminalize_batch_results(
        self,
        results: Sequence[tuple[str, str | None, _TerminalizeResult, float]],
    ) -> int:
        if not results:
            return 0
        now = self._now()
        flushed = 0
        dirty = False
        with _TERMINALIZATION_JOURNAL_LOCK:
            pending = self._load_pending_terminalizations_locked()
            for key, snapshot_revision, result, attempt_time in results:
                current = pending.get(key)
                if current is None:
                    continue
                if current.get("revision") != snapshot_revision:
                    continue
                if result.outcome == "ack":
                    pending.pop(key, None)
                    flushed += 1
                    dirty = True
                elif result.outcome == "hold":
                    current["held"] = True
                    current["held_reason"] = result.error_code
                    current["last_error"] = result.error_code
                    current["attempts"] = int(current.get("attempts") or 0) + 1
                    current["last_attempt_at"] = attempt_time
                    current["next_retry_at"] = None
                    current["updated_at"] = now
                    dirty = True
                else:
                    new_attempts = int(current.get("attempts") or 0) + 1
                    delay = self._compute_terminalize_backoff(
                        new_attempts, result.retry_after_seconds
                    )
                    current["attempts"] = new_attempts
                    current["last_attempt_at"] = attempt_time
                    current["next_retry_at"] = attempt_time + delay
                    current["last_error"] = result.error_code
                    current["updated_at"] = now
                    dirty = True
                    if new_attempts >= _TERMINALIZE_WARN_ATTEMPTS_THRESHOLD:
                        _logger.warning(
                            "Execution terminalize repeated transient failure; keeping pending",
                            extra={
                                "event": "project_document_terminalize_repeated_failure",
                                "run_id": current.get("run_id"),
                                "binding_id": current.get("binding_id"),
                                "attempts": new_attempts,
                                "error_code": result.error_code,
                            },
                        )
            if dirty:
                self._save_pending_terminalizations_locked(pending)
        return flushed

    async def _send_terminalize_entry(self, entry: Mapping[str, Any]) -> _TerminalizeResult:
        """Attempt one idempotent terminalize HTTP POST and classify per Contract A."""
        base = _control_url(self._base_url)
        service_token = (
            self._service_token or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
        ).strip()
        workspace_id = (self._workspace_id or os.getenv("RUNTIME_WORKSPACE_ID", "")).strip()
        if (
            not base
            or not service_token
            or not workspace_id
            or any(ch.isspace() for ch in service_token)
        ):
            return _TerminalizeResult(outcome="retry", error_code="control_unconfigured")
        if not self._is_valid_terminalize_entry(entry):
            return _TerminalizeResult(outcome="hold", error_code="invalid_terminalization_entry")
        org_id = str(entry.get("organization_id") or "").strip()
        project_id = str(entry.get("project_id") or "").strip()
        binding_id = str(entry.get("binding_id") or "").strip()
        run_id = str(entry.get("run_id") or "").strip()
        attempt = int(entry.get("attempt") or 0)
        url = self._execution_lifecycle_endpoint(org_id, project_id, "/executions/terminalize")
        headers = {
            "Authorization": f"Bearer {service_token}",
            "Accept": "application/json",
            "X-XNOBrain-Workspace-ID": workspace_id,
            "X-XNOBrain-Contract-Version": PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION,
        }
        payload = {
            "execution_kind": str(entry.get("execution_kind") or "").strip(),
            "organization_id": org_id,
            "project_id": project_id,
            "binding_id": binding_id,
            "run_id": run_id,
            "attempt": attempt,
            "status": str(entry.get("status") or "").strip().lower(),
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = await client.post(url, headers=headers, json=payload)
        except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
            _logger.warning(
                "Execution terminalize transport error; queued for retry",
                extra={
                    "event": "project_document_terminalize_retry",
                    "run_id": run_id,
                    "binding_id": binding_id,
                    "error_type": type(exc).__name__,
                },
            )
            return _TerminalizeResult(outcome="retry", error_code=type(exc).__name__)

        retry_after = _parse_retry_after(response.headers.get("Retry-After"), now=self._now())
        status_code = response.status_code

        if 200 <= status_code < 300:
            try:
                parsed = response.json()
            except ValueError:
                return _TerminalizeResult(
                    outcome="retry",
                    error_code="invalid_terminalize_json",
                    retry_after_seconds=retry_after,
                )
            if not isinstance(parsed, dict):
                return _TerminalizeResult(
                    outcome="retry",
                    error_code="missing_terminalize_ack",
                    retry_after_seconds=retry_after,
                )
            if (
                not ("success" in parsed or "ok" in parsed)
                or parsed.get("ok", True) is not True
                or parsed.get("success", True) is not True
                or bool(parsed.get("error"))
            ):
                return _TerminalizeResult(
                    outcome="retry",
                    error_code="missing_terminalize_ack",
                    retry_after_seconds=retry_after,
                )
            data = parsed.get("data")
            if not isinstance(data, dict) or data.get("terminalized") is not True:
                return _TerminalizeResult(
                    outcome="retry",
                    error_code="missing_terminalize_ack",
                    retry_after_seconds=retry_after,
                )
            echo_binding = data.get("binding_id")
            if echo_binding is not None and str(echo_binding).strip() != binding_id:
                return _TerminalizeResult(
                    outcome="retry",
                    error_code="terminalize_ack_mismatch",
                    retry_after_seconds=retry_after,
                )
            echo_run = data.get("run_id")
            if echo_run is not None and str(echo_run).strip() != run_id:
                return _TerminalizeResult(
                    outcome="retry",
                    error_code="terminalize_ack_mismatch",
                    retry_after_seconds=retry_after,
                )
            echo_attempt = data.get("attempt")
            if echo_attempt is not None and (
                isinstance(echo_attempt, bool)
                or not isinstance(echo_attempt, int)
                or echo_attempt != attempt
            ):
                return _TerminalizeResult(
                    outcome="retry",
                    error_code="terminalize_ack_mismatch",
                    retry_after_seconds=retry_after,
                )
            return _TerminalizeResult(outcome="ack")

        if status_code == 404:
            _logger.warning(
                "Execution terminalize endpoint returned 404 (possible version skew); keeping pending",
                extra={
                    "event": "project_document_terminalize_version_skew",
                    "run_id": run_id,
                    "binding_id": binding_id,
                    "http_status_code": 404,
                },
            )
            return _TerminalizeResult(
                outcome="retry",
                error_code="http_404_version_skew",
                retry_after_seconds=retry_after,
                version_skew=True,
            )

        if status_code in {408, 429} or status_code >= 500:
            error_code = f"http_{status_code}"
            _logger.warning(
                "Execution terminalize transient HTTP error; queued for retry",
                extra={
                    "event": "project_document_terminalize_retry",
                    "run_id": run_id,
                    "binding_id": binding_id,
                    "http_status_code": status_code,
                },
            )
            return _TerminalizeResult(
                outcome="retry",
                error_code=error_code,
                retry_after_seconds=retry_after,
            )

        error_code = f"http_{status_code}"
        _logger.warning(
            "Execution terminalize permanent HTTP error; holding entry for reconciliation",
            extra={
                "event": "project_document_terminalize_held",
                "run_id": run_id,
                "binding_id": binding_id,
                "http_status_code": status_code,
            },
        )
        return _TerminalizeResult(outcome="hold", error_code=error_code)

    def resume_terminalizations(self) -> asyncio.Task[None] | None:
        """Replay the durable journal on startup even when the workspace stays idle."""
        if self._has_retryable_terminalizations():
            self._schedule_terminalize_retry(immediate=True)
        return self._terminalize_retry_task

    def _schedule_terminalize_retry(self, *, immediate: bool = False) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._terminalize_retry_task is not None and not self._terminalize_retry_task.done():
            return

        async def _retry_loop() -> None:
            first_pass = True
            try:
                while True:
                    if first_pass and immediate:
                        delay: float | None = 0.0
                    else:
                        delay = await asyncio.to_thread(self._next_retry_delay_seconds)
                        if delay is None:
                            return
                        if delay == 0.0 and not first_pass:
                            delay = self._terminalize_retry_delay_seconds
                    first_pass = False
                    if delay > 0:
                        await asyncio.sleep(delay)
                    if not await asyncio.to_thread(self._has_retryable_terminalizations):
                        return
                    await self.flush_pending_terminalizations()
                    if not await asyncio.to_thread(self._has_retryable_terminalizations):
                        return
            except (asyncio.CancelledError, TerminalizationJournalError):
                return

        self._terminalize_retry_task = loop.create_task(
            _retry_loop(), name="xnobrain-terminalize-retry"
        )

    def _build_terminalize_entry(
        self,
        context: ProjectDocumentContext,
        *,
        status: str = "completed",
    ) -> dict[str, Any] | None:
        binding_id = (context.binding_id or context.delegation_id or "").strip()
        attempt = int(context.attempt or 0)
        if not binding_id or attempt < 1:
            return None
        base = _control_url(self._base_url)
        service_token = (
            self._service_token or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
        ).strip()
        workspace_id = (self._workspace_id or os.getenv("RUNTIME_WORKSPACE_ID", "")).strip()
        if not base or not service_token or not workspace_id:
            return None
        return {
            "execution_kind": context.trigger.value,
            "organization_id": context.organization_id,
            "project_id": context.project_id,
            "binding_id": binding_id,
            "run_id": context.run_id,
            "attempt": attempt,
            "status": str(status or "completed").strip().lower(),
            "attempts": 0,
            "last_attempt_at": 0.0,
            "next_retry_at": 0.0,
            "last_error": None,
        }

    def record_pending_terminalization(
        self,
        context: ProjectDocumentContext,
        *,
        status: str = "completed",
    ) -> str | None:
        """Durably journal terminalization intent before persisting terminal run state."""
        entry = self._build_terminalize_entry(context, status=status)
        if entry is None:
            return None
        return self._upsert_pending_terminalization(entry)

    async def flush_pending_terminalizations(self, *, max_items: int = 50) -> int:
        """Idempotently replay durably queued execution terminalizations in batches."""
        async with self._get_flush_lock():
            snapshot = await asyncio.to_thread(self._snapshot_due_terminalizations, max_items)
            if not snapshot:
                return 0
            batch_results: list[tuple[str, str | None, _TerminalizeResult, float]] = []
            for key, entry, snapshot_revision in snapshot:
                result = await self._send_terminalize_entry(entry)
                batch_results.append((key, snapshot_revision, result, self._now()))
            return await asyncio.to_thread(self._apply_terminalize_batch_results, batch_results)

    async def terminalize_execution(
        self,
        context: ProjectDocumentContext,
        *,
        status: str = "completed",
    ) -> bool:
        """Notify Control to mark this execution binding terminal, retrying durably on error."""
        entry = self._build_terminalize_entry(context, status=status)
        if entry is None:
            return True
        key, revision = await asyncio.to_thread(
            self._upsert_pending_terminalization_with_revision, entry
        )
        result = await self._send_terminalize_entry(entry)
        await asyncio.to_thread(
            self._apply_terminalize_batch_results,
            [(key, revision, result, self._now())],
        )
        if result.outcome == "ack":
            if await asyncio.to_thread(self._has_retryable_terminalizations):
                self._schedule_terminalize_retry()
            return True
        if result.outcome == "retry" or await asyncio.to_thread(
            self._has_retryable_terminalizations
        ):
            self._schedule_terminalize_retry()
        return False

    async def authorize_read(
        self,
        context: ProjectDocumentContext,
        *,
        action: DocumentReadAction,
        requested_file_ids: Sequence[str] = (),
        requested_version_ids: Mapping[str, str] | None = None,
    ) -> AuthorizeReadDecision:
        url = self._endpoint(context.organization_id, context.project_id)
        bearer_token, workspace_id = self._trusted_credentials(context)
        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Accept": "application/json",
            "X-XNOBrain-Contract-Version": PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION,
        }
        if workspace_id:
            headers["X-XNOBrain-Workspace-ID"] = workspace_id
        payload = self._build_payload(
            context,
            action=action,
            requested_file_ids=requested_file_ids,
            requested_version_ids=requested_version_ids,
        )
        token_bytes = bearer_token.encode("utf-8")

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > _MAX_RESPONSE_BYTES:
                            raise DocumentAccessError(
                                DocumentDenyCode.RESPONSE_TOO_LARGE,
                                "Document authorization response exceeded maximum allowed size",
                                step_blocked=False,
                            )
                    if token_bytes in chunks:
                        raise DocumentAccessError(
                            DocumentDenyCode.VERIFICATION_FAILED,
                            "Document authorization verification failed safety check",
                            step_blocked=True,
                        )
                    if response.status_code != 200:
                        self._raise_for_status(context, response.status_code, bytes(chunks))
                    parsed = json.loads(chunks.decode("utf-8"))
        except DocumentAccessError:
            raise
        except (httpx.HTTPError, OSError, ValueError, TypeError) as error:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document authorization service is unavailable",
                step_blocked=True,
                retryable=True,
            ) from error

        return _parse_decision_payload(parsed)

    def _raise_for_status(
        self,
        context: ProjectDocumentContext,
        status_code: int,
        raw_body: bytes,
    ) -> None:
        # Never expose raw upstream body text or forbidden document names.
        parsed: Any = None
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeError, ValueError):
            parsed = None
        upstream_code = _safe_error_code(parsed)

        if upstream_code in _DELEGATION_ERROR_CODES:
            raise DocumentAccessError(
                DocumentDenyCode.DELEGATION_UNVERIFIED,
                "Current delegated read authority could not be verified",
                step_blocked=True,
            )
        if upstream_code == "project_archived":
            raise DocumentAccessError(
                DocumentDenyCode.PROJECT_ARCHIVED,
                "Project is archived and blocks new document reads",
                step_blocked=True,
            )
        if status_code == 401:
            if context.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
                raise DocumentAccessError(
                    DocumentDenyCode.DELEGATION_UNVERIFIED,
                    "Scheduled run delegation could not be verified",
                    step_blocked=True,
                )
            raise DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Document read authorization is invalid or expired",
                step_blocked=True,
            )
        if status_code in {403, 404, 410}:
            # Return identical safe denial for 403/404/410 so unauthorized IDs cannot be probed.
            raise DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Requested document is not accessible under the current read policy",
                step_blocked=False,
            )
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization service is unavailable",
            step_blocked=True,
            retryable=True,
        )


def _unwrap_envelope(parsed: Any) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document content transport returned an invalid envelope",
            step_blocked=True,
        )
    body = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    if not isinstance(body, dict):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document content transport response is missing data payload",
            step_blocked=True,
        )
    return body


def _validate_scoped_download_url(
    download_url: str,
    *,
    organization_id: str,
    project_id: str,
    bearer_token: str,
) -> str:
    cleaned = str(download_url or "").strip()
    expected_prefix = (
        f"{_CONTROL_V2_INTERNAL_ORGS_PATH}"
        f"/{quote(organization_id, safe='')}"
        f"/projects/{quote(project_id, safe='')}/documents/"
    )
    lowered = cleaned.lower()
    if (
        not cleaned.startswith(expected_prefix)
        or any(marker in lowered for marker in _FORBIDDEN_DOWNLOAD_URL_MARKERS)
        or (bearer_token and bearer_token in cleaned)
    ):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document download reference failed scope and safety validation",
            step_blocked=True,
        )
    return cleaned


class ControlProjectDocumentContentTransport:
    """Fail-closed HTTP transport for Control internal v2 document content endpoints.

    Distinct from ``ControlProjectDocumentClient`` (decision-only authorize-read):
    invokes ``/documents/search``, ``/documents/read``, ``/documents/download-grant``,
    and ``/documents/{file_id}/versions/{version_id}/download`` using only trusted
    Runtime-to-Control credentials.
    """

    def __init__(
        self,
        *,
        base_url: str = "",
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        workspace_id: str = "",
        service_token: str = "",
        data_dir: Path | str | None = None,
        terminalize_retry_delay_seconds: float = _DEFAULT_TERMINALIZE_RETRY_DELAY_SECONDS,
        clock: Callable[[], float] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._base_url = base_url.strip().rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._workspace_id = workspace_id.strip()
        self._service_token = service_token.strip()
        self._data_dir = Path(data_dir) if data_dir is not None and str(data_dir).strip() else None
        self._terminalize_retry_delay_seconds = max(0.01, float(terminalize_retry_delay_seconds))
        self._clock: Callable[[], float] = clock or time.time
        self._rng: random.Random = rng or random.Random()
        self._memory_pending_terminalizations: dict[str, dict[str, Any]] = {}
        self._terminalize_retry_task: asyncio.Task[None] | None = None

    def _now(self) -> float:
        return float(self._clock())

    def _get_flush_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        path = self._terminalization_store_path()
        scope = str(path.resolve(strict=False)) if path is not None else f"memory:{id(self)}"
        key = (id(loop), scope)
        with _WORKSPACE_FLUSH_LOCKS_GUARD:
            lock = _WORKSPACE_FLUSH_LOCKS.get(key)
            if lock is None:
                lock = asyncio.Lock()
                _WORKSPACE_FLUSH_LOCKS[key] = lock
            return lock

    def _compute_terminalize_backoff(
        self, attempts: int, retry_after_seconds: float | None = None
    ) -> float:
        n = max(1, int(attempts))
        base = (
            self._terminalize_retry_delay_seconds * 2.0
            if self._terminalize_retry_delay_seconds < 1.0
            else 2.0
        )
        cap = min(_MAX_TERMINALIZE_RETRY_DELAY_SECONDS, base * (2 ** min(n - 1, 8)))
        delay = float(self._rng.uniform(cap / 2.0, cap))
        if retry_after_seconds is not None and retry_after_seconds > 0:
            delay = max(delay, float(retry_after_seconds))
        return delay

    @classmethod
    def from_policy_client(
        cls, client: ControlProjectDocumentClient
    ) -> ControlProjectDocumentContentTransport:
        """Create a content transport mirroring a ControlProjectDocumentClient's config."""
        return cls(
            base_url=client._base_url,
            timeout_seconds=client._timeout_seconds,
            workspace_id=client._workspace_id,
            service_token=client._service_token,
        )

    def is_configured(self) -> bool:
        """Return True when a Control base URL is configured."""
        return bool(_control_url(self._base_url))

    def has_verified_configuration(self) -> bool:
        """Return True only when Control URL and trusted service credentials are configured."""
        return _is_valid_control_url(
            _control_url(self._base_url)
        ) and _has_trusted_service_credentials(self._workspace_id, self._service_token)

    def _endpoint(self, organization_id: str, project_id: str, suffix: str) -> str:
        base = _control_url(self._base_url)
        if not base:
            raise DocumentAccessError(
                DocumentDenyCode.CONTENT_TRANSPORT_UNSUPPORTED,
                "Document content retrieval transport is not configured",
                step_blocked=True,
                retryable=False,
            )
        encoded_org = quote(organization_id, safe="")
        encoded_project = quote(project_id, safe="")
        return (
            f"{base}{_CONTROL_V2_INTERNAL_ORGS_PATH}"
            f"/{encoded_org}/projects/{encoded_project}{suffix}"
        )

    def _trusted_credentials(self, context: ProjectDocumentContext) -> tuple[str, str]:
        workspace_id = (self._workspace_id or os.getenv("RUNTIME_WORKSPACE_ID", "")).strip()
        if context.read_grant:
            return context.read_grant, workspace_id
        service_token = (
            self._service_token or os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
        ).strip()
        if service_token and workspace_id and not any(ch.isspace() for ch in service_token):
            return service_token, workspace_id
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Trusted credentials for document content retrieval are unavailable",
            step_blocked=True,
            retryable=False,
        )

    @staticmethod
    def _execution_payload(context: ProjectDocumentContext) -> dict[str, Any]:
        if context.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
            if not context.delegator_user_id:
                raise DocumentAccessError(
                    DocumentDenyCode.DELEGATION_UNVERIFIED,
                    "Scheduled runs require a verified delegator",
                    step_blocked=True,
                )
            delegator_user_id = context.delegator_user_id
        else:
            delegator_user_id = (
                context.delegator_user_id
                if context.delegator_user_id is not None
                else context.actor_user_id
            )
        binding_id = (context.binding_id or context.delegation_id or "").strip()
        attempt = int(context.attempt or 0)
        if not binding_id or attempt < 1:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Execution binding_id and attempt are required for document content access",
                step_blocked=True,
            )
        return {
            "execution_kind": context.trigger.value,
            "organization_id": context.organization_id,
            "project_id": context.project_id,
            "binding_id": binding_id,
            "attempt": attempt,
            "actor_user_id": context.actor_user_id,
            "delegator_user_id": delegator_user_id,
            "agent_id": context.agent_id,
            "run_id": context.run_id,
        }

    def _headers(self, bearer_token: str, workspace_id: str, *, accept: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Accept": accept,
            "X-XNOBrain-Contract-Version": PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION,
        }
        if workspace_id:
            headers["X-XNOBrain-Workspace-ID"] = workspace_id
        return headers

    def _raise_for_status(
        self,
        context: ProjectDocumentContext,
        status_code: int,
        raw_body: bytes,
    ) -> None:
        parsed: Any = None
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeError, ValueError):
            parsed = None
        upstream_code = _safe_error_code(parsed)

        if upstream_code in _DELEGATION_ERROR_CODES:
            raise DocumentAccessError(
                DocumentDenyCode.DELEGATION_UNVERIFIED,
                "Current delegated read authority could not be verified",
                step_blocked=True,
            )
        if upstream_code == "project_archived":
            raise DocumentAccessError(
                DocumentDenyCode.PROJECT_ARCHIVED,
                "Project is archived and blocks new document reads",
                step_blocked=True,
            )
        if status_code == 413 or upstream_code == "document_content_too_large":
            raise DocumentAccessError(
                DocumentDenyCode.RESPONSE_TOO_LARGE,
                "Document content exceeded maximum allowed size",
                step_blocked=False,
            )
        if status_code in {400, 415}:
            raise DocumentAccessError(
                DocumentDenyCode.INVALID_REQUEST,
                "Document content request could not be fulfilled",
                step_blocked=False,
            )
        if status_code == 401:
            if context.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
                raise DocumentAccessError(
                    DocumentDenyCode.DELEGATION_UNVERIFIED,
                    "Scheduled run delegation could not be verified",
                    step_blocked=True,
                )
            raise DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Document read authorization is invalid or expired",
                step_blocked=True,
            )
        if status_code in {403, 404, 410}:
            raise DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Requested document is not accessible under the current read policy",
                step_blocked=False,
            )
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document content service is unavailable",
            step_blocked=True,
            retryable=True,
        )

    async def _post_json(
        self,
        context: ProjectDocumentContext,
        suffix: str,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        url = self._endpoint(context.organization_id, context.project_id, suffix)
        bearer_token, workspace_id = self._trusted_credentials(context)
        headers = self._headers(bearer_token, workspace_id, accept="application/json")
        token_bytes = bearer_token.encode("utf-8")

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > _MAX_RESPONSE_BYTES:
                            raise DocumentAccessError(
                                DocumentDenyCode.RESPONSE_TOO_LARGE,
                                "Document content response exceeded maximum allowed size",
                                step_blocked=False,
                            )
                    if token_bytes in chunks:
                        raise DocumentAccessError(
                            DocumentDenyCode.VERIFICATION_FAILED,
                            "Document content response failed safety check",
                            step_blocked=True,
                        )
                    if response.status_code != 200:
                        self._raise_for_status(context, response.status_code, bytes(chunks))
                    parsed = json.loads(chunks.decode("utf-8"))
        except DocumentAccessError:
            raise
        except (httpx.HTTPError, OSError, ValueError, TypeError) as error:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document content service is unavailable",
                step_blocked=True,
                retryable=True,
            ) from error

        return _unwrap_envelope(parsed), bearer_token

    async def search_documents(
        self,
        context: ProjectDocumentContext,
        *,
        query: str,
        limit: int,
        cursor: str = "",
        allowed_items: Sequence[AuthorizedDocumentItem] = (),
    ) -> dict[str, Any]:
        del allowed_items  # Control re-authorizes live on every request.
        payload = self._execution_payload(context)
        payload.update({"query": query, "limit": int(limit), "cursor": cursor})
        data, _ = await self._post_json(context, "/documents/search", payload)
        return data

    async def fetch_document(
        self,
        context: ProjectDocumentContext,
        *,
        item: AuthorizedDocumentItem,
        include_content: bool = True,
    ) -> dict[str, Any]:
        payload = self._execution_payload(context)
        payload.update(
            {
                "file_id": item.file_id,
                "version_id": item.version_id,
                "include_content": bool(include_content),
            }
        )
        data, _ = await self._post_json(context, "/documents/read", payload)
        return data

    async def issue_download_grant(
        self,
        context: ProjectDocumentContext,
        *,
        item: AuthorizedDocumentItem,
    ) -> dict[str, Any]:
        payload = self._execution_payload(context)
        payload.update({"file_id": item.file_id, "version_id": item.version_id})
        data, bearer_token = await self._post_json(context, "/documents/download-grant", payload)
        download_url = _validate_scoped_download_url(
            str(data.get("download_url") or ""),
            organization_id=context.organization_id,
            project_id=context.project_id,
            bearer_token=bearer_token,
        )
        validated = dict(data)
        validated["download_url"] = download_url
        return validated

    async def download_document(
        self,
        context: ProjectDocumentContext,
        *,
        item: AuthorizedDocumentItem,
    ) -> tuple[bytes, str, str]:
        """Fetch bounded raw bytes for one exact pinned (file_id, version_id)."""
        encoded_file = quote(item.file_id, safe="")
        encoded_version = quote(item.version_id, safe="")
        suffix = f"/documents/{encoded_file}/versions/{encoded_version}/download"
        url = self._endpoint(context.organization_id, context.project_id, suffix)
        bearer_token, workspace_id = self._trusted_credentials(context)
        headers = self._headers(bearer_token, workspace_id, accept="*/*")
        payload = self._execution_payload(context)
        payload.update({"file_id": item.file_id, "version_id": item.version_id})
        token_bytes = bearer_token.encode("utf-8")

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    chunks = bytearray()
                    async for chunk in response.aiter_bytes():
                        chunks.extend(chunk)
                        if len(chunks) > _MAX_RESPONSE_BYTES:
                            raise DocumentAccessError(
                                DocumentDenyCode.RESPONSE_TOO_LARGE,
                                "Downloaded document exceeded maximum allowed size",
                                step_blocked=False,
                            )
                    if token_bytes in chunks:
                        raise DocumentAccessError(
                            DocumentDenyCode.VERIFICATION_FAILED,
                            "Downloaded document failed safety check",
                            step_blocked=True,
                        )
                    if response.status_code != 200:
                        self._raise_for_status(context, response.status_code, bytes(chunks))

                    resp_file_id = str(response.headers.get("X-XNOBrain-File-ID") or "").strip()
                    resp_version_id = str(
                        response.headers.get("X-XNOBrain-Version-ID") or ""
                    ).strip()
                    if resp_file_id != item.file_id or resp_version_id != item.version_id:
                        raise DocumentAccessError(
                            DocumentDenyCode.ACCESS_DENIED,
                            "Downloaded document did not match the authorized file version",
                            step_blocked=False,
                        )
                    media_type = (
                        str(response.headers.get("Content-Type") or "").strip()
                        or "application/octet-stream"
                    )
                    disposition = str(response.headers.get("Content-Disposition") or "").strip()
                    return bytes(chunks), media_type, disposition
        except DocumentAccessError:
            raise
        except (httpx.HTTPError, OSError, ValueError, TypeError) as error:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document download service is unavailable",
                step_blocked=True,
                retryable=True,
            ) from error


def default_content_transport(
    client: ProjectDocumentPolicyClient | None = None,
) -> ProjectDocumentContentTransport | None:
    """Return a configured Control content transport when Control URL is available.

    Returns ``None`` when no Control URL is configured or when a caller supplies a
    custom decision-only policy client without a paired content transport, keeping
    fail-closed ``CONTENT_TRANSPORT_UNSUPPORTED`` behavior intact.
    """
    if isinstance(client, ControlProjectDocumentClient):
        if client.is_configured():
            return ControlProjectDocumentContentTransport.from_policy_client(client)
        return None
    if client is None and bool(_control_url()):
        return ControlProjectDocumentContentTransport()
    return None


_CacheKey = tuple[str, str, str, str, str, str]
_Verifier = Callable[
    [ProjectDocumentContext, Sequence[DocumentReference]],
    Awaitable[dict[tuple[str, str], tuple[AuthorizedDocumentItem, int]]],
]


class ReverifiedDocumentCache:
    """In-memory document content and index cache that ALWAYS re-verifies live before reuse.

    Satisfies PA-04: cached content or stale search index hits are never returned
    without a fresh live authorize-read check, and revoked entries are evicted immediately.
    Download grants are intentionally never cached.
    """

    def __init__(
        self,
        *,
        max_entries: int = _DEFAULT_CACHE_MAX_ENTRIES,
        ttl_seconds: float = _DEFAULT_CACHE_TTL_SECONDS,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._lock = threading.RLock()
        self._contents: OrderedDict[_CacheKey, tuple[float, DocumentContent]] = OrderedDict()
        self._index: OrderedDict[_CacheKey, tuple[float, DocumentCandidate]] = OrderedDict()

    @staticmethod
    def _key(context: ProjectDocumentContext, file_id: str, version_id: str) -> _CacheKey:
        return (
            context.organization_id,
            context.project_id,
            context.effective_user_id,
            context.agent_id,
            file_id,
            version_id,
        )

    def _prune_locked(self, store: OrderedDict[_CacheKey, tuple[float, Any]], now: float) -> None:
        expired = [key for key, (expires_at, _) in store.items() if expires_at <= now]
        for key in expired:
            store.pop(key, None)
        while len(store) > self._max_entries:
            store.popitem(last=False)

    def put_content(self, context: ProjectDocumentContext, document: DocumentContent) -> None:
        key = self._key(context, document.file_id, document.version_id)
        now = time.monotonic()
        with self._lock:
            self._contents[key] = (now + self._ttl_seconds, document)
            self._contents.move_to_end(key)
            self._prune_locked(self._contents, now)

    def put_index_entry(
        self, context: ProjectDocumentContext, candidate: DocumentCandidate
    ) -> None:
        key = self._key(context, candidate.file_id, candidate.version_id)
        now = time.monotonic()
        with self._lock:
            self._index[key] = (now + self._ttl_seconds, candidate)
            self._index.move_to_end(key)
            self._prune_locked(self._index, now)

    def evict(self, context: ProjectDocumentContext, file_id: str, version_id: str) -> None:
        key = self._key(context, file_id, version_id)
        with self._lock:
            self._contents.pop(key, None)
            self._index.pop(key, None)

    def evict_project(self, organization_id: str, project_id: str) -> None:
        with self._lock:
            for store in (self._contents, self._index):
                stale = [key for key in store if key[0] == organization_id and key[1] == project_id]
                for key in stale:
                    store.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._contents.clear()
            self._index.clear()

    def has_content(self, context: ProjectDocumentContext, file_id: str, version_id: str) -> bool:
        key = self._key(context, file_id, version_id)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(self._contents, now)
            return key in self._contents

    def has_index_entry(
        self, context: ProjectDocumentContext, file_id: str, version_id: str
    ) -> bool:
        key = self._key(context, file_id, version_id)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(self._index, now)
            return key in self._index

    def get_authorized_content(
        self,
        context: ProjectDocumentContext,
        item: AuthorizedDocumentItem,
        *,
        policy_revision: int,
    ) -> DocumentContent | None:
        """Return cached content ONLY for an item already live-authorized in the current call."""
        key = self._key(context, item.file_id, item.version_id)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(self._contents, now)
            entry = self._contents.get(key)
            if entry is None:
                return None
            cached_doc = entry[1]

        if cached_doc.file_id != item.file_id or cached_doc.version_id != item.version_id:
            self.evict(context, item.file_id, item.version_id)
            return None

        updated = cached_doc.model_copy(
            update={
                "source": item.source,
                "pinned": item.pinned,
                "policy_revision": policy_revision,
            }
        )
        self.put_content(context, updated)
        return updated

    async def get_verified_content(
        self,
        context: ProjectDocumentContext,
        file_id: str,
        version_id: str,
        verifier: _Verifier,
    ) -> DocumentContent | None:
        """Return cached content ONLY after live verification confirms current access."""
        key = self._key(context, file_id, version_id)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(self._contents, now)
            entry = self._contents.get(key)
            if entry is None:
                return None

        ref = DocumentReference(file_id=file_id, version_id=version_id)
        try:
            allowed = await verifier(context, [ref])
        except DocumentAccessError:
            self.evict(context, file_id, version_id)
            raise

        verified = allowed.get(ref.dedupe_key)
        if verified is None:
            self.evict(context, file_id, version_id)
            return None

        live_item, policy_revision = verified
        return self.get_authorized_content(context, live_item, policy_revision=policy_revision)

    async def search_verified_index(
        self,
        context: ProjectDocumentContext,
        query: str,
        verifier: _Verifier,
        *,
        limit: int = 20,
    ) -> list[DocumentCandidate]:
        """Return local index matches ONLY after live re-verification of every hit."""
        now = time.monotonic()
        needle = str(query or "").strip().lower()
        prefix = (
            context.organization_id,
            context.project_id,
            context.effective_user_id,
            context.agent_id,
        )
        with self._lock:
            self._prune_locked(self._index, now)
            matched: list[DocumentCandidate] = []
            for key, (_, candidate) in self._index.items():
                if key[:4] != prefix:
                    continue
                if needle:
                    haystack = f"{candidate.title}\n{candidate.snippet}".lower()
                    if needle not in haystack:
                        continue
                matched.append(candidate)

        if not matched:
            return []

        refs = [DocumentReference(file_id=c.file_id, version_id=c.version_id) for c in matched]
        try:
            allowed = await verifier(context, refs)
        except DocumentAccessError:
            for item in matched:
                self.evict(context, item.file_id, item.version_id)
            raise

        verified_items: list[DocumentCandidate] = []
        seen: set[tuple[str, str]] = set()
        for item in matched:
            live = allowed.get(item.dedupe_key)
            if live is None:
                self.evict(context, item.file_id, item.version_id)
                continue
            live_item, policy_revision = live
            if live_item.dedupe_key in seen:
                continue
            seen.add(live_item.dedupe_key)
            refreshed = item.model_copy(
                update={
                    "source": live_item.source,
                    "pinned": live_item.pinned,
                    "policy_revision": policy_revision,
                }
            )
            self.put_index_entry(context, refreshed)
            verified_items.append(refreshed)
            if len(verified_items) >= limit:
                break
        return verified_items
