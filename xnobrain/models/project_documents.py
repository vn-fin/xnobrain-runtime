"""Pydantic contracts for Control-verified project document read access (R3 / PA-04, PA-05)."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION = "project-document-access-v1"

_OPAQUE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SCHEDULER_ACTORS = frozenset(
    {
        "scheduler",
        "system",
        "cron",
        "service:scheduler",
        "system:scheduler",
        "xnobrain-schedule",
        "xnobrain-scheduler",
    }
)


class ReadPolicyMode(StrEnum):
    """Supported project document read scopes defined in PA-01."""

    PROJECT_ONLY = "project_only"
    SELECTED_FOLDERS = "selected_folders"
    TEAM_LIBRARY = "team_library"


class ExecutionTrigger(StrEnum):
    """D0 execution kinds that must enforce project document read policy."""

    BRAIN_TASK = "brain_task"
    WORKFLOW_RUN_MANUAL = "workflow_run_manual"
    WORKFLOW_RUN_SCHEDULE = "workflow_run_schedule"


ExecutionKind = ExecutionTrigger


class DocumentReadAction(StrEnum):
    """D0 read-only authorization actions sent to Control v2 authorize-read."""

    SEARCH = "search"
    METADATA = "metadata"
    DOWNLOAD = "download"
    CITE = "cite"


class DocumentAccessSource(StrEnum):
    """Independent access path through which a document version is authorized."""

    PROJECT_PIN = "project_pin"
    SELECTED_FOLDER = "selected_folder"
    TEAM_LIBRARY = "team_library"


class DocumentDenyCode(StrEnum):
    """Fail-closed denial codes returned to callers and dependent steps."""

    VERIFICATION_FAILED = "document_access_verification_failed"
    CONTEXT_REQUIRED = "project_document_context_required"
    INVALID_CONTEXT = "project_document_invalid_context"
    INVALID_REQUEST = "project_document_invalid_request"
    DELEGATION_UNVERIFIED = "project_document_delegation_unverified"
    POLICY_SERVICE_UNAVAILABLE = "project_document_policy_unavailable"
    ACCESS_DENIED = "project_document_access_denied"
    PROJECT_ARCHIVED = "project_document_project_archived"
    SCOPE_VIOLATION = "project_document_scope_violation"
    WRITE_NOT_PERMITTED = "project_document_write_not_permitted"
    SESSION_MISMATCH = "project_document_session_mismatch"
    RESPONSE_TOO_LARGE = "project_document_response_too_large"
    CONTENT_TRANSPORT_UNSUPPORTED = "project_document_content_transport_unsupported"


def _validate_opaque(value: str, field_name: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or not _OPAQUE_ID.fullmatch(cleaned):
        raise ValueError(f"{field_name} must be a valid opaque identifier")
    return cleaned


class ProjectDocumentContext(BaseModel):
    """Verified run context supplied by Control/R2 for every document read.

    Never constructed from model tool arguments or browser-controlled fields.
    The ``read_grant`` is excluded from repr and metadata dumps.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    organization_id: str
    project_id: str
    team_id: str = ""
    actor_user_id: str | None = None
    delegator_user_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("delegator_user_id", "delegated_by_user_id"),
    )
    agent_id: str
    trigger: ExecutionTrigger = Field(
        validation_alias=AliasChoices("trigger", "execution_kind"),
    )
    run_id: str
    step_id: str = "step-1"
    attempt: int = Field(default=1, ge=1, le=1000)
    session_id: str = ""
    project_task_id: str = ""
    workflow_id: str = ""
    delegation_id: str = ""
    binding_id: str = ""
    schedule_task_id: str = ""
    read_grant: str | None = Field(default=None, max_length=4096, repr=False)
    policy_revision: int | None = Field(default=None, ge=0)
    contract_version: str = Field(default=PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION)

    @field_validator("organization_id", "project_id", "agent_id", "run_id")
    @classmethod
    def _check_required_ids(cls, value: str, info: Any) -> str:
        return _validate_opaque(value, str(info.field_name))

    @field_validator("actor_user_id", "delegator_user_id")
    @classmethod
    def _check_optional_user_ids(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        if not cleaned:
            return None
        return _validate_opaque(cleaned, str(info.field_name))

    @field_validator(
        "team_id",
        "step_id",
        "session_id",
        "project_task_id",
        "workflow_id",
        "delegation_id",
        "binding_id",
        "schedule_task_id",
    )
    @classmethod
    def _check_optional_ids(cls, value: str, info: Any) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            return ""
        return _validate_opaque(cleaned, str(info.field_name))

    @field_validator("read_grant")
    @classmethod
    def _check_grant(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        if not cleaned:
            return None
        if any(ch.isspace() for ch in cleaned):
            raise ValueError("read_grant must be a non-empty token without whitespace")
        return cleaned

    @model_validator(mode="after")
    def _check_delegation_and_trigger(self) -> ProjectDocumentContext:
        if self.contract_version != PROJECT_DOCUMENT_ACCESS_CONTRACT_VERSION:
            raise ValueError("unsupported project document access contract version")
        if self.actor_user_id and self.actor_user_id.lower() in _SCHEDULER_ACTORS:
            raise ValueError("scheduler or system identities cannot act as document readers")
        if self.delegator_user_id and self.delegator_user_id.lower() in _SCHEDULER_ACTORS:
            raise ValueError("scheduler or system identities cannot own document delegations")
        if self.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
            if not self.delegator_user_id:
                raise ValueError("scheduled workflow runs require a verified delegator_user_id")
        else:
            if not self.actor_user_id:
                raise ValueError("interactive runs require a verified actor_user_id")
        if self.binding_id and self.delegation_id and self.binding_id != self.delegation_id:
            raise ValueError("binding_id and delegation_id must match when both are provided")
        if self.binding_id and not self.delegation_id:
            object.__setattr__(self, "delegation_id", self.binding_id)
        elif self.delegation_id and not self.binding_id:
            object.__setattr__(self, "binding_id", self.delegation_id)
        return self

    @property
    def execution_kind(self) -> ExecutionTrigger:
        return self.trigger

    @property
    def effective_user_id(self) -> str:
        if self.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
            return self.delegator_user_id or ""
        return self.actor_user_id or ""

    @property
    def delegated_by_user_id(self) -> str:
        return self.delegator_user_id or ""

    def for_step(self, step_id: str, *, attempt: int | None = None) -> ProjectDocumentContext:
        """Return a derived context for the next step without carrying cached grants."""
        updates: dict[str, Any] = {"step_id": step_id}
        if attempt is not None:
            updates["attempt"] = attempt
        return self.model_copy(update=updates)

    def for_retry(self, attempt: int, *, step_id: str | None = None) -> ProjectDocumentContext:
        """Return a derived context for a retry attempt (forces live re-verification)."""
        if attempt <= self.attempt:
            raise ValueError("retry attempt must be strictly greater than current attempt")
        updates: dict[str, Any] = {"attempt": attempt}
        if step_id is not None:
            updates["step_id"] = step_id
        return self.model_copy(update=updates)

    def audit_metadata(self) -> dict[str, Any]:
        """Return safe log metadata without secrets, prompts, or document content."""
        return {
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "team_id": self.team_id,
            "actor_user_id": self.actor_user_id,
            "delegator_user_id": self.delegator_user_id,
            "effective_user_id": self.effective_user_id,
            "agent_id": self.agent_id,
            "execution_kind": self.trigger.value,
            "run_id": self.run_id,
            "step_id": self.step_id,
            "attempt": self.attempt,
            "binding_id": self.binding_id,
            "delegation_id": self.delegation_id,
            "contract_version": self.contract_version,
        }


class DocumentReference(BaseModel):
    """Identifier pair for one document version (deduplication key)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str
    version_id: str

    @field_validator("file_id", "version_id")
    @classmethod
    def _check_ids(cls, value: str, info: Any) -> str:
        return _validate_opaque(value, str(info.field_name))

    @property
    def dedupe_key(self) -> tuple[str, str]:
        return (self.file_id, self.version_id)


class AuthorizedDocumentItem(BaseModel):
    """One permitted (file_id, version_id) item returned by Control v2 authorize-read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str
    version_id: str
    source: DocumentAccessSource
    pinned: bool = False

    @field_validator("file_id", "version_id")
    @classmethod
    def _check_ids(cls, value: str, info: Any) -> str:
        return _validate_opaque(value, str(info.field_name))

    @property
    def dedupe_key(self) -> tuple[str, str]:
        return (self.file_id, self.version_id)


class AuthorizeReadDecision(BaseModel):
    """Decision envelope returned by Control v2 internal authorize-read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: Literal["allow", "deny"]
    policy_revision: int = Field(ge=0)
    reason: str | None = None
    allowed_items: tuple[AuthorizedDocumentItem, ...] = ()

    @model_validator(mode="after")
    def _enforce_deny_empty(self) -> AuthorizeReadDecision:
        if self.decision == "deny" and self.allowed_items:
            return self.model_copy(update={"allowed_items": ()})
        return self


class DocumentCandidate(BaseModel):
    """One authorized document version returned by search or metadata lookup."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str
    version_id: str
    title: str = ""
    source: DocumentAccessSource
    pinned: bool = False
    folder_id: str = ""
    library_scope: str = ""
    team_id: str = ""
    snippet: str = ""
    updated_at: str = ""
    policy_revision: int | None = Field(default=None, ge=0)

    @field_validator("file_id", "version_id")
    @classmethod
    def _check_ids(cls, value: str, info: Any) -> str:
        return _validate_opaque(value, str(info.field_name))

    @property
    def dedupe_key(self) -> tuple[str, str]:
        return (self.file_id, self.version_id)


class DocumentContent(BaseModel):
    """Authorized document body returned by a live-checked read via content transport."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str
    version_id: str
    title: str = ""
    source: DocumentAccessSource
    pinned: bool = False
    folder_id: str = ""
    library_scope: str = ""
    team_id: str = ""
    mime_type: str = "text/plain"
    content: str = ""
    policy_revision: int | None = Field(default=None, ge=0)

    @field_validator("file_id", "version_id")
    @classmethod
    def _check_ids(cls, value: str, info: Any) -> str:
        return _validate_opaque(value, str(info.field_name))


class DocumentDownloadGrant(BaseModel):
    """Short-lived, uncached download authorization for one document version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str
    version_id: str
    source: DocumentAccessSource
    pinned: bool = False
    download_url: str = Field(min_length=1, max_length=4096)
    expires_at: str = ""
    policy_revision: int | None = Field(default=None, ge=0)


class DocumentCitation(BaseModel):
    """Verified citation record disambiguated by (file_id, version_id, source)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_id: str
    version_id: str
    title: str = ""
    source: DocumentAccessSource
    pinned: bool = False
    excerpt: str = ""
    policy_revision: int | None = Field(default=None, ge=0)

    @property
    def dedupe_key(self) -> tuple[str, str]:
        return (self.file_id, self.version_id)


class DocumentAccessError(Exception):
    """Fail-closed error carrying a safe denial code and step-blocked flag.

    Never embeds forbidden file names, hidden counts, snippets, or credentials.
    """

    def __init__(
        self,
        code: DocumentDenyCode,
        message: str,
        *,
        step_blocked: bool = False,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.step_blocked = step_blocked
        self.retryable = retryable

    def to_payload(self) -> dict[str, Any]:
        return {
            "success": False,
            "error": {
                "code": self.code.value,
                "message": self.message,
                "step_blocked": self.step_blocked,
                "retryable": self.retryable,
            },
        }


class ProjectDocumentSearchRequest(BaseModel):
    """Read-only search input accepted from the agent model."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(default="", max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str = Field(default="", max_length=256)


class ProjectDocumentReadRequest(BaseModel):
    """Direct document read input accepted from the agent model."""

    model_config = ConfigDict(extra="forbid")

    file_id: str
    version_id: str | None = None
    include_content: bool = True

    @field_validator("file_id")
    @classmethod
    def _check_file_id(cls, value: str) -> str:
        return _validate_opaque(value, "file_id")

    @field_validator("version_id")
    @classmethod
    def _check_version_id(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return _validate_opaque(value, "version_id")


class ProjectDocumentDownloadRequest(BaseModel):
    """Direct document download authorization input accepted from the agent model."""

    model_config = ConfigDict(extra="forbid")

    file_id: str
    version_id: str | None = None

    @field_validator("file_id")
    @classmethod
    def _check_file_id(cls, value: str) -> str:
        return _validate_opaque(value, "file_id")

    @field_validator("version_id")
    @classmethod
    def _check_version_id(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return _validate_opaque(value, "version_id")


class ProjectDocumentCiteRequest(BaseModel):
    """Citation verification input accepted from the agent model."""

    model_config = ConfigDict(extra="forbid")

    references: list[DocumentReference] = Field(min_length=1, max_length=50)
