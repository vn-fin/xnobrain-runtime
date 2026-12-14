"""Portable bundle transfer HTTP handlers."""

import asyncio
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from ..feature_flags import FEATURE_AGENT_PORTABILITY, FEATURE_ORGANIZATION_TEAM_AGENTS
from ..feature_flags import enabled as feature_enabled
from ..repositories.base import StoreError
from ..services import EXPECTED_ERRORS
from ..services.community_receipts import snapshot_receipt
from ..services.portability import (
    CHUNK_SIZE,
    MAX_COMPRESSED,
    ORGANIZATION_SNAPSHOT_KIND,
    UPLOAD_CHUNK_SIZE,
    WORKFLOW_SNAPSHOT_KIND,
)
from ..trusted_context import (
    SNAPSHOT_OPERATION_HEADER,
    SNAPSHOT_SHA_HEADER,
    SNAPSHOT_SIZE_HEADER,
    from_request,
    snapshot_authorized,
)
from ..upload_timing import UploadTiming


def _snapshot_chunks(path: Path):
    try:
        with path.open("rb") as archive:
            while chunk := archive.read(CHUNK_SIZE):
                yield chunk
    finally:
        path.unlink(missing_ok=True)


def _snapshot_inventory_header(inventory: dict[str, Any]) -> str:
    """Bound the transport summary; the ZIP manifest keeps every excluded path."""
    paths = inventory.get("excluded_paths", [])
    included = inventory.get("included_files")
    summary: dict[str, Any] = {
        **inventory,
        "excluded_paths": list(paths),
        "excluded_path_count": len(paths),
        "excluded_paths_truncated": False,
    }
    if isinstance(included, list):
        summary["included_files"] = list(included)
        summary["included_file_count"] = len(included)
        summary["included_files_truncated"] = False
    encoded = json.dumps(summary, separators=(",", ":"))
    # aiohttp accepts 8190 bytes per response field; Control accepts 8192.
    # JSON's default ASCII escaping also bounds localized filenames correctly.
    if len(encoded) <= 8000:
        return encoded
    if summary["excluded_paths"]:
        summary["excluded_paths"] = list(paths[:32])
        summary["excluded_paths_truncated"] = True
        while True:
            encoded = json.dumps(summary, separators=(",", ":"))
            if len(encoded) <= 8000:
                return encoded
            if not summary["excluded_paths"]:
                break
            summary["excluded_paths"].pop()
    if isinstance(included, list) and summary.get("included_files"):
        summary["included_files"] = list(included[:64])
        summary["included_files_truncated"] = True
        while True:
            encoded = json.dumps(summary, separators=(",", ":"))
            if len(encoded) <= 8000:
                return encoded
            if not summary["included_files"]:
                break
            summary["included_files"].pop()
    encoded = json.dumps(summary, separators=(",", ":"))
    if len(encoded) <= 8000:
        return encoded
    raise StoreError("Snapshot inventory summary is too large", code="invalid_bundle")


class PortabilityHandlers:
    async def community_snapshot(self, request: Request) -> Response:
        if not snapshot_authorized(request):
            return self.failure(
                StoreError(
                    "Snapshot service authorization required", status=403, code="permission_denied"
                )
            )
        try:
            action = request.scope["route"].name
            if action == "organization_task_bundle_export":
                from ..services.portability_organization import export_organization_task_bundle

                team_id = request.path_params["team_id"]
                with tempfile.NamedTemporaryFile(
                    prefix=".task-bundle-",
                    suffix=".zip",
                    dir=self.service.portability.transfer_root,
                    delete=False,
                ) as temporary:
                    archive_path = Path(temporary.name)
                try:
                    metadata = await asyncio.to_thread(
                        export_organization_task_bundle,
                        self.service.portability,
                        team_id,
                        archive_path,
                        owner=from_request(request),
                    )
                    response = StreamingResponse(
                        _snapshot_chunks(archive_path),
                        media_type="application/zip",
                        headers={
                            "X-Snapshot-SHA256": str(metadata["sha256"]),
                            "Content-Length": str(metadata["size"]),
                            "X-Snapshot-Size": str(metadata["size"]),
                            "X-Snapshot-Inventory": _snapshot_inventory_header(
                                metadata["inventory"]  # type: ignore[arg-type]
                            ),
                        },
                    )
                    response.headers["Cache-Control"] = "private, no-store"
                    return response
                except Exception:
                    archive_path.unlink(missing_ok=True)
                    raise
            if action in {
                "organization_task_bundle_inspect",
                "organization_task_bundle_import",
            }:
                from ..services.portability_organization import (
                    import_organization_task_bundle,
                    inspect_organization_task_bundle,
                )

                if (
                    request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    != "application/zip"
                ):
                    raise StoreError("ZIP content type required", status=422, code="bundle_rejected")
                context = from_request(request)
                if not context.subject:
                    raise StoreError(
                        "Verified identity required", status=403, code="permission_denied"
                    )
                with tempfile.NamedTemporaryFile(
                    prefix=".task-bundle-",
                    suffix=".zip",
                    dir=self.service.portability.transfer_root,
                    delete=False,
                ) as temporary:
                    archive_path = Path(temporary.name)
                    digest = hashlib.sha256()
                    size = 0
                    try:
                        async for chunk in request.stream():
                            size += len(chunk)
                            if size > MAX_COMPRESSED:
                                raise StoreError(
                                    "snapshot exceeds size limit", status=413, code="bundle_rejected"
                                )
                            digest.update(chunk)
                            temporary.write(chunk)
                    except Exception:
                        archive_path.unlink(missing_ok=True)
                        raise
                try:
                    expected_digest = request.headers[SNAPSHOT_SHA_HEADER]
                    expected_size = int(request.headers[SNAPSHOT_SIZE_HEADER])
                    if expected_digest != digest.hexdigest() or expected_size != size:
                        raise StoreError(
                            "snapshot digest or size mismatch", status=422, code="bundle_rejected"
                        )
                    if action == "organization_task_bundle_inspect":
                        report = await asyncio.to_thread(
                            inspect_organization_task_bundle,
                            self.service.portability,
                            archive_path,
                            digest=digest.hexdigest(),
                        )
                        response = self.success(report, "task bundle inspected", 200)
                        response.headers["Cache-Control"] = "private, no-store"
                        return response
                    department_id = (
                        request.headers.get("x-xnobrain-department-id")
                        or request.query_params.get("department_id")
                        or ""
                    ).strip()
                    report = await asyncio.to_thread(
                        import_organization_task_bundle,
                        self.service.portability,
                        archive_path,
                        operation_id=request.headers[SNAPSHOT_OPERATION_HEADER],
                        digest=digest.hexdigest(),
                        recipient="\x00".join(
                            (context.subject, context.tenant_id, context.organization_id)
                        ),
                        department_id=department_id,
                    )
                    self.service.agents.sync_profiles_registry()
                    self.service._cache.invalidate("agents")
                    self.service._cache.invalidate("teams")
                    response = self.success(report, "task bundle imported", 201)
                    response.headers["Cache-Control"] = "private, no-store"
                    return response
                finally:
                    archive_path.unlink(missing_ok=True)
            if action in {
                "organization_snapshot_inspect",
                "organization_snapshot_refresh_checked",
            } and not feature_enabled(FEATURE_ORGANIZATION_TEAM_AGENTS):
                raise StoreError("Team agent updates are disabled", status=404, code="not_found")
            if action in {"organization_snapshot_inspect", "organization_snapshot_receipt"}:
                from ..services.portability_organization import (
                    inspect_organization_profile,
                    organization_refresh_receipt,
                )

                context = from_request(request)
                recipient = "\x00".join(
                    (context.subject, context.tenant_id, context.organization_id)
                )
                arguments = [self.service.portability, request.path_params["agent_id"], recipient]
                callback = inspect_organization_profile
                if action == "organization_snapshot_receipt":
                    if (
                        request.path_params["operation_id"]
                        != request.headers[SNAPSHOT_OPERATION_HEADER]
                    ):
                        raise StoreError("Operation mismatch", status=403, code="permission_denied")
                    callback = organization_refresh_receipt
                    arguments.extend(
                        [
                            request.headers[SNAPSHOT_OPERATION_HEADER],
                            request.headers[SNAPSHOT_SHA_HEADER],
                        ]
                    )
                result = await asyncio.to_thread(callback, *arguments)
                response = self.success(result)
                response.headers["Cache-Control"] = "private, no-store"
                return response
            if request.scope["route"].name == "community_snapshot_receipt":
                if (
                    request.path_params["operation_id"]
                    != request.headers[SNAPSHOT_OPERATION_HEADER]
                ):
                    raise StoreError("Operation mismatch", status=403, code="permission_denied")
                result = await asyncio.to_thread(
                    snapshot_receipt,
                    self.service.repository,
                    from_request(request),
                    request.headers[SNAPSHOT_OPERATION_HEADER],
                    request.headers[SNAPSHOT_SHA_HEADER],
                )
                response = self.success(result)
                response.headers["Cache-Control"] = "private, no-store"
                return response
            organization = request.scope["route"].name.startswith("organization_snapshot_")
            if request.scope["route"].name in {
                "community_snapshot_export",
                "organization_snapshot_export",
            }:
                agent_id = request.path_params["agent_id"]
                with tempfile.NamedTemporaryFile(
                    prefix=".community-",
                    suffix=".zip",
                    dir=self.service.portability.transfer_root,
                    delete=False,
                ) as temporary:
                    archive_path = Path(temporary.name)
                try:
                    metadata = await asyncio.to_thread(
                        self.service.portability.export_shareable,
                        agent_id,
                        archive_path,
                        owner=from_request(request),
                        **({"organization": True} if organization else {}),
                    )
                    response = StreamingResponse(
                        _snapshot_chunks(archive_path),
                        media_type="application/zip",
                        headers={
                            "X-Snapshot-SHA256": metadata["sha256"],
                            "Content-Length": str(metadata["size"]),
                            "X-Snapshot-Size": str(metadata["size"]),
                            "X-Snapshot-Format-Version": str(
                                metadata.get("format_version")
                                or (
                                    ORGANIZATION_SNAPSHOT_KIND
                                    if organization
                                    else WORKFLOW_SNAPSHOT_KIND
                                )
                            ),
                            "X-Snapshot-Inventory": _snapshot_inventory_header(
                                metadata["inventory"]
                            ),
                        },
                    )
                    response.headers["Cache-Control"] = "private, no-store"
                    return response
                except Exception:
                    archive_path.unlink(missing_ok=True)
                    raise
            if (
                request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/zip"
            ):
                raise StoreError("ZIP content type required", code="invalid_bundle")
            if not from_request(request).subject:
                raise StoreError("Verified identity required", status=403, code="permission_denied")
            with tempfile.NamedTemporaryFile(
                prefix=".community-",
                suffix=".zip",
                dir=self.service.portability.transfer_root,
                delete=False,
            ) as temporary:
                archive_path = Path(temporary.name)
                digest = hashlib.sha256()
                size = 0
                try:
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > MAX_COMPRESSED:
                            raise StoreError(
                                "snapshot exceeds size limit", status=413, code="invalid_bundle"
                            )
                        digest.update(chunk)
                        temporary.write(chunk)
                except Exception:
                    archive_path.unlink(missing_ok=True)
                    raise
            try:
                expected_digest = request.headers[SNAPSHOT_SHA_HEADER]
                expected_size = int(request.headers[SNAPSHOT_SIZE_HEADER])
                if expected_digest != digest.hexdigest() or expected_size != size:
                    raise StoreError(
                        "snapshot digest or size mismatch", code="invalid_bundle_checksum"
                    )
                operation_id = request.headers[SNAPSHOT_OPERATION_HEADER]
                context = from_request(request)
                report = await asyncio.to_thread(
                    self.service.portability.apply_shareable_file,
                    archive_path,
                    operation_id=operation_id,
                    digest=digest.hexdigest(),
                    organization=organization,
                    refresh_target=(
                        request.path_params["agent_id"]
                        if request.scope["route"].name
                        in {
                            "organization_snapshot_refresh",
                            "organization_snapshot_refresh_checked",
                        }
                        else None
                    ),
                    expected_fingerprint=request.path_params.get("fingerprint"),
                    recipient="\x00".join(
                        (context.subject, context.tenant_id, context.organization_id)
                    ),
                )
            finally:
                archive_path.unlink(missing_ok=True)
            self.service.agents.sync_profiles_registry()
            report["sha256"] = digest.hexdigest()
            report["size"] = size
            self.service._cache.invalidate("agents")
            response = self.success(report, "community snapshot imported", 201)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        except EXPECTED_ERRORS as error:
            return self.failure(error)

    @staticmethod
    def bundle_task_identity(request: Request) -> tuple[str, str]:
        context = from_request(request)
        if context.subject:
            return f"{context.tenant_id}:{context.organization_id}", context.subject
        if os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "").strip():
            raise StoreError("Verified identity required", status=403, code="permission_denied")
        # Standalone Runtime is already protected by its host access policy and
        # has one workspace owner. Never derive this scope from browser fields.
        return "standalone", "owner"

    async def bundle_task(self, request: Request, body: dict[str, Any]) -> Response:
        try:
            scope, actor = self.bundle_task_identity(request)
            tasks = self.service.portability_tasks
            operation = request.scope["route"].name
            status = 200
            if operation in {"bundle_task_create", "bundle_task_import"}:
                if operation == "bundle_task_import" and not feature_enabled(
                    FEATURE_AGENT_PORTABILITY
                ):
                    upload_id = self.service.portability.repository._id(
                        body.get("upload_id"), "upload id"
                    )
                    directory = self.service.portability._transfer_dir(
                        self.service.portability.upload_root, upload_id
                    )
                    metadata = self.service.portability._read_metadata(directory)
                    if metadata.get("purpose") != "profile-example":
                        raise StoreError(
                            "agent portability is disabled", status=404, code="not_found"
                        )
                result, _ = await asyncio.to_thread(
                    tasks.create_import
                    if operation == "bundle_task_import"
                    else tasks.create_export,
                    body,
                    scope=scope,
                    actor=actor,
                    key=request.headers.get("Idempotency-Key"),
                )
                status = 202 if result["status"] in {"PENDING", "PROCESSING"} else 200
            elif operation == "bundle_task_delete":
                result = await asyncio.to_thread(
                    tasks.delete_export,
                    request.path_params["transfer_id"],
                    scope=scope,
                    actor=actor,
                )
            elif operation == "bundle_task_get":
                result = await asyncio.to_thread(
                    tasks.get,
                    request.path_params["task_id"],
                    scope=scope,
                    actor=actor,
                )
            else:
                result = await asyncio.to_thread(
                    tasks.list,
                    scope=scope,
                    actor=actor,
                    before=request.query_params.get("cursor", ""),
                    limit=int(request.query_params.get("limit", "50")),
                )
            response = self.success(result, "Snapshot task", status)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        except EXPECTED_ERRORS as error:
            response = self.failure(error)
            if response.status_code == 429:
                response.headers["Retry-After"] = "5"
            return response
        except (ValueError, TypeError):
            return self.failure(StoreError("Invalid task request", code="invalid_task_request"))

    async def bundle_export(self, _request: Request, body: dict[str, Any]) -> Response:
        try:
            payload, filename = self.service.export_bundle(body)
            return Response(
                payload,
                media_type="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        except EXPECTED_ERRORS as error:
            return self.failure(error)

    async def bundle_upload(self, request: Request) -> Response:
        try:
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise ValueError("bundle file is required")
            payload = await upload.read()
            if hasattr(upload, "close"):
                await upload.close()
            operation = request.scope["route"].name
            if operation == "bundle_inspect":
                result, message, status = (
                    self.service.inspect_bundle(payload),
                    "bundle inspected successfully",
                    200,
                )
            elif operation == "bundle_dry_run":
                result, message, status = (
                    self.service.dry_run_bundle(payload),
                    "bundle dry run completed successfully",
                    200,
                )
            else:
                result, message, status = (
                    self.service.apply_bundle(payload),
                    "bundle imported successfully",
                    201,
                )
            return self.success(result, message, status)
        except EXPECTED_ERRORS as error:
            return self.failure(error)
        except (ValueError, KeyError, TypeError) as error:
            error.status, error.code = 400, "invalid_bundle"
            return self.failure(error)

    async def bundle_part(self, request: Request) -> Response:
        timing = None
        stage = "runtime_body"
        started = time.monotonic()
        try:
            transfer_id = request.path_params["transfer_id"]
            part_number = request.path_params["part_number"]
            operation = request.scope["route"].name
            if operation == "bundle_upload_part":
                timing = UploadTiming(transfer_id, part_number, request.headers)
                content_length = request.headers.get("content-length")
                if content_length is not None:
                    declared_length = int(content_length)
                    if declared_length <= 0 or declared_length > UPLOAD_CHUNK_SIZE:
                        raise ValueError("upload part size is invalid")
                payload_buffer = bytearray()
                async for chunk in request.stream():
                    if len(payload_buffer) + len(chunk) > UPLOAD_CHUNK_SIZE:
                        raise ValueError("upload part size is invalid")
                    payload_buffer.extend(chunk)
                if not payload_buffer:
                    raise ValueError("upload part size is invalid")
                payload = bytes(payload_buffer)
                timing.record(stage, started)
                stage, started = "runtime_checksum", time.monotonic()
                expected_hash = str(request.headers.get("x-part-sha256") or "").lower()
                if (
                    expected_hash
                    and expected_hash != __import__("hashlib").sha256(payload).hexdigest()
                ):
                    raise ValueError("upload part checksum is invalid")
                timing.record(stage, started)
                stage, started = "runtime_persist", time.monotonic()

                def persist():
                    # to_thread inherits context, but queue latency is measured explicitly.
                    timing.record("runtime_thread_queue", started)
                    persist_started = time.monotonic()
                    failed = True
                    try:
                        result = self.service.put_bundle_upload_part(
                            transfer_id, part_number, payload
                        )
                        failed = False
                        return result
                    finally:
                        timing.record("runtime_persist", persist_started, failed=failed)

                result = await asyncio.to_thread(persist)
                return self.success(result, "bundle part uploaded", 201)
            if operation == "bundle_task_part":
                scope, actor = self.bundle_task_identity(request)
                payload, metadata = await asyncio.to_thread(
                    self.service.portability_tasks.read_part,
                    transfer_id,
                    part_number,
                    scope=scope,
                    actor=actor,
                )
            else:
                payload, metadata = self.service.bundle_export_part(transfer_id, part_number)
            return Response(
                payload,
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": f'attachment; filename="{metadata["filename"]}.part{int(part_number):08d}"',
                    "X-Transfer-Filename": metadata["filename"],
                    "X-Part-Number": str(part_number),
                    "X-Total-Parts": str(metadata["total_parts"]),
                    "X-Part-SHA256": __import__("hashlib").sha256(payload).hexdigest(),
                },
            )
        except EXPECTED_ERRORS as error:
            if timing is not None and stage != "runtime_persist":
                timing.record(stage, started, failed=True)
            return self.failure(error)
        except (ValueError, KeyError, TypeError) as error:
            if timing is not None and stage != "runtime_persist":
                timing.record(stage, started, failed=True)
            error.status, error.code = 400, "invalid_bundle_part"
            return self.failure(error)
