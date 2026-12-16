"""Core project document read-policy enforcement (R3 / PA-04, PA-05)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from ..models.project_documents import (
    AuthorizedDocumentItem,
    AuthorizeReadDecision,
    DocumentAccessError,
    DocumentCandidate,
    DocumentCitation,
    DocumentContent,
    DocumentDenyCode,
    DocumentDownloadGrant,
    DocumentReadAction,
    DocumentReference,
    ExecutionTrigger,
    ProjectDocumentContext,
)
from .project_document_access import (
    ControlProjectDocumentClient,
    ProjectDocumentContentTransport,
    ProjectDocumentPolicyClient,
    ReverifiedDocumentCache,
    current_project_document_client,
    current_project_document_content_transport,
    current_project_document_context,
)

_LOG = logging.getLogger("xnobrain.project_documents")
_READ_ONLY_OPERATIONS = frozenset({"search", "read", "metadata", "download", "cite", "verify"})
_DELEGATION_REASONS = frozenset(
    {
        "delegator_revoked",
        "delegation_unverified",
        "delegation_revoked",
        "delegation_expired",
    }
)
_UNAVAILABLE_REASONS = frozenset(
    {
        "authorization_service_unavailable",
        "policy_service_unavailable",
        "document_access_verification_failed",
    }
)


def assert_read_only_operation(operation: str) -> None:
    """Enforce PA-04: project read policy never grants write, external send, or approval."""
    normalized = str(operation or "").strip().lower()
    if normalized not in _READ_ONLY_OPERATIONS:
        raise DocumentAccessError(
            DocumentDenyCode.WRITE_NOT_PERMITTED,
            "Project document read policy does not permit write, external send, or approval",
            step_blocked=False,
        )


def _require_context(context: ProjectDocumentContext | None) -> ProjectDocumentContext:
    resolved = context if context is not None else current_project_document_context()
    if resolved is None:
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Verified project document context is required before reading documents",
            step_blocked=True,
        )
    if not isinstance(resolved, ProjectDocumentContext):
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Project document context is invalid",
            step_blocked=True,
        )
    if not resolved.organization_id or not resolved.project_id or not resolved.effective_user_id:
        raise DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Project document context is missing required organization, project, or user identity",
            step_blocked=True,
        )
    if (
        resolved.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE
        and not resolved.delegator_user_id
    ):
        raise DocumentAccessError(
            DocumentDenyCode.DELEGATION_UNVERIFIED,
            "Scheduled runs require a verified delegator",
            step_blocked=True,
        )
    return resolved


def _decision_error(decision: AuthorizeReadDecision) -> DocumentAccessError:
    reason = str(decision.reason or "").strip().lower()
    if reason in _DELEGATION_REASONS:
        return DocumentAccessError(
            DocumentDenyCode.DELEGATION_UNVERIFIED,
            "Current delegated read authority could not be verified",
            step_blocked=True,
        )
    if reason == "project_archived":
        return DocumentAccessError(
            DocumentDenyCode.PROJECT_ARCHIVED,
            "Project is archived and blocks new document reads",
            step_blocked=True,
        )
    if reason in _UNAVAILABLE_REASONS:
        return DocumentAccessError(
            DocumentDenyCode.VERIFICATION_FAILED,
            "Document authorization service is unavailable",
            step_blocked=True,
            retryable=True,
        )
    return DocumentAccessError(
        DocumentDenyCode.ACCESS_DENIED,
        "Requested document is not accessible under the current read policy",
        step_blocked=False,
    )


def _partition_references(
    references: Sequence[DocumentReference],
) -> list[list[DocumentReference]]:
    """Split references into collision-free batches so every (file_id, version_id) is sent explicitly."""
    deduped: list[DocumentReference] = []
    seen: set[tuple[str, str]] = set()
    for ref in references:
        if ref.dedupe_key in seen:
            continue
        seen.add(ref.dedupe_key)
        deduped.append(ref)

    batches: list[list[DocumentReference]] = []
    batch_file_ids: list[set[str]] = []
    for ref in deduped:
        placed = False
        for batch, used_files in zip(batches, batch_file_ids, strict=True):
            if ref.file_id not in used_files:
                batch.append(ref)
                used_files.add(ref.file_id)
                placed = True
                break
        if not placed:
            batches.append([ref])
            batch_file_ids.append({ref.file_id})
    return batches


def _dedupe_candidates(
    items: Sequence[DocumentCandidate],
) -> list[DocumentCandidate]:
    """Deduplicate by (file_id, version_id) while preserving distinct versions of one file."""
    deduped: list[DocumentCandidate] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if item.dedupe_key in seen:
            continue
        seen.add(item.dedupe_key)
        deduped.append(item)
    return deduped


class ProjectDocumentPolicyEnforcer:
    """Enforce live Control v2 authorize-read checks distinct from content retrieval."""

    def __init__(
        self,
        *,
        client: ProjectDocumentPolicyClient | None = None,
        content_transport: ProjectDocumentContentTransport | None = None,
        cache: ReverifiedDocumentCache | None = None,
    ) -> None:
        self._default_client = client
        self._default_content_transport = content_transport
        self._cache = cache if cache is not None else ReverifiedDocumentCache()

    @property
    def cache(self) -> ReverifiedDocumentCache:
        return self._cache

    def _client(self) -> ProjectDocumentPolicyClient:
        scoped = current_project_document_client()
        if scoped is not None:
            return scoped
        if self._default_client is not None:
            return self._default_client
        return ControlProjectDocumentClient()

    def _content_transport(self) -> ProjectDocumentContentTransport | None:
        scoped = current_project_document_content_transport()
        if scoped is not None:
            return scoped
        return self._default_content_transport

    def _audit(
        self,
        context: ProjectDocumentContext,
        *,
        operation: str,
        outcome: str,
        policy_revision: int | None = None,
        code: str = "",
        file_id: str = "",
        version_id: str = "",
    ) -> None:
        # Log metadata only; never log document titles, snippets, content, URLs, or credentials.
        metadata = context.audit_metadata()
        metadata.update(
            {
                "operation": operation,
                "outcome": outcome,
                "policy_revision": policy_revision,
                "code": code,
                "file_id": file_id,
                "version_id": version_id,
            }
        )
        _LOG.info("project_document_access", extra={"project_document": metadata})

    async def authorize_read(
        self,
        context: ProjectDocumentContext | None,
        *,
        action: DocumentReadAction,
        requested_file_ids: Sequence[str] = (),
        requested_version_ids: Mapping[str, str] | None = None,
    ) -> AuthorizeReadDecision:
        """Perform a live Control v2 authorize-read decision check."""
        assert_read_only_operation(action.value)
        ctx = _require_context(context)
        try:
            decision = await self._client().authorize_read(
                ctx,
                action=action,
                requested_file_ids=requested_file_ids,
                requested_version_ids=requested_version_ids,
            )
        except DocumentAccessError as error:
            self._audit(ctx, operation=action.value, outcome="denied", code=error.code.value)
            raise
        if not isinstance(decision, AuthorizeReadDecision):
            error = DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document authorization client returned an invalid decision object",
                step_blocked=True,
            )
            self._audit(ctx, operation=action.value, outcome="denied", code=error.code.value)
            raise error
        return decision

    async def _authorize_single(
        self,
        ctx: ProjectDocumentContext,
        *,
        action: DocumentReadAction,
        file_id: str,
        version_id: str | None,
    ) -> tuple[AuthorizedDocumentItem, int]:
        requested_versions = {file_id: version_id} if version_id is not None else {}
        try:
            decision = await self.authorize_read(
                ctx,
                action=action,
                requested_file_ids=[file_id],
                requested_version_ids=requested_versions,
            )
        except DocumentAccessError:
            if version_id:
                self._cache.evict(ctx, file_id, version_id)
            raise

        if decision.decision != "allow":
            if version_id:
                self._cache.evict(ctx, file_id, version_id)
            error = _decision_error(decision)
            self._audit(
                ctx,
                operation=action.value,
                outcome="denied",
                policy_revision=decision.policy_revision,
                code=error.code.value,
                file_id=file_id,
                version_id=version_id or "",
            )
            raise error

        if version_id is not None:
            for item in decision.allowed_items:
                if item.file_id == file_id and item.version_id == version_id:
                    return item, decision.policy_revision
            self._cache.evict(ctx, file_id, version_id)
            error = DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Requested document version is not accessible under the current read policy",
                step_blocked=False,
            )
            self._audit(
                ctx,
                operation=action.value,
                outcome="denied_version_mismatch",
                policy_revision=decision.policy_revision,
                code=error.code.value,
                file_id=file_id,
                version_id=version_id,
            )
            raise error

        matched_by_version: dict[str, AuthorizedDocumentItem] = {}
        for item in decision.allowed_items:
            if item.file_id != file_id:
                continue
            matched_by_version.setdefault(item.version_id, item)

        if not matched_by_version:
            error = DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Requested document is not accessible under the current read policy",
                step_blocked=False,
            )
            self._audit(
                ctx,
                operation=action.value,
                outcome="denied",
                policy_revision=decision.policy_revision,
                code=error.code.value,
                file_id=file_id,
            )
            raise error

        if len(matched_by_version) > 1:
            error = DocumentAccessError(
                DocumentDenyCode.INVALID_REQUEST,
                "Multiple document versions are accessible; specify an explicit version_id",
                step_blocked=False,
            )
            self._audit(
                ctx,
                operation=action.value,
                outcome="denied_ambiguous_version",
                policy_revision=decision.policy_revision,
                code=error.code.value,
                file_id=file_id,
            )
            raise error

        authorized_item = next(iter(matched_by_version.values()))
        return authorized_item, decision.policy_revision

    async def verify_references(
        self,
        context: ProjectDocumentContext | None,
        references: Sequence[DocumentReference],
        *,
        action: DocumentReadAction = DocumentReadAction.CITE,
    ) -> dict[tuple[str, str], tuple[AuthorizedDocumentItem, int]]:
        """Live-verify exact (file_id, version_id) pairs against Control v2 authorize-read.

        Supports multiple versions of the same file_id by partitioning into collision-free
        authorize-read requests and rejecting any mismatched file_id or version_id.
        """
        assert_read_only_operation(action.value)
        ctx = _require_context(context)
        if not references:
            return {}

        verified: dict[tuple[str, str], tuple[AuthorizedDocumentItem, int]] = {}
        last_revision: int | None = None

        for batch in _partition_references(references):
            file_ids = [ref.file_id for ref in batch]
            version_map = {ref.file_id: ref.version_id for ref in batch}
            try:
                decision = await self.authorize_read(
                    ctx,
                    action=action,
                    requested_file_ids=file_ids,
                    requested_version_ids=version_map,
                )
            except DocumentAccessError:
                for ref in batch:
                    self._cache.evict(ctx, ref.file_id, ref.version_id)
                raise

            last_revision = decision.policy_revision
            if decision.decision != "allow":
                for ref in batch:
                    self._cache.evict(ctx, ref.file_id, ref.version_id)
                error = _decision_error(decision)
                if error.step_blocked:
                    self._audit(
                        ctx,
                        operation=action.value,
                        outcome="denied",
                        policy_revision=decision.policy_revision,
                        code=error.code.value,
                    )
                    raise error
                continue

            matched_in_batch: set[tuple[str, str]] = set()
            for item in decision.allowed_items:
                expected_version = version_map.get(item.file_id)
                if expected_version is None or item.version_id != expected_version:
                    continue
                verified.setdefault(item.dedupe_key, (item, decision.policy_revision))
                matched_in_batch.add(item.dedupe_key)

            for ref in batch:
                if ref.dedupe_key not in matched_in_batch:
                    self._cache.evict(ctx, ref.file_id, ref.version_id)

        self._audit(
            ctx,
            operation=action.value,
            outcome="allowed",
            policy_revision=last_revision,
        )
        return verified

    async def search(
        self,
        context: ProjectDocumentContext | None = None,
        *,
        query: str = "",
        limit: int = 20,
        cursor: str = "",
    ) -> dict[str, Any]:
        """Authorize search via Control v2, then retrieve metadata via a separate search transport.

        Never invents search results or treats an authorize-read decision as document content.
        Blocks fail-closed when no search retrieval transport is configured.
        """
        assert_read_only_operation("search")
        ctx = _require_context(context)
        decision = await self.authorize_read(
            ctx,
            action=DocumentReadAction.SEARCH,
            requested_file_ids=(),
            requested_version_ids={},
        )
        if decision.decision != "allow":
            error = _decision_error(decision)
            self._audit(
                ctx,
                operation="search",
                outcome="denied",
                policy_revision=decision.policy_revision,
                code=error.code.value,
            )
            raise error

        transport = self._content_transport()
        if transport is None:
            error = DocumentAccessError(
                DocumentDenyCode.CONTENT_TRANSPORT_UNSUPPORTED,
                "Document search retrieval transport is not configured",
                step_blocked=True,
                retryable=False,
            )
            self._audit(
                ctx,
                operation="search",
                outcome="blocked_unsupported_transport",
                policy_revision=decision.policy_revision,
                code=error.code.value,
            )
            raise error

        allowed_by_key = {item.dedupe_key: item for item in decision.allowed_items}
        response = await transport.search_documents(
            ctx,
            query=query,
            limit=limit,
            cursor=cursor,
            allowed_items=decision.allowed_items,
        )
        if not isinstance(response, dict) or not isinstance(response.get("items"), list):
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document search retrieval response is malformed",
                step_blocked=True,
            )

        candidates: list[DocumentCandidate] = []
        for raw_entry in response["items"]:
            if not isinstance(raw_entry, dict):
                continue
            file_id = str(raw_entry.get("file_id") or "").strip()
            version_id = str(raw_entry.get("version_id") or "").strip()
            authorized = allowed_by_key.get((file_id, version_id))
            if authorized is None:
                continue
            try:
                candidate = DocumentCandidate.model_validate(
                    {
                        "file_id": authorized.file_id,
                        "version_id": authorized.version_id,
                        "title": str(raw_entry.get("title") or ""),
                        "source": authorized.source,
                        "pinned": authorized.pinned,
                        "folder_id": str(raw_entry.get("folder_id") or ""),
                        "library_scope": str(raw_entry.get("library_scope") or ""),
                        "team_id": str(raw_entry.get("team_id") or ""),
                        "snippet": str(raw_entry.get("snippet") or ""),
                        "updated_at": str(raw_entry.get("updated_at") or ""),
                        "policy_revision": decision.policy_revision,
                    }
                )
            except ValidationError:
                continue
            candidates.append(candidate)

        deduped = _dedupe_candidates(candidates)[:limit]
        for item in deduped:
            self._cache.put_index_entry(ctx, item)

        self._audit(
            ctx,
            operation="search",
            outcome="allowed",
            policy_revision=decision.policy_revision,
        )
        # Never return hidden_count or any metadata about filtered/forbidden items.
        return {
            "items": [item.model_dump(mode="json") for item in deduped],
            "next_cursor": str(response.get("next_cursor") or ""),
            "policy_revision": decision.policy_revision,
        }

    async def search_index(
        self,
        context: ProjectDocumentContext | None = None,
        *,
        query: str = "",
        limit: int = 20,
    ) -> list[DocumentCandidate]:
        """Query the local search index ONLY after live v2 authorize-read re-verification."""
        assert_read_only_operation("search")
        ctx = _require_context(context)
        return await self._cache.search_verified_index(
            ctx,
            query,
            lambda c, refs: self.verify_references(c, refs, action=DocumentReadAction.SEARCH),
            limit=limit,
        )

    async def read(
        self,
        context: ProjectDocumentContext | None = None,
        *,
        file_id: str,
        version_id: str | None = None,
        include_content: bool = True,
        allow_cache: bool = True,
    ) -> DocumentContent:
        """Authorize one document version live, then retrieve content via a separate transport.

        Never treats an authorize-read permission decision as document content, and blocks
        fail-closed when no content transport is configured or when the transport returns
        a mismatched (file_id, version_id).
        """
        assert_read_only_operation("read")
        ctx = _require_context(context)
        action = DocumentReadAction.DOWNLOAD if include_content else DocumentReadAction.METADATA
        authorized, policy_revision = await self._authorize_single(
            ctx,
            action=action,
            file_id=file_id,
            version_id=version_id,
        )

        if allow_cache and include_content:
            cached = self._cache.get_authorized_content(
                ctx,
                authorized,
                policy_revision=policy_revision,
            )
            if cached is not None:
                self._audit(
                    ctx,
                    operation="read",
                    outcome="allowed_cached_reverified",
                    policy_revision=policy_revision,
                    file_id=cached.file_id,
                    version_id=cached.version_id,
                )
                return cached

        transport = self._content_transport()
        if transport is None:
            error = DocumentAccessError(
                DocumentDenyCode.CONTENT_TRANSPORT_UNSUPPORTED,
                "Document content retrieval transport is not configured",
                step_blocked=True,
                retryable=False,
            )
            self._audit(
                ctx,
                operation="read",
                outcome="blocked_unsupported_transport",
                policy_revision=policy_revision,
                code=error.code.value,
                file_id=authorized.file_id,
                version_id=authorized.version_id,
            )
            raise error

        raw_doc = await transport.fetch_document(
            ctx,
            item=authorized,
            include_content=include_content,
        )
        if not isinstance(raw_doc, dict):
            self._cache.evict(ctx, authorized.file_id, authorized.version_id)
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document content response payload is invalid",
                step_blocked=True,
            )

        returned_file_id = str(raw_doc.get("file_id") or "").strip()
        returned_version_id = str(raw_doc.get("version_id") or "").strip()
        if returned_file_id != authorized.file_id or returned_version_id != authorized.version_id:
            self._cache.evict(ctx, authorized.file_id, authorized.version_id)
            self._audit(
                ctx,
                operation="read",
                outcome="denied_content_mismatch",
                policy_revision=policy_revision,
                code=DocumentDenyCode.ACCESS_DENIED.value,
                file_id=authorized.file_id,
                version_id=authorized.version_id,
            )
            raise DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Retrieved document did not match the authorized file version",
                step_blocked=False,
            )

        try:
            document = DocumentContent.model_validate(
                {
                    "file_id": authorized.file_id,
                    "version_id": authorized.version_id,
                    "title": str(raw_doc.get("title") or ""),
                    "source": authorized.source,
                    "pinned": authorized.pinned,
                    "folder_id": str(raw_doc.get("folder_id") or ""),
                    "library_scope": str(raw_doc.get("library_scope") or ""),
                    "team_id": str(raw_doc.get("team_id") or ""),
                    "mime_type": str(raw_doc.get("mime_type") or "text/plain"),
                    "content": str(raw_doc.get("content") or "") if include_content else "",
                    "policy_revision": policy_revision,
                }
            )
        except ValidationError as error:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document response payload is invalid",
                step_blocked=True,
            ) from error

        if include_content:
            self._cache.put_content(ctx, document)

        self._audit(
            ctx,
            operation="read",
            outcome="allowed",
            policy_revision=policy_revision,
            file_id=document.file_id,
            version_id=document.version_id,
        )
        return document

    async def authorize_download(
        self,
        context: ProjectDocumentContext | None = None,
        *,
        file_id: str,
        version_id: str | None = None,
    ) -> DocumentDownloadGrant:
        """Authorize download live via Control v2, then obtain a fresh uncached grant from transport."""
        assert_read_only_operation("download")
        ctx = _require_context(context)
        authorized, policy_revision = await self._authorize_single(
            ctx,
            action=DocumentReadAction.DOWNLOAD,
            file_id=file_id,
            version_id=version_id,
        )

        transport = self._content_transport()
        if transport is None:
            error = DocumentAccessError(
                DocumentDenyCode.CONTENT_TRANSPORT_UNSUPPORTED,
                "Document download retrieval transport is not configured",
                step_blocked=True,
                retryable=False,
            )
            self._audit(
                ctx,
                operation="download",
                outcome="blocked_unsupported_transport",
                policy_revision=policy_revision,
                code=error.code.value,
                file_id=authorized.file_id,
                version_id=authorized.version_id,
            )
            raise error

        raw_grant = await transport.issue_download_grant(ctx, item=authorized)
        if not isinstance(raw_grant, dict):
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document download authorization payload is invalid",
                step_blocked=True,
            )

        returned_file_id = str(raw_grant.get("file_id") or "").strip()
        returned_version_id = str(raw_grant.get("version_id") or "").strip()
        if returned_file_id != authorized.file_id or returned_version_id != authorized.version_id:
            self._audit(
                ctx,
                operation="download",
                outcome="denied_download_mismatch",
                policy_revision=policy_revision,
                code=DocumentDenyCode.ACCESS_DENIED.value,
                file_id=authorized.file_id,
                version_id=authorized.version_id,
            )
            raise DocumentAccessError(
                DocumentDenyCode.ACCESS_DENIED,
                "Download grant did not match the authorized file version",
                step_blocked=False,
            )

        try:
            grant = DocumentDownloadGrant.model_validate(
                {
                    "file_id": authorized.file_id,
                    "version_id": authorized.version_id,
                    "source": authorized.source,
                    "pinned": authorized.pinned,
                    "download_url": raw_grant.get("download_url"),
                    "expires_at": str(raw_grant.get("expires_at") or ""),
                    "policy_revision": policy_revision,
                }
            )
        except ValidationError as error:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document download authorization payload is invalid",
                step_blocked=True,
            ) from error

        self._audit(
            ctx,
            operation="download",
            outcome="allowed",
            policy_revision=policy_revision,
            file_id=grant.file_id,
            version_id=grant.version_id,
        )
        return grant

    async def download_bytes(
        self,
        context: ProjectDocumentContext | None = None,
        *,
        file_id: str,
        version_id: str | None = None,
    ) -> tuple[bytes, str, str]:
        """Authorize download live via Control v2, then stream bounded raw bytes via transport."""
        assert_read_only_operation("download")
        ctx = _require_context(context)
        authorized, policy_revision = await self._authorize_single(
            ctx,
            action=DocumentReadAction.DOWNLOAD,
            file_id=file_id,
            version_id=version_id,
        )

        transport = self._content_transport()
        download_fn = (
            getattr(transport, "download_document", None) if transport is not None else None
        )
        if transport is None or not callable(download_fn):
            error = DocumentAccessError(
                DocumentDenyCode.CONTENT_TRANSPORT_UNSUPPORTED,
                "Document download retrieval transport is not configured",
                step_blocked=True,
                retryable=False,
            )
            self._audit(
                ctx,
                operation="download",
                outcome="blocked_unsupported_transport",
                policy_revision=policy_revision,
                code=error.code.value,
                file_id=authorized.file_id,
                version_id=authorized.version_id,
            )
            raise error

        raw_bytes, media_type, disposition = await download_fn(ctx, item=authorized)
        self._audit(
            ctx,
            operation="download",
            outcome="allowed",
            policy_revision=policy_revision,
            file_id=authorized.file_id,
            version_id=authorized.version_id,
        )
        return raw_bytes, media_type, disposition

    async def verify_citations(
        self,
        context: ProjectDocumentContext | None = None,
        *,
        references: Sequence[DocumentReference],
        excerpts: dict[tuple[str, str], str] | None = None,
    ) -> list[DocumentCitation]:
        """Re-verify every cited (file_id, version_id) live and disambiguate multi-version files.

        Revoked, denied, or mismatched references are silently omitted (and evicted from cache)
        without leaking their titles, excerpts, or hidden counts.
        """
        assert_read_only_operation("cite")
        ctx = _require_context(context)
        if not references:
            return []

        deduped_refs: list[DocumentReference] = []
        seen: set[tuple[str, str]] = set()
        for ref in references:
            if ref.dedupe_key in seen:
                continue
            seen.add(ref.dedupe_key)
            deduped_refs.append(ref)

        verified = await self.verify_references(ctx, deduped_refs, action=DocumentReadAction.CITE)
        excerpt_map = excerpts or {}
        citations: list[DocumentCitation] = []
        for ref in deduped_refs:
            entry = verified.get(ref.dedupe_key)
            if entry is None:
                self._cache.evict(ctx, ref.file_id, ref.version_id)
                continue
            item, policy_revision = entry
            citations.append(
                DocumentCitation(
                    file_id=item.file_id,
                    version_id=item.version_id,
                    source=item.source,
                    pinned=item.pinned,
                    excerpt=excerpt_map.get(ref.dedupe_key, ""),
                    policy_revision=policy_revision,
                )
            )
        return citations
