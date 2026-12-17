"""Unit and Go<->Python interop tests for R3 Control internal content transport."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from xnobrain.integrations import project_document_tools as doc_tools
from xnobrain.integrations.project_document_access import (
    ControlProjectDocumentClient,
    ControlProjectDocumentContentTransport,
    ReverifiedDocumentCache,
    current_project_document_content_transport,
    default_content_transport,
)
from xnobrain.models.project_documents import (
    AuthorizedDocumentItem,
    DocumentAccessError,
    DocumentAccessSource,
    DocumentDenyCode,
    ExecutionTrigger,
    ProjectDocumentContext,
)

_FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "docs"
    / "contracts"
    / "fixtures"
    / "project-document-content-v1.json"
)


def _load_fixture() -> dict[str, Any]:
    return json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))


def _make_context(
    fixture: dict[str, Any],
    *,
    read_grant: str | None = "test-grant-token",
    trigger: ExecutionTrigger = ExecutionTrigger.WORKFLOW_RUN_MANUAL,
) -> ProjectDocumentContext:
    return ProjectDocumentContext(
        organization_id=fixture["organization_id"],
        project_id=fixture["project_id"],
        team_id=fixture["team_id"],
        actor_user_id=None
        if trigger == ExecutionTrigger.WORKFLOW_RUN_SCHEDULE
        else fixture["effective_user_id"],
        delegator_user_id=fixture["effective_user_id"],
        agent_id=fixture["agent_id"],
        trigger=trigger,
        run_id=fixture["run_id"],
        binding_id=fixture.get("binding_id") or "peb_interop_1",
        attempt=int(fixture.get("attempt") or 1),
        session_id=fixture["session_id"],
        read_grant=read_grant,
    )


class TestProjectDocumentContentTransportUnit(unittest.IsolatedAsyncioTestCase):
    """Focused unit tests for default wiring, safety checks, and error mapping."""

    def setUp(self) -> None:
        self.fixture = _load_fixture()
        self.ctx = _make_context(self.fixture)
        self.pinned_item = AuthorizedDocumentItem(
            file_id=self.fixture["pinned_file"]["file_id"],
            version_id=self.fixture["pinned_file"]["pinned_version_id"],
            source=DocumentAccessSource.PROJECT_PIN,
            pinned=True,
        )

    async def test_bind_run_wires_default_transport_only_when_configured(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RUNTIME_CONTROL_URL", None)
            self.assertIsNone(default_content_transport())
            with doc_tools.bind_run(self.ctx, register_with_engine=False):
                self.assertIsNone(current_project_document_content_transport())

        with patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control.internal:8080"}):
            transport = default_content_transport()
            self.assertIsInstance(transport, ControlProjectDocumentContentTransport)
            with doc_tools.bind_run(self.ctx, register_with_engine=False):
                bound = current_project_document_content_transport()
                self.assertIsInstance(bound, ControlProjectDocumentContentTransport)

        # Custom non-Control decision stub must NOT accidentally inherit host env URL.
        class _DummyPolicyClient:
            async def authorize_read(self, *args: Any, **kwargs: Any) -> Any:
                raise AssertionError("not called")

        with patch.dict(os.environ, {"RUNTIME_CONTROL_URL": "http://control.internal:8080"}):
            self.assertIsNone(default_content_transport(_DummyPolicyClient()))

        # Explicit ControlProjectDocumentClient pairs automatically with matching transport.
        policy_client = ControlProjectDocumentClient(base_url="http://127.0.0.1:9999")
        paired = default_content_transport(policy_client)
        self.assertIsInstance(paired, ControlProjectDocumentContentTransport)
        assert isinstance(paired, ControlProjectDocumentContentTransport)
        self.assertTrue(paired.is_configured())

    async def test_rejects_unscoped_or_secret_bearing_download_urls(self) -> None:
        transport = ControlProjectDocumentContentTransport(base_url="http://control.test")
        bad_urls = [
            "https://s3.amazonaws.com/bucket/fil_pinned_1?X-Amz-Signature=abc",
            "/xnobrain/api/control/internal/v2/organizations/org_acme/projects/prj_q4/documents/download?token=secret",
            f"/xnobrain/api/control/internal/v2/organizations/org_acme/projects/prj_q4/documents/{self.ctx.read_grant}",
            "/xnobrain/api/control/internal/v2/organizations/other_org/projects/prj_q4/documents/download",
        ]
        for bad_url in bad_urls:

            def _handler(_request: httpx.Request, url: str = bad_url) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "file_id": self.pinned_item.file_id,
                            "version_id": self.pinned_item.version_id,
                            "source": "project_pin",
                            "pinned": True,
                            "download_url": url,
                            "expires_at": "2026-12-14T00:01:00Z",
                            "policy_revision": 1,
                        },
                    },
                )

            real_async_client = httpx.AsyncClient

            def _client_factory(
                *args: Any, handler: Any = _handler, client=real_async_client, **kwargs: Any
            ) -> Any:
                kwargs["transport"] = httpx.MockTransport(handler)
                return client(*args, **kwargs)

            with patch(
                "xnobrain.integrations.project_document_access.httpx.AsyncClient",
                side_effect=_client_factory,
            ):
                with self.assertRaises(DocumentAccessError) as exc:
                    await transport.issue_download_grant(self.ctx, item=self.pinned_item)
                self.assertEqual(exc.exception.code, DocumentDenyCode.VERIFICATION_FAILED)
                self.assertTrue(exc.exception.step_blocked)

    async def test_download_document_rejects_version_header_mismatch(self) -> None:
        transport = ControlProjectDocumentContentTransport(base_url="http://control.test")

        def _handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"payload",
                headers={
                    "Content-Type": "text/plain",
                    "X-XNOBrain-File-ID": self.pinned_item.file_id,
                    "X-XNOBrain-Version-ID": self.fixture["pinned_file"]["unpinned_version_id"],
                },
            )

        real_async_client = httpx.AsyncClient
        with patch(
            "xnobrain.integrations.project_document_access.httpx.AsyncClient",
            side_effect=lambda *a, **kw: real_async_client(
                *a, transport=httpx.MockTransport(_handler), **kw
            ),
        ):
            with self.assertRaises(DocumentAccessError) as exc:
                await transport.download_document(self.ctx, item=self.pinned_item)
            self.assertEqual(exc.exception.code, DocumentDenyCode.ACCESS_DENIED)

    async def test_rejects_bearer_token_echo_and_maps_error_codes(self) -> None:
        transport = ControlProjectDocumentContentTransport(base_url="http://control.test")
        real_async_client = httpx.AsyncClient

        cases: list[tuple[int, bytes, DocumentDenyCode, bool]] = [
            (
                200,
                f'{{"data":{{"content":"leak {self.ctx.read_grant}"}}}}'.encode(),
                DocumentDenyCode.VERIFICATION_FAILED,
                True,
            ),
            (
                413,
                b'{"success":false,"message":"document_content_too_large"}',
                DocumentDenyCode.RESPONSE_TOO_LARGE,
                False,
            ),
            (
                415,
                b'{"success":false,"message":"document_content_not_textual"}',
                DocumentDenyCode.INVALID_REQUEST,
                False,
            ),
            (
                403,
                b'{"success":false,"message":"project_archived"}',
                DocumentDenyCode.PROJECT_ARCHIVED,
                True,
            ),
            (
                403,
                b'{"success":false,"message":"delegator_revoked"}',
                DocumentDenyCode.DELEGATION_UNVERIFIED,
                True,
            ),
        ]
        for status, body, expected_code, expected_blocked in cases:

            def _handler(
                _req: httpx.Request, st: int = status, raw: bytes = body
            ) -> httpx.Response:
                return httpx.Response(st, content=raw)

            with patch(
                "xnobrain.integrations.project_document_access.httpx.AsyncClient",
                side_effect=lambda *a, h=_handler, **kw: real_async_client(
                    *a, transport=httpx.MockTransport(h), **kw
                ),
            ):
                with self.assertRaises(DocumentAccessError) as exc:
                    await transport.fetch_document(self.ctx, item=self.pinned_item)
                self.assertEqual(exc.exception.code, expected_code)
                self.assertEqual(exc.exception.step_blocked, expected_blocked)


class TestGoPythonLiveInterop(unittest.IsolatedAsyncioTestCase):
    """Live Go Control <-> Python Runtime HTTP interop test over shared fixture."""

    async def test_live_go_control_interop(self) -> None:
        base_url = os.getenv("PROJECT_CONTENT_INTEROP_URL", "").strip()
        grant = os.getenv("PROJECT_CONTENT_INTEROP_GRANT", "").strip()
        if not base_url or not grant:
            self.skipTest("PROJECT_CONTENT_INTEROP_URL and PROJECT_CONTENT_INTEROP_GRANT not set")

        fixture = _load_fixture()
        ctx = _make_context(fixture, read_grant=grant)
        cache = ReverifiedDocumentCache()

        with patch.dict(os.environ, {"RUNTIME_CONTROL_URL": base_url}):
            with doc_tools.bind_run(ctx, cache=cache, register_with_engine=False) as service:
                # 1. Search returns only permitted pinned files, never unauthorized file.
                search_res = await service.search(ctx, query="Q4", limit=10)
                returned_ids = {item["file_id"] for item in search_res["items"]}
                self.assertEqual(
                    returned_ids,
                    {
                        fixture["pinned_file"]["file_id"],
                        fixture["binary_file"]["file_id"],
                    },
                )
                self.assertNotIn(fixture["unauthorized_file"]["file_id"], returned_ids)

                # 2. Read exact pinned v1 returns pinned content via OrganizationService.OpenFileContent.
                doc = await service.read(
                    ctx,
                    file_id=fixture["pinned_file"]["file_id"],
                    version_id=fixture["pinned_file"]["pinned_version_id"],
                    include_content=True,
                )
                self.assertEqual(doc.content, fixture["pinned_file"]["pinned_content"])
                self.assertEqual(doc.version_id, fixture["pinned_file"]["pinned_version_id"])
                self.assertTrue(doc.pinned)

                # 3. Version mismatch (requesting unpinned v2) is denied fail-closed.
                with self.assertRaises(DocumentAccessError) as mismatch_exc:
                    await service.read(
                        ctx,
                        file_id=fixture["pinned_file"]["file_id"],
                        version_id=fixture["pinned_file"]["unpinned_version_id"],
                    )
                self.assertEqual(mismatch_exc.exception.code, DocumentDenyCode.ACCESS_DENIED)

                # 4. Unauthorized file is denied without leaking filename.
                with self.assertRaises(DocumentAccessError) as unauth_exc:
                    await service.read(
                        ctx,
                        file_id=fixture["unauthorized_file"]["file_id"],
                        version_id=fixture["unauthorized_file"]["version_id"],
                    )
                self.assertEqual(unauth_exc.exception.code, DocumentDenyCode.ACCESS_DENIED)
                self.assertNotIn(fixture["unauthorized_file"]["title"], str(unauth_exc.exception))

                # 5. Download grant returns Control-scoped relative path (no unscoped URL or secret).
                dl_grant = await service.authorize_download(
                    ctx,
                    file_id=fixture["binary_file"]["file_id"],
                    version_id=fixture["binary_file"]["pinned_version_id"],
                )
                self.assertTrue(
                    dl_grant.download_url.startswith(
                        f"/xnobrain/api/control/internal/v2/organizations/"
                        f"{fixture['organization_id']}/projects/{fixture['project_id']}/documents/"
                    )
                )
                self.assertNotIn("://", dl_grant.download_url)
                self.assertNotIn(grant, dl_grant.download_url)

                # 6. Binary download streams exact raw bytes from OpenFileContent.
                raw_bytes, media_type, _ = await service.download_bytes(
                    ctx,
                    file_id=fixture["binary_file"]["file_id"],
                    version_id=fixture["binary_file"]["pinned_version_id"],
                )
                self.assertEqual(raw_bytes, bytes.fromhex(fixture["binary_file"]["raw_bytes_hex"]))
                self.assertEqual(media_type, fixture["binary_file"]["media_type"])

                # 7. Invalid/unauthorized grant fails closed.
                bad_ctx = _make_context(fixture, read_grant="xnb_prg_v1.invalid.signature")
                with self.assertRaises(DocumentAccessError) as bad_grant_exc:
                    await service.read(
                        bad_ctx,
                        file_id=fixture["pinned_file"]["file_id"],
                        version_id=fixture["pinned_file"]["pinned_version_id"],
                    )
                self.assertTrue(bad_grant_exc.exception.step_blocked)

                # 8. Mid-run revocation: archive project on live Go server -> immediately blocked & cache evicted.
                async with httpx.AsyncClient(trust_env=False) as ctl:
                    r = await ctl.post(f"{base_url}/__test/state", json={"archived": True})
                    self.assertEqual(r.status_code, 200)

                # Stale attempt-1 grant cannot be reused on attempt 2 (rejected fail-closed).
                retry_ctx = ctx.for_retry(2)
                with self.assertRaises(DocumentAccessError) as stale_exc:
                    await service.read(
                        retry_ctx,
                        file_id=fixture["pinned_file"]["file_id"],
                        version_id=fixture["pinned_file"]["pinned_version_id"],
                    )
                self.assertTrue(stale_exc.exception.step_blocked)

                # Active attempt-1 read sees archived project immediately and evicts cache.
                with self.assertRaises(DocumentAccessError) as arch_exc:
                    await service.read(
                        ctx,
                        file_id=fixture["pinned_file"]["file_id"],
                        version_id=fixture["pinned_file"]["pinned_version_id"],
                    )
                self.assertEqual(arch_exc.exception.code, DocumentDenyCode.PROJECT_ARCHIVED)
                self.assertTrue(arch_exc.exception.step_blocked)
                self.assertFalse(
                    cache.has_content(
                        ctx,
                        fixture["pinned_file"]["file_id"],
                        fixture["pinned_file"]["pinned_version_id"],
                    )
                )

                # 9. Unarchive, then revoke member -> immediately denied on download_bytes & search.
                async with httpx.AsyncClient(trust_env=False) as ctl:
                    r = await ctl.post(
                        f"{base_url}/__test/state",
                        json={"archived": False, "member_active": False},
                    )
                    self.assertEqual(r.status_code, 200)

                retry_ctx_3 = retry_ctx.for_retry(3)
                with self.assertRaises(DocumentAccessError) as revoked_exc:
                    await service.download_bytes(
                        retry_ctx_3,
                        file_id=fixture["binary_file"]["file_id"],
                        version_id=fixture["binary_file"]["pinned_version_id"],
                    )
                self.assertEqual(revoked_exc.exception.code, DocumentDenyCode.ACCESS_DENIED)


if __name__ == "__main__":
    asyncio.run(unittest.main())
