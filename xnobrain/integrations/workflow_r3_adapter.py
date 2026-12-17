"""R2 -> R3 integration adapter for project document tools, live checks, and citations."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from pydantic import ValidationError

from ..models.project_documents import (
    DocumentAccessError,
    DocumentReadAction,
    DocumentReference,
    ExecutionTrigger,
    ProjectDocumentContext,
)
from . import project_document_tools
from .project_document_access import (
    ControlProjectDocumentClient,
    ControlProjectDocumentContentTransport,
    ProjectDocumentContentTransport,
    ProjectDocumentPolicyClient,
    ReverifiedDocumentCache,
    default_content_transport,
)
from .project_document_policy import ProjectDocumentPolicyEnforcer


def _service_error(
    message: str, *, status: int = 403, code: str = "document_access_verification_failed"
) -> Exception:
    from ..services.base import ServiceError

    return ServiceError(message, status=status, code=code)


logger = logging.getLogger(__name__)


def extract_document_references(raw_refs: Any) -> list[DocumentReference]:
    """Parse (file_id, version_id) pairs from step/run/command metadata."""
    if not isinstance(raw_refs, Sequence) or isinstance(raw_refs, (str, bytes)):
        return []
    refs: list[DocumentReference] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_refs:
        if isinstance(item, DocumentReference):
            ref = item
        elif isinstance(item, Mapping):
            file_id = str(item.get("file_id") or item.get("document_id") or "").strip()
            version_id = str(item.get("version_id") or "").strip()
            if not file_id or not version_id:
                continue
            try:
                ref = DocumentReference(file_id=file_id, version_id=version_id)
            except ValidationError:
                continue
        else:
            continue
        if ref.dedupe_key in seen:
            continue
        seen.add(ref.dedupe_key)
        refs.append(ref)
    return refs


def has_project_document_scope(
    run_ctx: Mapping[str, Any] | None,
    doc_ctx: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a run or step is bound to a project document read policy."""
    if isinstance(doc_ctx, Mapping) and doc_ctx:
        return True
    if not isinstance(run_ctx, Mapping):
        return False
    if str(run_ctx.get("project_id") or "").strip():
        return True
    nested = run_ctx.get("document_access_context")
    return isinstance(nested, Mapping) and bool(nested)


def resolve_execution_trigger(
    run_ctx: Mapping[str, Any],
    doc_ctx: Mapping[str, Any] | None = None,
    *,
    trigger_override: ExecutionTrigger | str | None = None,
) -> ExecutionTrigger:
    """Map trusted R2 execution metadata to the Contract 03 execution_kind enum.

    Never trusts nested ``document_access_context`` to supply or downgrade
    the execution kind.
    """
    del doc_ctx  # Untrusted nested body context must never determine execution_kind.
    raw = trigger_override or run_ctx.get("execution_kind")
    if isinstance(raw, ExecutionTrigger):
        return raw
    if isinstance(raw, str) and raw.strip():
        normalized = raw.strip().lower()
        for candidate in ExecutionTrigger:
            if candidate.value == normalized:
                return candidate
        if normalized in {"schedule", "scheduled", "scheduled_workflow"}:
            return ExecutionTrigger.WORKFLOW_RUN_SCHEDULE
        if normalized in {"manual", "retry", "workflow", "workflow_run"}:
            return ExecutionTrigger.WORKFLOW_RUN_MANUAL
        if normalized in {"task", "kanban", "kanban_task", "adhoc"}:
            return ExecutionTrigger.BRAIN_TASK

    run_kind = str(run_ctx.get("run_kind") or "").strip().lower()
    trigger = str(run_ctx.get("trigger") or "").strip().lower()
    if run_kind in {"schedule", "scheduled", "workflow_run_schedule"} or trigger in {
        "schedule",
        "scheduled",
        "workflow_run_schedule",
    }:
        return ExecutionTrigger.WORKFLOW_RUN_SCHEDULE
    if str(run_ctx.get("workflow_id") or "").strip():
        return ExecutionTrigger.WORKFLOW_RUN_MANUAL
    return ExecutionTrigger.BRAIN_TASK


_NESTED_UNTRUSTED_IDENTITY_FIELDS = (
    "organization_id",
    "org_id",
    "project_id",
    "team_id",
    "actor_user_id",
    "actor_id",
    "delegator_user_id",
    "delegated_by_user_id",
    "binding_id",
    "delegation_id",
    "execution_kind",
    "trigger",
    "read_grant",
)


def _reject_untrusted_nested_context(
    base_ctx: Mapping[str, Any],
    doc_ctx: Mapping[str, Any],
    *,
    resolved_org: str,
    resolved_project: str,
    resolved_actor: str | None,
    resolved_delegator: str | None,
    resolved_trigger: ExecutionTrigger,
) -> None:
    """Reject nested ``document_access_context`` attempts to inject or override identity/scope."""
    if not doc_ctx:
        return
    resolved_binding = str(
        base_ctx.get("binding_id") or base_ctx.get("delegation_id") or ""
    ).strip()
    expected: dict[str, str] = {
        "organization_id": resolved_org,
        "org_id": resolved_org,
        "project_id": resolved_project,
        "team_id": str(base_ctx.get("team_id") or "").strip(),
        "actor_user_id": str(resolved_actor or "").strip(),
        "actor_id": str(resolved_actor or "").strip(),
        "delegator_user_id": str(resolved_delegator or "").strip(),
        "delegated_by_user_id": str(resolved_delegator or "").strip(),
        "binding_id": resolved_binding,
        "delegation_id": resolved_binding,
        "execution_kind": resolved_trigger.value,
        "trigger": resolved_trigger.value,
        "read_grant": str(base_ctx.get("read_grant") or "").strip(),
    }
    for field in _NESTED_UNTRUSTED_IDENTITY_FIELDS:
        raw_val = doc_ctx.get(field)
        if raw_val is None:
            continue
        nested_val = str(raw_val).strip()
        if not nested_val:
            continue
        trusted_val = expected.get(field, "")
        if not trusted_val or nested_val != trusted_val:
            raise _service_error(
                "Nested document_access_context cannot supply or override verified identity",
                status=403,
                code="document_access_verification_failed",
            )


class WorkflowR3DocumentAdapter:
    """Binds R3 project document tools, live K4 checks, and citation verification to R2."""

    def __init__(
        self,
        service: ProjectDocumentPolicyEnforcer | None = None,
        *,
        policy_client: ProjectDocumentPolicyClient | None = None,
        content_transport: ProjectDocumentContentTransport | None = None,
        cache: ReverifiedDocumentCache | None = None,
    ) -> None:
        self._policy_client = policy_client
        self._content_transport = content_transport
        self._cache = cache if cache is not None else ReverifiedDocumentCache()
        self.service = (
            service
            if service is not None
            else ProjectDocumentPolicyEnforcer(
                client=policy_client,
                content_transport=content_transport,
                cache=self._cache,
            )
        )

    @staticmethod
    def _is_policy_client_ready(client: Any) -> bool:
        if client is None:
            return ControlProjectDocumentClient().has_verified_configuration()
        if isinstance(client, ControlProjectDocumentClient):
            return client.has_verified_configuration()
        if not callable(getattr(client, "authorize_read", None)):
            return False
        verified_check = getattr(client, "has_verified_configuration", None)
        if callable(verified_check):
            return bool(verified_check())
        configured_check = getattr(client, "is_configured", None)
        if callable(configured_check):
            return bool(configured_check())
        return True

    @staticmethod
    def _is_content_transport_ready(transport: Any) -> bool:
        if transport is None:
            return False
        if isinstance(transport, ControlProjectDocumentContentTransport):
            return transport.has_verified_configuration()
        if not (
            callable(getattr(transport, "search_documents", None))
            and callable(getattr(transport, "fetch_document", None))
            and callable(getattr(transport, "issue_download_grant", None))
        ):
            return False
        verified_check = getattr(transport, "has_verified_configuration", None)
        if callable(verified_check):
            return bool(verified_check())
        configured_check = getattr(transport, "is_configured", None)
        if callable(configured_check):
            return bool(configured_check())
        return True

    def has_configured_transports(self) -> bool:
        """Return True when both K4 policy authorization and content transport are wired."""
        if self.service is None or not (
            callable(getattr(self.service, "authorize_read", None))
            and callable(getattr(self.service, "verify_citations", None))
        ):
            return False
        client = self._policy_client or getattr(self.service, "_default_client", None)
        if not self._is_policy_client_ready(client):
            return False
        explicit_transport = self._content_transport or getattr(
            self.service, "_default_content_transport", None
        )
        transport = (
            explicit_transport
            if explicit_transport is not None
            else default_content_transport(client)
        )
        return self._is_content_transport_ready(transport)

    def is_read_policy_ready(self) -> bool:
        """Return False until integrated end-to-end R2/R3/K4 execution is proven.

        Contract 03 requires Runtime to keep ``project_document_read_policy_v1``
        disabled even when policy and content transports are configured until
        full integrated cross-service execution is proven.
        """
        return False

    def build_context(
        self,
        run_ctx: Mapping[str, Any] | None,
        *,
        run_id: str,
        step_id: str,
        agent_id: str,
        attempt: int = 1,
        session_id: str = "",
        doc_ctx_override: Mapping[str, Any] | None = None,
        trigger_override: ExecutionTrigger | str | None = None,
    ) -> ProjectDocumentContext | None:
        """Build a validated ProjectDocumentContext from trusted R2 execution metadata."""
        base_ctx = run_ctx if isinstance(run_ctx, Mapping) else {}
        raw_doc = (
            doc_ctx_override
            if isinstance(doc_ctx_override, Mapping)
            else base_ctx.get("document_access_context")
        )
        doc_ctx = raw_doc if isinstance(raw_doc, Mapping) else {}
        if not has_project_document_scope(base_ctx, doc_ctx):
            return None

        organization_id = str(
            base_ctx.get("organization_id") or base_ctx.get("org_id") or ""
        ).strip()
        project_id = str(base_ctx.get("project_id") or "").strip()
        team_id = str(base_ctx.get("team_id") or "").strip()
        trigger = resolve_execution_trigger(base_ctx, trigger_override=trigger_override)
        actor_user_id = (
            str(base_ctx.get("actor_user_id") or base_ctx.get("actor_id") or "").strip() or None
        )
        if trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE:
            # Scheduled runs MUST use an explicit verified delegator; never fall back to actor.
            delegator_user_id = (
                str(
                    base_ctx.get("delegator_user_id") or base_ctx.get("delegated_by_user_id") or ""
                ).strip()
                or None
            )
        else:
            delegator_user_id = (
                str(
                    base_ctx.get("delegator_user_id")
                    or base_ctx.get("delegated_by_user_id")
                    or (actor_user_id or "")
                ).strip()
                or None
            )
        _reject_untrusted_nested_context(
            base_ctx,
            doc_ctx,
            resolved_org=organization_id,
            resolved_project=project_id,
            resolved_actor=actor_user_id,
            resolved_delegator=delegator_user_id,
            resolved_trigger=trigger,
        )
        resolved_agent_id = str(agent_id or base_ctx.get("agent_id") or "").strip()
        resolved_session_id = str(
            session_id or f"r2:{run_id}:{step_id}:att-{max(1, int(attempt or 1))}"
        ).strip()
        resolved_binding_id = str(
            base_ctx.get("binding_id") or base_ctx.get("delegation_id") or ""
        ).strip()
        payload = {
            "organization_id": organization_id,
            "project_id": project_id,
            "team_id": team_id,
            "actor_user_id": actor_user_id,
            "delegator_user_id": delegator_user_id,
            "agent_id": resolved_agent_id,
            "trigger": trigger,
            "run_id": str(run_id or base_ctx.get("run_id") or "").strip(),
            "step_id": str(step_id or "step-1").strip(),
            "attempt": max(1, int(attempt or 1)),
            "session_id": resolved_session_id,
            "project_task_id": str(base_ctx.get("project_task_id") or "").strip(),
            "workflow_id": str(base_ctx.get("workflow_id") or "").strip(),
            "delegation_id": resolved_binding_id,
            "binding_id": resolved_binding_id,
            "schedule_task_id": str(base_ctx.get("schedule_task_id") or "").strip(),
            "read_grant": base_ctx.get("read_grant"),
            "policy_revision": base_ctx.get("policy_revision"),
        }
        try:
            return ProjectDocumentContext.model_validate(payload)
        except ValidationError as error:
            raise _service_error(
                "Project document execution context is invalid or incomplete",
                status=403,
                code="document_access_verification_failed",
            ) from error

    @contextmanager
    def bind_step_tools(
        self,
        context: ProjectDocumentContext,
        *,
        register_with_engine: bool = True,
    ) -> Iterator[ProjectDocumentPolicyEnforcer]:
        """Bind R3 read-only project document tools and ContextVars for one step/task."""
        should_register = register_with_engine
        if should_register:
            try:
                import tools.registry  # noqa: F401
            except ImportError:
                should_register = False
        client = self._policy_client or getattr(self.service, "_default_client", None)
        content_transport = self._content_transport or getattr(
            self.service, "_default_content_transport", None
        )
        with project_document_tools.bind_run(
            context,
            client=client,
            content_transport=content_transport,
            cache=self.service.cache,
            register_with_engine=should_register,
        ) as bound_enforcer:
            yield bound_enforcer

    @staticmethod
    def _collect_payload_references(payload: Mapping[str, Any]) -> list[DocumentReference]:
        run_ctx = (
            payload.get("run_context") if isinstance(payload.get("run_context"), Mapping) else {}
        )
        raw_refs: list[Any] = []
        for source in (
            payload.get("document_references"),
            run_ctx.get("document_references"),
            run_ctx.get("verified_citations"),
        ):
            if isinstance(source, Sequence) and not isinstance(source, (str, bytes)):
                raw_refs.extend(source)
        return extract_document_references(raw_refs)

    async def activate_execution(
        self,
        context: ProjectDocumentContext,
        *,
        schedule_task_id: str = "",
    ) -> ProjectDocumentContext:
        """Per-workspace authenticated activation ack before executing a run/occurrence/attempt."""
        client = self._policy_client or getattr(self.service, "_default_client", None)
        if client is None:
            client = ControlProjectDocumentClient()
        activate_fn = getattr(client, "activate_execution", None)
        if not callable(activate_fn):
            return context
        try:
            return await activate_fn(context, schedule_task_id=schedule_task_id)
        except DocumentAccessError as error:
            raise _service_error(
                error.message,
                status=503 if error.retryable else 403,
                code=error.code.value,
            ) from error
        except Exception as error:
            logger.warning("R3 execution activation failed: %s", type(error).__name__)
            raise _service_error(
                "Execution activation failed",
                status=503,
                code="document_access_verification_failed",
            ) from error

    def record_pending_terminalization(
        self,
        context: ProjectDocumentContext,
        *,
        status: str = "completed",
    ) -> None:
        """Durably record terminalization intent before persisting a terminal run record."""
        client = self._policy_client or getattr(self.service, "_default_client", None)
        if client is None:
            client = ControlProjectDocumentClient()
        record_fn = getattr(client, "record_pending_terminalization", None)
        if not callable(record_fn):
            return
        try:
            record_fn(context, status=status)
        except Exception as error:
            logger.warning(
                "R3 durable terminalization intent write failed: %s", type(error).__name__
            )

    async def terminalize_execution(
        self,
        context: ProjectDocumentContext,
        *,
        status: str = "completed",
    ) -> None:
        """Notify Control to terminalize the execution binding upon run/task completion."""
        client = self._policy_client or getattr(self.service, "_default_client", None)
        if client is None:
            client = ControlProjectDocumentClient()
        term_fn = getattr(client, "terminalize_execution", None)
        if not callable(term_fn):
            return
        try:
            await term_fn(context, status=status)
        except Exception as error:
            logger.warning("R3 execution terminalize failed: %s", type(error).__name__)

    async def verify_step_access(
        self,
        payload: Mapping[str, Any],
    ) -> bool:
        """Live-verify project document read authority before executing a step or task."""
        context = self._context_from_payload(payload)
        if context is None:
            return True
        refs = self._collect_payload_references(payload)
        try:
            if refs:
                verified = await self.service.verify_references(
                    context,
                    refs,
                    action=DocumentReadAction.METADATA,
                )
                return all(ref.dedupe_key in verified for ref in refs)
            decision = await self.service.authorize_read(
                context,
                action=DocumentReadAction.METADATA,
                requested_file_ids=(),
                requested_version_ids={},
            )
            return decision.decision == "allow"
        except DocumentAccessError as error:
            if error.code.value in {
                "project_document_access_denied",
                "project_document_delegation_unverified",
                "project_document_project_archived",
            }:
                return False
            raise _service_error(
                error.message,
                status=503 if error.retryable else 403,
                code=error.code.value,
            ) from error
        except Exception as error:
            logger.warning("R3 step verification failed: %s", type(error).__name__)
            raise _service_error(
                "Document authorization verification failed",
                status=503,
                code="document_access_verification_failed",
            ) from error

    async def verify_reuse(
        self,
        context: ProjectDocumentContext,
        *,
        references: Sequence[DocumentReference | Mapping[str, Any]] = (),
        action: DocumentReadAction = DocumentReadAction.METADATA,
    ) -> list[DocumentReference]:
        """Re-verify exact (file_id, version_id) references in collision-free batches before reuse."""
        from ..services.base import ServiceError

        refs = extract_document_references(references)
        try:
            if refs:
                verified = await self.service.verify_references(
                    context,
                    refs,
                    action=action,
                )
                if not all(ref.dedupe_key in verified for ref in refs):
                    raise _service_error(
                        "Referenced document is no longer accessible under the current read policy",
                        status=403,
                        code="document_access_denied",
                    )
                return refs
            decision = await self.service.authorize_read(
                context,
                action=action,
            )
            if decision.decision != "allow":
                raise _service_error(
                    "Project document access was revoked before reuse",
                    status=403,
                    code="document_access_denied",
                )
            return []
        except ServiceError:
            raise
        except DocumentAccessError as error:
            raise _service_error(
                error.message,
                status=503 if error.retryable else 403,
                code=error.code.value,
            ) from error
        except Exception as error:
            logger.warning("R3 reuse verification failed: %s", type(error).__name__)
            raise _service_error(
                "Document authorization verification failed",
                status=503,
                code="document_access_verification_failed",
            ) from error

    async def verify_citations(
        self,
        context: ProjectDocumentContext,
        *,
        references: Sequence[DocumentReference | Mapping[str, Any]],
        excerpts: dict[tuple[str, str], str] | None = None,
    ) -> list[dict[str, Any]]:
        """Live-verify cited (file_id, version_id) references via R3."""
        parsed = extract_document_references(references)
        if not parsed:
            return []
        try:
            verified = await self.service.verify_citations(
                context,
                references=parsed,
                excerpts=excerpts,
            )
        except DocumentAccessError as error:
            raise _service_error(
                error.message,
                status=503 if error.retryable else 403,
                code=error.code.value,
            ) from error
        except Exception as error:
            logger.warning("R3 citation verification failed: %s", type(error).__name__)
            raise _service_error(
                "Document citation verification failed",
                status=503,
                code="document_access_verification_failed",
            ) from error
        return [item.model_dump(mode="json") for item in verified]

    async def verify_pre_delivery(self, payload: Mapping[str, Any]) -> bool:
        """Fail-closed live R3 check + citation re-verification before external delivery."""
        from ..services.base import ServiceError

        try:
            context = self._context_from_payload(payload)
        except ServiceError:
            return False
        if context is None:
            return True
        refs = self._collect_payload_references(payload)
        try:
            if refs:
                verified = await self.service.verify_citations(context, references=refs)
                verified_keys = {item.dedupe_key for item in verified}
                return all(ref.dedupe_key in verified_keys for ref in refs)
            decision = await self.service.authorize_read(
                context,
                action=DocumentReadAction.METADATA,
            )
            return decision.decision == "allow"
        except (DocumentAccessError, ServiceError):
            return False
        except Exception as error:
            logger.warning("R3 pre-delivery check failed: %s", type(error).__name__)
            return False

    def _context_from_payload(self, payload: Mapping[str, Any]) -> ProjectDocumentContext | None:
        existing = payload.get("project_document_context")
        if isinstance(existing, ProjectDocumentContext):
            return existing
        doc_ctx = payload.get("document_access_context")
        run_ctx = (
            payload.get("run_context")
            if isinstance(payload.get("run_context"), Mapping)
            else payload
        )
        return self.build_context(
            run_ctx,
            run_id=str(payload.get("run_id") or ""),
            step_id=str(payload.get("step_id") or payload.get("action_id") or "step-1"),
            agent_id=str(payload.get("agent_id") or "workflow-delivery"),
            attempt=int(payload.get("attempt") or 1),
            session_id=str(payload.get("session_id") or ""),
            doc_ctx_override=doc_ctx if isinstance(doc_ctx, Mapping) else None,
        )
