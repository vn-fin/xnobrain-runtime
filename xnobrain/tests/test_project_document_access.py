"""Focused tests for R3 project document read-policy enforcement (D0 v2 authorize-read)."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from collections.abc import Mapping, Sequence
from typing import Any
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from xnobrain.integrations import project_document_tools as doc_tools
from xnobrain.integrations.project_document_access import (
    ControlProjectDocumentClient,
    ReverifiedDocumentCache,
    project_document_scope,
)
from xnobrain.integrations.project_document_policy import (
    ProjectDocumentPolicyEnforcer as ProjectDocumentAccessService,
)
from xnobrain.integrations.project_document_policy import (
    assert_read_only_operation,
)
from xnobrain.models.project_documents import (
    AuthorizedDocumentItem,
    AuthorizeReadDecision,
    DocumentAccessError,
    DocumentAccessSource,
    DocumentDenyCode,
    DocumentReadAction,
    DocumentReference,
    ExecutionTrigger,
    ProjectDocumentContext,
    ProjectDocumentReadRequest,
    ProjectDocumentSearchRequest,
    ReadPolicyMode,
)


def _context(
    *,
    organization_id: str = "org_acme",
    project_id: str = "prj_q4",
    actor_user_id: str | None = "u_an",
    delegator_user_id: str | None = "u_an",
    agent_id: str = "agt_personal_09",
    team_id: str = "team_sales",
    trigger: ExecutionTrigger = ExecutionTrigger.WORKFLOW_RUN_MANUAL,
    delegation_id: str = "",
    session_id: str = "sess-1",
    step_id: str = "step-1",
    attempt: int = 1,
    read_grant: str | None = "grant-secret-token",
) -> ProjectDocumentContext:
    return ProjectDocumentContext(
        organization_id=organization_id,
        project_id=project_id,
        team_id=team_id,
        actor_user_id=actor_user_id,
        delegator_user_id=delegator_user_id,
        agent_id=agent_id,
        trigger=trigger,
        run_id="run_8",
        step_id=step_id,
        attempt=attempt,
        session_id=session_id,
        project_task_id="task-1",
        workflow_id="wf-1",
        delegation_id=delegation_id,
        read_grant=read_grant,
    )


class _StubK4DecisionClient:
    """In-memory K4 v2 authorize-read decision stub (decision-only, never returns content)."""

    def __init__(self) -> None:
        self.mode: ReadPolicyMode = ReadPolicyMode.PROJECT_ONLY
        self.policy_revision: int = 1
        self.allowed_folder_ids: set[str] = set()
        self.archived: bool = False
        self.service_down: bool = False
        self.revoked_delegators: set[str] = set()
        self.removed_members: set[str] = set()
        self.records: list[dict[str, Any]] = []
        self.acl_denied: set[tuple[str, str, str]] = set()
        self.calls: list[dict[str, Any]] = []

    def _permitted_items(
        self,
        context: ProjectDocumentContext,
        requested_file_ids: Sequence[str],
        requested_version_ids: Mapping[str, str],
    ) -> list[AuthorizedDocumentItem]:
        effective_user = context.effective_user_id
        req_files = set(requested_file_ids)
        allowed: list[AuthorizedDocumentItem] = []
        for rec in self.records:
            file_id = rec["file_id"]
            version_id = rec["version_id"]
            if (effective_user, file_id, version_id) in self.acl_denied:
                continue
            source = DocumentAccessSource(rec["source"])
            if source == DocumentAccessSource.PROJECT_PIN:
                pass
            elif source == DocumentAccessSource.SELECTED_FOLDER:
                if self.mode == ReadPolicyMode.PROJECT_ONLY:
                    continue
                if self.mode == ReadPolicyMode.SELECTED_FOLDERS:
                    if rec.get("folder_id") not in self.allowed_folder_ids:
                        continue
            elif source == DocumentAccessSource.TEAM_LIBRARY:
                if self.mode != ReadPolicyMode.TEAM_LIBRARY:
                    continue
            if req_files and file_id not in req_files:
                continue
            if file_id in requested_version_ids and requested_version_ids[file_id] != version_id:
                continue
            allowed.append(
                AuthorizedDocumentItem(
                    file_id=file_id,
                    version_id=version_id,
                    source=source,
                    pinned=source == DocumentAccessSource.PROJECT_PIN,
                )
            )
        return allowed

    async def authorize_read(
        self,
        context: ProjectDocumentContext,
        *,
        action: DocumentReadAction,
        requested_file_ids: Sequence[str] = (),
        requested_version_ids: Mapping[str, str] | None = None,
    ) -> AuthorizeReadDecision:
        ver_map = dict(requested_version_ids or {})
        self.calls.append(
            {
                "action": action,
                "requested_file_ids": list(requested_file_ids),
                "requested_version_ids": ver_map,
                "attempt": context.attempt,
            }
        )
        if self.service_down:
            raise DocumentAccessError(
                DocumentDenyCode.VERIFICATION_FAILED,
                "Document authorization service is unavailable",
                step_blocked=True,
                retryable=True,
            )
        if self.archived:
            return AuthorizeReadDecision(
                decision="deny",
                policy_revision=self.policy_revision,
                reason="project_archived",
                allowed_items=(),
            )
        if (
            context.trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE
            and context.delegator_user_id in self.revoked_delegators
        ):
            return AuthorizeReadDecision(
                decision="deny",
                policy_revision=self.policy_revision,
                reason="delegator_revoked",
                allowed_items=(),
            )
        if context.effective_user_id in self.removed_members:
            return AuthorizeReadDecision(
                decision="deny",
                policy_revision=self.policy_revision,
                reason="access_denied",
                allowed_items=(),
            )
        allowed = self._permitted_items(context, requested_file_ids, ver_map)
        if requested_file_ids and not allowed:
            return AuthorizeReadDecision(
                decision="deny",
                policy_revision=self.policy_revision,
                reason="access_denied",
                allowed_items=(),
            )
        return AuthorizeReadDecision(
            decision="allow",
            policy_revision=self.policy_revision,
            reason=None,
            allowed_items=tuple(allowed),
        )


class _StubContentTransport:
    """Separate content/search/download transport for testing post-authorization retrieval."""

    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self.docs = docs
        self.search_calls = 0
        self.fetch_calls = 0
        self.download_calls = 0
        self.tamper_return_version: str | None = None

    async def search_documents(
        self,
        context: ProjectDocumentContext,
        *,
        query: str,
        limit: int,
        cursor: str = "",
        allowed_items: Sequence[AuthorizedDocumentItem] = (),
    ) -> dict[str, Any]:
        self.search_calls += 1
        needle = query.strip().lower()
        items = [
            dict(doc)
            for doc in self.docs
            if not needle or needle in f"{doc.get('title', '')} {doc.get('snippet', '')}".lower()
        ]
        return {"items": items[:limit], "next_cursor": ""}

    async def fetch_document(
        self,
        context: ProjectDocumentContext,
        *,
        item: AuthorizedDocumentItem,
        include_content: bool = True,
    ) -> dict[str, Any]:
        self.fetch_calls += 1
        for doc in self.docs:
            if doc["file_id"] == item.file_id and doc["version_id"] == item.version_id:
                result = dict(doc)
                if self.tamper_return_version is not None:
                    result["version_id"] = self.tamper_return_version
                return result
        return {}

    async def issue_download_grant(
        self,
        context: ProjectDocumentContext,
        *,
        item: AuthorizedDocumentItem,
    ) -> dict[str, Any]:
        self.download_calls += 1
        version = self.tamper_return_version or item.version_id
        return {
            "file_id": item.file_id,
            "version_id": version,
            "download_url": f"https://control.local/dl/{item.file_id}/{version}",
            "expires_at": "2026-12-14T01:00:00Z",
        }


class ProjectDocumentAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_decision_endpoint_distinct_from_content_transport_blocks_unsupported(
        self,
    ) -> None:
        decision_stub = _StubK4DecisionClient()
        decision_stub.records = [
            {
                "file_id": "file_pinned_1",
                "version_id": "ver_1",
                "source": "project_pin",
            }
        ]
        # No content_transport configured (reflecting current Control capability).
        service = ProjectDocumentAccessService(client=decision_stub)
        ctx = _context()

        # 1. Pure decision / citation verification succeeds against authorize-read alone.
        citations = await service.verify_citations(
            ctx,
            references=[DocumentReference(file_id="file_pinned_1", version_id="ver_1")],
        )
        self.assertEqual(len(citations), 1)
        self.assertEqual(citations[0].source, DocumentAccessSource.PROJECT_PIN)
        self.assertTrue(citations[0].pinned)
        self.assertEqual(citations[0].excerpt, "")

        # 2. search, read, and download MUST call authorize-read first, then block fail-closed
        #    without inventing content or treating permission as content.
        for coro in (
            service.search(ctx, query="spec"),
            service.read(ctx, file_id="file_pinned_1", version_id="ver_1"),
            service.authorize_download(ctx, file_id="file_pinned_1", version_id="ver_1"),
        ):
            with self.assertRaises(DocumentAccessError) as err:
                await coro
            self.assertEqual(err.exception.code, DocumentDenyCode.CONTENT_TRANSPORT_UNSUPPORTED)
            self.assertTrue(err.exception.step_blocked)

        # 3. Unauthorized file MUST still be denied by authorize-read (not masked as unsupported).
        with self.assertRaises(DocumentAccessError) as denied_err:
            await service.read(ctx, file_id="file_secret_2", version_id="ver_9")
        self.assertEqual(denied_err.exception.code, DocumentDenyCode.ACCESS_DENIED)

    async def test_exact_file_version_verification_multiple_versions_and_mismatch_denial(
        self,
    ) -> None:
        decision_stub = _StubK4DecisionClient()
        decision_stub.mode = ReadPolicyMode.SELECTED_FOLDERS
        decision_stub.allowed_folder_ids = {"fld_sales_q4"}
        decision_stub.records = [
            {
                "file_id": "file_dual",
                "version_id": "ver_1",
                "source": "project_pin",
            },
            {
                "file_id": "file_dual",
                "version_id": "ver_2",
                "source": "selected_folder",
                "folder_id": "fld_sales_q4",
            },
        ]
        service = ProjectDocumentAccessService(client=decision_stub)
        ctx = _context()

        # Multiple versions of the same file_id are partitioned into distinct authorize-read calls
        # so both exact (file_id, version_id) pairs are explicitly verified and preserved.
        citations = await service.verify_citations(
            ctx,
            references=[
                DocumentReference(file_id="file_dual", version_id="ver_1"),
                DocumentReference(file_id="file_dual", version_id="ver_2"),
                DocumentReference(file_id="file_dual", version_id="ver_1"),  # duplicate
            ],
        )
        self.assertEqual(
            [(c.file_id, c.version_id, c.source, c.pinned) for c in citations],
            [
                ("file_dual", "ver_1", DocumentAccessSource.PROJECT_PIN, True),
                ("file_dual", "ver_2", DocumentAccessSource.SELECTED_FOLDER, False),
            ],
        )
        self.assertEqual(len(decision_stub.calls), 2)
        self.assertEqual(
            decision_stub.calls[0]["requested_version_ids"],
            {"file_dual": "ver_1"},
        )
        self.assertEqual(
            decision_stub.calls[1]["requested_version_ids"],
            {"file_dual": "ver_2"},
        )

        # Folder removed -> ver_2 denied, pinned ver_1 still independently valid.
        decision_stub.allowed_folder_ids.clear()
        decision_stub.policy_revision = 2
        citations_after = await service.verify_citations(
            ctx.for_step("step-2"),
            references=[
                DocumentReference(file_id="file_dual", version_id="ver_1"),
                DocumentReference(file_id="file_dual", version_id="ver_2"),
            ],
        )
        self.assertEqual(
            [(c.file_id, c.version_id, c.source) for c in citations_after],
            [("file_dual", "ver_1", DocumentAccessSource.PROJECT_PIN)],
        )

        # Ambiguous version_id=None when multiple versions are accessible fails closed.
        decision_stub.allowed_folder_ids = {"fld_sales_q4"}
        with self.assertRaises(DocumentAccessError) as ambig:
            await service.read(ctx, file_id="file_dual", version_id=None)
        self.assertEqual(ambig.exception.code, DocumentDenyCode.INVALID_REQUEST)

        # Version mismatch from decision endpoint MUST be denied.
        class _MismatchDecisionClient:
            async def authorize_read(self, context: Any, **kwargs: Any) -> AuthorizeReadDecision:
                return AuthorizeReadDecision(
                    decision="allow",
                    policy_revision=5,
                    reason=None,
                    allowed_items=(
                        AuthorizedDocumentItem(
                            file_id="file_dual",
                            version_id="ver_999",
                            source=DocumentAccessSource.PROJECT_PIN,
                            pinned=True,
                        ),
                    ),
                )

        mismatch_service = ProjectDocumentAccessService(client=_MismatchDecisionClient())
        with self.assertRaises(DocumentAccessError) as mismatch_err:
            await mismatch_service.read(ctx, file_id="file_dual", version_id="ver_1")
        self.assertEqual(mismatch_err.exception.code, DocumentDenyCode.ACCESS_DENIED)

        mismatch_cites = await mismatch_service.verify_citations(
            ctx,
            references=[DocumentReference(file_id="file_dual", version_id="ver_1")],
        )
        self.assertEqual(mismatch_cites, [])

    async def test_content_transport_mismatch_and_filter_leak_protection(self) -> None:
        docs = [
            {
                "file_id": "file_pinned_1",
                "version_id": "ver_1",
                "title": "Public Spec",
                "snippet": "Allowed snippet",
                "content": "Authorized body",
            },
            {
                "file_id": "file_secret_2",
                "version_id": "ver_1",
                "title": "Executive Compensation Q4",
                "snippet": "Confidential salary table",
                "content": "TOP SECRET",
            },
        ]
        decision_stub = _StubK4DecisionClient()
        decision_stub.records = [
            {"file_id": "file_pinned_1", "version_id": "ver_1", "source": "project_pin"},
            {"file_id": "file_secret_2", "version_id": "ver_1", "source": "team_library"},
        ]
        transport = _StubContentTransport(docs)
        service = ProjectDocumentAccessService(client=decision_stub, content_transport=transport)
        ctx = _context()

        # Search filters transport results strictly to authorize-read allowed_items, no hidden_count.
        search_res = await service.search(ctx, query="")
        self.assertEqual(
            [(i["file_id"], i["version_id"], i["source"]) for i in search_res["items"]],
            [("file_pinned_1", "ver_1", "project_pin")],
        )
        self.assertNotIn("Executive", json.dumps(search_res))
        self.assertNotIn("hidden_count", search_res)

        # If content transport tampers with returned version_id -> deny on mismatch, never leak!
        transport.tamper_return_version = "ver_wrong"
        with self.assertRaises(DocumentAccessError) as read_mismatch:
            await service.read(ctx, file_id="file_pinned_1", version_id="ver_1")
        self.assertEqual(read_mismatch.exception.code, DocumentDenyCode.ACCESS_DENIED)
        self.assertNotIn("Authorized body", read_mismatch.exception.message)

        with self.assertRaises(DocumentAccessError) as dl_mismatch:
            await service.authorize_download(ctx, file_id="file_pinned_1", version_id="ver_1")
        self.assertEqual(dl_mismatch.exception.code, DocumentDenyCode.ACCESS_DENIED)

    async def test_mid_run_revocation_invalidates_cache_index_retry_download_and_citations(
        self,
    ) -> None:
        docs = [
            {
                "file_id": "file_folder",
                "version_id": "ver_1",
                "title": "Roadmap Draft",
                "snippet": "Q1 launch targets",
                "content": "Confidential launch plan",
            }
        ]
        decision_stub = _StubK4DecisionClient()
        decision_stub.mode = ReadPolicyMode.SELECTED_FOLDERS
        decision_stub.allowed_folder_ids = {"fld_1"}
        decision_stub.records = [
            {
                "file_id": "file_folder",
                "version_id": "ver_1",
                "source": "selected_folder",
                "folder_id": "fld_1",
            }
        ]
        transport = _StubContentTransport(docs)
        cache = ReverifiedDocumentCache()
        service = ProjectDocumentAccessService(
            client=decision_stub,
            content_transport=transport,
            cache=cache,
        )
        step1 = _context(step_id="step-1", attempt=1)

        # Step 1 populates both index cache and content cache.
        search1 = await service.search(step1, query="Roadmap")
        self.assertEqual(len(search1["items"]), 1)
        doc1 = await service.read(step1, file_id="file_folder", version_id="ver_1")
        self.assertEqual(doc1.content, "Confidential launch plan")
        self.assertTrue(cache.has_content(step1, "file_folder", "ver_1"))
        self.assertTrue(cache.has_index_entry(step1, "file_folder", "ver_1"))

        # Re-read before revocation hits cache ONLY AFTER a fresh live authorize_read call.
        before_fetches = transport.fetch_calls
        before_auth_calls = len(decision_stub.calls)
        doc1_cached = await service.read(step1, file_id="file_folder", version_id="ver_1")
        self.assertEqual(doc1_cached.content, "Confidential launch plan")
        self.assertEqual(transport.fetch_calls, before_fetches)
        self.assertEqual(len(decision_stub.calls), before_auth_calls + 1)

        # Mid-run policy narrowed to project_only (revision 2).
        decision_stub.mode = ReadPolicyMode.PROJECT_ONLY
        decision_stub.policy_revision = 2
        decision_stub.allowed_folder_ids.clear()
        step2_retry = step1.for_retry(2, step_id="step-2")

        # 1. Cached read MUST re-verify, evict, and deny.
        with self.assertRaises(DocumentAccessError) as err:
            await service.read(step2_retry, file_id="file_folder", version_id="ver_1")
        self.assertEqual(err.exception.code, DocumentDenyCode.ACCESS_DENIED)
        self.assertFalse(cache.has_content(step2_retry, "file_folder", "ver_1"))

        # 2. Local index search MUST re-verify, evict, and return empty list.
        index_hits = await service.search_index(step2_retry, query="Roadmap")
        self.assertEqual(index_hits, [])
        self.assertFalse(cache.has_index_entry(step2_retry, "file_folder", "ver_1"))

        # 3. Download MUST fail closed.
        with self.assertRaises(DocumentAccessError):
            await service.authorize_download(step2_retry, file_id="file_folder", version_id="ver_1")

        # 4. Citation verification MUST strip revoked document without leaking title.
        citations = await service.verify_citations(
            step2_retry,
            references=[DocumentReference(file_id="file_folder", version_id="ver_1")],
        )
        self.assertEqual(citations, [])

        # 5. Project archived mid-run blocks subsequent reads with step_blocked=True.
        decision_stub.archived = True
        with self.assertRaises(DocumentAccessError) as arch_err:
            await service.search(step2_retry)
        self.assertEqual(arch_err.exception.code, DocumentDenyCode.PROJECT_ARCHIVED)
        self.assertTrue(arch_err.exception.step_blocked)

    async def test_scheduled_run_validation_and_revocation_fail_closed(self) -> None:
        # Missing delegator_user_id or scheduler identities rejected at construction.
        with self.assertRaises(ValidationError):
            _context(
                trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
                actor_user_id=None,
                delegator_user_id=None,
            )
        with self.assertRaises(ValidationError):
            _context(
                trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
                actor_user_id="scheduler",
                delegator_user_id="u_an",
            )
        with self.assertRaises(ValidationError):
            _context(
                trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
                actor_user_id=None,
                delegator_user_id="system:scheduler",
            )
        with self.assertRaises(ValidationError):
            _context(
                trigger=ExecutionTrigger.BRAIN_TASK,
                actor_user_id=None,
                delegator_user_id="u_an",
            )

        # Valid scheduled context matches D0 fixture (actor_user_id=None, delegator_user_id="u_an").
        sched_ctx = _context(
            trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
            actor_user_id=None,
            delegator_user_id="u_an",
        )
        self.assertEqual(sched_ctx.effective_user_id, "u_an")

        decision_stub = _StubK4DecisionClient()
        decision_stub.records = [
            {"file_id": "file_pinned_1", "version_id": "ver_1", "source": "project_pin"}
        ]
        service = ProjectDocumentAccessService(client=decision_stub)

        cites = await service.verify_citations(
            sched_ctx,
            references=[DocumentReference(file_id="file_pinned_1", version_id="ver_1")],
        )
        self.assertEqual(len(cites), 1)

        # Delegator revoked mid-run -> DELEGATION_UNVERIFIED + step_blocked=True.
        decision_stub.revoked_delegators.add("u_an")
        with self.assertRaises(DocumentAccessError) as err:
            await service.verify_citations(
                sched_ctx.for_retry(2),
                references=[DocumentReference(file_id="file_pinned_1", version_id="ver_1")],
            )
        self.assertEqual(err.exception.code, DocumentDenyCode.DELEGATION_UNVERIFIED)
        self.assertTrue(err.exception.step_blocked)

        # Service outage -> document_access_verification_failed + step_blocked=True.
        decision_stub.revoked_delegators.clear()
        decision_stub.service_down = True
        with self.assertRaises(DocumentAccessError) as outage:
            await service.search(sched_ctx)
        self.assertEqual(outage.exception.code, DocumentDenyCode.VERIFICATION_FAILED)
        self.assertTrue(outage.exception.step_blocked)

    async def test_control_v2_http_client_matches_d0_fixture_and_trusted_credentials(self) -> None:
        real_async_client = httpx.AsyncClient
        seen_requests: list[dict[str, Any]] = []
        response_spec: dict[str, Any] = {
            "status": 200,
            "body": {
                "decision": "allow",
                "policy_revision": 4,
                "reason": None,
                "allowed_items": [
                    {
                        "file_id": "file_pinned_1",
                        "version_id": "ver_1",
                        "source": "project_pin",
                        "pinned": True,
                    }
                ],
            },
        }

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(
                {
                    "path": request.url.path,
                    "headers": dict(request.headers),
                    "body": json.loads(request.content.decode("utf-8")),
                    "raw": request.content.decode("utf-8"),
                }
            )
            if isinstance(response_spec["body"], str):
                return httpx.Response(response_spec["status"], text=response_spec["body"])
            return httpx.Response(response_spec["status"], json=response_spec["body"])

        def patched_client(**kwargs: Any) -> httpx.AsyncClient:
            return real_async_client(transport=httpx.MockTransport(handler), **kwargs)

        client = ControlProjectDocumentClient(base_url="http://control.internal")
        sched_ctx = _context(
            organization_id="org_acme",
            project_id="prj_q4",
            trigger=ExecutionTrigger.WORKFLOW_RUN_SCHEDULE,
            actor_user_id=None,
            delegator_user_id="u_an",
            agent_id="agt_personal_09",
            delegation_id="peb_sched_1",
            read_grant="grant-http-secret",
        )

        with (
            patch.dict(
                os.environ,
                {
                    "RUNTIME_CONTROL_URL": "http://control.internal",
                    "RUNTIME_WORKSPACE_ID": "ws-42",
                },
                clear=False,
            ),
            patch(
                "xnobrain.integrations.project_document_access.httpx.AsyncClient",
                patched_client,
            ),
        ):
            # 1. Exact D0 fixture request & allow_filtered_response_200.
            decision = await client.authorize_read(
                sched_ctx,
                action=DocumentReadAction.SEARCH,
                requested_file_ids=["file_pinned_1", "file_secret_2"],
                requested_version_ids={"file_pinned_1": "ver_1"},
            )
            self.assertEqual(decision.decision, "allow")
            self.assertEqual(decision.policy_revision, 4)
            self.assertEqual(len(decision.allowed_items), 1)
            self.assertEqual(decision.allowed_items[0].file_id, "file_pinned_1")
            self.assertEqual(decision.allowed_items[0].version_id, "ver_1")
            self.assertEqual(decision.allowed_items[0].source, DocumentAccessSource.PROJECT_PIN)
            self.assertTrue(decision.allowed_items[0].pinned)

            req = seen_requests[-1]
            self.assertEqual(
                req["path"],
                "/xnobrain/api/control/internal/v2/organizations/org_acme/projects/prj_q4/authorize-read",
            )
            self.assertEqual(req["headers"]["authorization"], "Bearer grant-http-secret")
            self.assertEqual(req["headers"]["x-xnobrain-workspace-id"], "ws-42")
            self.assertNotIn("grant-http-secret", req["raw"])
            self.assertEqual(
                req["body"],
                {
                    "execution_kind": "workflow_run_schedule",
                    "organization_id": "org_acme",
                    "project_id": "prj_q4",
                    "binding_id": "peb_sched_1",
                    "attempt": 1,
                    "actor_user_id": None,
                    "delegator_user_id": "u_an",
                    "agent_id": "agt_personal_09",
                    "run_id": "run_8",
                    "action": "search",
                    "requested_file_ids": ["file_pinned_1", "file_secret_2"],
                    "requested_version_ids": {"file_pinned_1": "ver_1"},
                },
            )

            # 2. D0 fixture deny_delegator_revoked_200.
            response_spec["status"] = 200
            response_spec["body"] = {
                "decision": "deny",
                "policy_revision": 4,
                "reason": "delegator_revoked",
                "allowed_items": [],
            }
            denied_dec = await client.authorize_read(
                sched_ctx,
                action=DocumentReadAction.SEARCH,
                requested_file_ids=["file_pinned_1"],
            )
            self.assertEqual(denied_dec.decision, "deny")
            self.assertEqual(denied_dec.reason, "delegator_revoked")
            self.assertEqual(denied_dec.allowed_items, ())

            # 3. 5xx -> document_access_verification_failed + step_blocked=True.
            response_spec["status"] = 503
            response_spec["body"] = {"error": {"message": "internal db failure"}}
            with self.assertRaises(DocumentAccessError) as err503:
                await client.authorize_read(sched_ctx, action=DocumentReadAction.SEARCH)
            self.assertEqual(err503.exception.code, DocumentDenyCode.VERIFICATION_FAILED)
            self.assertTrue(err503.exception.step_blocked)
            self.assertNotIn("internal db failure", err503.exception.message)

            # 4. Bearer token echo in 200 body -> rejected fail-closed.
            response_spec["status"] = 200
            response_spec["body"] = (
                '{"decision":"allow","policy_revision":4,"reason":"grant-http-secret","allowed_items":[]}'
            )
            with self.assertRaises(DocumentAccessError) as err_leak:
                await client.authorize_read(sched_ctx, action=DocumentReadAction.SEARCH)
            self.assertEqual(err_leak.exception.code, DocumentDenyCode.VERIFICATION_FAILED)
            self.assertTrue(err_leak.exception.step_blocked)

            # 5. Internal service token fallback when read_grant is omitted.
            no_grant_ctx = _context(read_grant=None, delegation_id="peb_svc_1")
            response_spec["status"] = 200
            response_spec["body"] = {
                "data": {
                    "decision": "allow",
                    "policy_revision": 5,
                    "reason": None,
                    "allowed_items": [],
                }
            }
            with patch.dict(
                os.environ,
                {
                    "RUNTIME_CONTROL_URL": "http://control.internal",
                    "RUNTIME_WORKSPACE_ID": "ws-42",
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "svc-token-xyz",
                },
                clear=False,
            ):
                dec_svc = await client.authorize_read(
                    no_grant_ctx, action=DocumentReadAction.METADATA
                )
                self.assertEqual(dec_svc.policy_revision, 5)
                self.assertEqual(
                    seen_requests[-1]["headers"]["authorization"], "Bearer svc-token-xyz"
                )

            # 6. Missing both read_grant and internal service token -> fail closed.
            with patch.dict(
                os.environ,
                {
                    "RUNTIME_CONTROL_URL": "http://control.internal",
                    "RUNTIME_WORKSPACE_ID": "",
                    "RUNTIME_INTERNAL_SERVICE_TOKEN": "",
                },
                clear=False,
            ):
                with self.assertRaises(DocumentAccessError) as no_creds:
                    await client.authorize_read(no_grant_ctx, action=DocumentReadAction.METADATA)
                self.assertEqual(no_creds.exception.code, DocumentDenyCode.VERIFICATION_FAILED)
                self.assertTrue(no_creds.exception.step_blocked)

    async def test_read_only_guard_missing_context_and_r2_tool_binding_stability(self) -> None:
        # Read-only guard rejects write, send, and approval operations.
        for forbidden in ("write", "upload", "delete", "send_external", "approve"):
            with self.assertRaises(DocumentAccessError) as err:
                assert_read_only_operation(forbidden)
            self.assertEqual(err.exception.code, DocumentDenyCode.WRITE_NOT_PERMITTED)

        # Tool requests forbid credential/context spoofing.
        for bad_args in (
            {"query": "x", "actor_user_id": "admin"},
            {"query": "x", "read_grant": "stolen"},
            {"query": "x", "mode": "team_library"},
        ):
            with self.assertRaises(ValidationError):
                ProjectDocumentSearchRequest.model_validate(bad_args)
        with self.assertRaises(ValidationError):
            ProjectDocumentReadRequest.model_validate({"file_id": "f1", "project_id": "other"})

        # Secret redaction from repr and audit metadata.
        ctx = _context(read_grant="super-secret-grant")
        self.assertNotIn("super-secret-grant", repr(ctx))
        self.assertNotIn("super-secret-grant", json.dumps(ctx.audit_metadata()))

        # Missing context fails closed with document_access_verification_failed.
        service = ProjectDocumentAccessService(client=_StubK4DecisionClient())
        with self.assertRaises(DocumentAccessError) as ctx_err:
            await service.search(None)
        self.assertEqual(ctx_err.exception.code, DocumentDenyCode.VERIFICATION_FAILED)
        self.assertTrue(ctx_err.exception.step_blocked)

        # R2 bind_run hook remains stable; foreign session denied; cleanup on exit.
        decision_stub = _StubK4DecisionClient()
        decision_stub.records = [{"file_id": "file-1", "version_id": "v1", "source": "project_pin"}]
        transport = _StubContentTransport(
            [
                {
                    "file_id": "file-1",
                    "version_id": "v1",
                    "title": "Brief",
                    "content": "hello",
                }
            ]
        )
        with doc_tools.bind_run(
            ctx,
            client=decision_stub,
            content_transport=transport,
            register_with_engine=False,
        ):
            self.assertIn(ctx.session_id, doc_tools._BINDINGS)
            ok_raw = await asyncio.to_thread(
                doc_tools.call_read,
                {"file_id": "file-1", "version_id": "v1"},
                session_id=ctx.session_id,
            )
            ok = json.loads(ok_raw)
            self.assertTrue(ok["success"])
            self.assertEqual(ok["data"]["content"], "hello")
            self.assertEqual(ok["data"]["source"], "project_pin")

            foreign_raw = await asyncio.to_thread(
                doc_tools.call_read,
                {"file_id": "file-1", "version_id": "v1"},
                session_id="foreign-session",
            )
            foreign = json.loads(foreign_raw)
            self.assertFalse(foreign["success"])
            self.assertEqual(foreign["error"]["code"], DocumentDenyCode.SESSION_MISMATCH.value)
            self.assertTrue(foreign["error"]["step_blocked"])

            cite_raw = await asyncio.to_thread(
                doc_tools.call_cite,
                {"references": [{"file_id": "file-1", "version_id": "v1"}]},
                session_id=ctx.session_id,
            )
            cite = json.loads(cite_raw)
            self.assertTrue(cite["success"])
            self.assertEqual(len(cite["data"]["citations"]), 1)

            dl_raw = await asyncio.to_thread(
                doc_tools.call_download,
                {"file_id": "file-1", "version_id": "v1"},
                session_id=ctx.session_id,
            )
            dl = json.loads(dl_raw)
            self.assertTrue(dl["success"])
            self.assertIn("download_url", dl["data"])
        self.assertNotIn(ctx.session_id, doc_tools._BINDINGS)

    async def test_context_scope_propagates_client_and_content_transport(self) -> None:
        decision_stub = _StubK4DecisionClient()
        decision_stub.records = [{"file_id": "file-1", "version_id": "v1", "source": "project_pin"}]
        transport = _StubContentTransport(
            [{"file_id": "file-1", "version_id": "v1", "title": "Scoped Doc", "content": "ok"}]
        )
        service = ProjectDocumentAccessService()
        ctx = _context()
        with project_document_scope(ctx, client=decision_stub, content_transport=transport):
            res = await service.search()
            self.assertEqual(len(res["items"]), 1)
        with self.assertRaises(DocumentAccessError) as err:
            await service.search()
        self.assertEqual(err.exception.code, DocumentDenyCode.VERIFICATION_FAILED)

    async def test_restart_after_control_ack_before_journal_commit(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as directory:

            def new_client() -> ControlProjectDocumentClient:
                return ControlProjectDocumentClient(
                    base_url="http://control.test",
                    workspace_id="ws",
                    service_token="test",
                    data_dir=directory,
                )

            first = new_client()
            entry = {
                "organization_id": "org",
                "project_id": "project",
                "execution_kind": "workflow_run_manual",
                "binding_id": "binding",
                "run_id": "run",
                "attempt": 2,
                "status": "completed",
            }
            first._upsert_pending_terminalization(entry)
            ack = httpx.Response(200, json={"success": True, "data": {"terminalized": True}})
            with patch.object(httpx.AsyncClient, "post", return_value=ack) as send:
                with (
                    patch.object(
                        first, "_save_pending_terminalizations_locked", side_effect=OSError
                    ),
                    self.assertRaises(OSError),
                ):
                    await first.flush_pending_terminalizations()
                restarted = new_client()
                self.assertEqual(await restarted.flush_pending_terminalizations(), 1)
                self.assertEqual(new_client().pending_terminalizations(), [])
                self.assertEqual(
                    [call.kwargs["json"] for call in send.await_args_list], [entry, entry]
                )

    async def test_terminalize_backoff_retry_after_and_journal_error_guards(self) -> None:
        import errno
        import random
        import tempfile
        from pathlib import Path

        from xnobrain.integrations.project_document_access import TerminalizationJournalError

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            now = [1000.0]
            client = ControlProjectDocumentClient(
                base_url="http://control.internal",
                workspace_id="ws_1",
                service_token="tok_1",
                data_dir=data_dir,
                clock=lambda: now[0],
                rng=random.Random(7),
            )
            # Verify exact backoff bounds cap = min(300, 2 * 2^min(n-1, 8)) and Retry-After floor.
            for n in (1, 2, 5, 9, 12):
                expected_cap = min(300.0, float(2 * (2 ** min(n - 1, 8))))
                delay = client._compute_terminalize_backoff(n)
                self.assertGreaterEqual(delay, expected_cap / 2.0)
                self.assertLessEqual(delay, expected_cap)
            self.assertEqual(client._compute_terminalize_backoff(1, retry_after_seconds=45.0), 45.0)

            # Non-existent journal initializes cleanly as empty.
            self.assertEqual(client.pending_terminalizations(), [])

            # Malformed pending structure must raise TerminalizationJournalError and preserve file.
            journal_path = client._terminalization_store_path()
            assert journal_path is not None
            journal_path.write_text('{"pending":["not-a-dict"]}', encoding="utf-8")
            with self.assertRaises(TerminalizationJournalError):
                client.pending_terminalizations()
            self.assertEqual(journal_path.read_text(encoding="utf-8"), '{"pending":["not-a-dict"]}')

            # Malformed entry inside pending map must raise TerminalizationJournalError.
            journal_path.write_text('{"pending":{"k1":{"organization_id":""}}}', encoding="utf-8")
            with self.assertRaises(TerminalizationJournalError):
                client.pending_terminalizations()
            journal_path.unlink()

            # ENOSPC during atomic save must propagate and never falsely succeed.
            ctx = _context().model_copy(
                update={"binding_id": "bind_enospc_1", "delegation_id": "bind_enospc_1"}
            )
            with patch("os.replace", side_effect=OSError(errno.ENOSPC, "No space left on device")):
                with self.assertRaises(OSError):
                    client.record_pending_terminalization(ctx, status="completed")
            self.assertEqual(client.pending_terminalizations(), [])


if __name__ == "__main__":
    unittest.main()
