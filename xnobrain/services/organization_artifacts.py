"""Private workspace side of explicitly approved organization transfers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import tempfile
from contextlib import nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.error import URLError
from urllib.request import Request, urlopen

from .base import ServiceError
from .workspaces import _validate_create_path

_HEX = re.compile(r"^[a-f0-9]{64}$")


def _digest(value: str) -> str:
    value = value.lower().removeprefix("sha256:")
    if _HEX.fullmatch(value):
        return value
    try:
        raw = base64.b64decode(value, validate=True)
        if len(raw) == 32:
            return raw.hex()
    except Exception:
        pass
    raise ServiceError("artifact checksum is invalid", status=400, code="invalid_artifact_checksum")


def _expiry(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ServiceError(
            "transfer authorization is invalid", status=400, code="invalid_transfer_authorization"
        )


def _http_transfer_origins() -> tuple[str, ...]:
    """Plain-HTTP storage origins of a local development stack (unset in deployments)."""
    configured = os.getenv("RUNTIME_ORGANIZATION_TRANSFER_HTTP_ORIGINS", "")
    origins = (item.strip().rstrip("/") for item in configured.split(","))
    return tuple(f"{origin}/" for origin in origins if origin.startswith("http://"))


def _open(transfer: Mapping[str, Any], *, data=None):
    if _expiry(str(transfer.get("expires_at") or "")) <= datetime.now(timezone.utc):
        raise ServiceError(
            "transfer authorization expired", status=410, code="transfer_authorization_expired"
        )
    url = str(transfer.get("url") or "")
    allowed = ("https://", "http://localhost:", "http://127.0.0.1:", *_http_transfer_origins())
    if not url.startswith(allowed):
        raise ServiceError(
            "transfer authorization is invalid", status=400, code="invalid_transfer_authorization"
        )
    req = Request(
        url,
        data=data,
        method=str(transfer.get("method")),
        headers={str(k): str(v) for k, v in dict(transfer.get("headers") or {}).items()},
    )
    try:
        return urlopen(req, timeout=60)
    except URLError as exc:
        raise ServiceError(
            "organization storage is unavailable", status=503, code="storage_unavailable"
        ) from exc


def import_command_artifact(platform, agent_id, item, destination, run_id, *, workspace=None):
    scope = {"workspace": workspace} if workspace is not None else {}
    return platform.import_organization_artifact(
        agent_id,
        {
            "file_id": item["artifact_id"],
            "version_id": item["version_id"],
            "name": item["name"],
            "size_bytes": item["size_bytes"],
            "sha256": item["digest"],
            "media_type": item["media_type"],
            "transfer": item["transfer"],
            "destination": destination,
            "collision": "cancel",
            "run_id": run_id,
        },
        **scope,
    )


async def artifact_io(operation, *args, **kwargs):
    """Keep the transfer's sandbox in place until its blocking I/O has stopped."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(Exception):
            await task
        raise


async def upload_command_artifact(
    platform,
    agent_id,
    source,
    authorize,
    complete,
    *,
    workspace=None,
    media_type="application/octet-stream",
):
    scope = {"workspace": workspace} if workspace is not None else {}
    root = workspace if workspace is not None else platform.agents.workspace_dir(agent_id).resolve()
    relative = source.relative_to(root).as_posix()
    info = platform.inspect_organization_artifact(agent_id, {"path": relative}, **scope)
    body = {
        "agent_id": agent_id,
        "name": source.name,
        "size_bytes": info["size_bytes"],
        "media_type": media_type,
        "sha256": info["sha256"],
        "classification": "normal",
    }
    upload = await authorize(body)
    if "completed_artifact" in upload:
        return completed_room_upload(upload)
    parts = []
    if upload.get("multipart_parts"):
        part_size = int(upload.get("part_size_bytes") or 0)
        if part_size <= 0:
            raise ValueError("invalid multipart upload authorization")
        with source.open("rb") as stream:
            for authorization in upload["multipart_parts"]:
                chunk = stream.read(part_size)
                if not chunk:
                    raise ValueError("multipart upload authorization has too many parts")
                transfer = {
                    "url": authorization["url"],
                    "method": "PUT",
                    "expires_at": authorization["expires_at"],
                    "headers": {"Content-Length": str(len(chunk))},
                }
                etag = await artifact_io(
                    platform.publish_organization_artifact_part, transfer, chunk
                )
                parts.append({"part_number": int(authorization["part_number"]), "etag": etag})
            if stream.read(1):
                raise ValueError("multipart upload authorization has too few parts")
    else:
        await artifact_io(
            platform.publish_organization_artifact,
            agent_id,
            {
                "path": relative,
                "file_id": upload["file"]["id"],
                "version_id": upload["version"]["id"],
                "transfer": upload["transfer"],
                "approved": True,
            },
            **scope,
        )
    try:
        return await complete(
            upload["upload_id"],
            {"size_bytes": info["size_bytes"], "sha256": info["sha256"], "parts": parts},
        )
    except ServiceError as error:
        if error.code != "organization_execution_unavailable":
            raise
        replay = await authorize(body)
        if "completed_artifact" not in replay:
            raise
        return completed_room_upload(replay)


def completed_room_upload(upload):
    reply = upload.get("completed_artifact")
    file_id = upload["file"]["id"]
    version = upload["version"]
    if (
        not file_id
        or not version.get("id")
        or version.get("scan_state") != "ready"
        or not isinstance(reply, dict)
        or reply.get("purpose") != "output"
        or reply.get("artifact_id") != file_id
        or reply.get("version_id") != version["id"]
    ):
        raise ValueError("invalid completed room output")
    return reply


def _private_artifact_path(workspace, relative):
    path = workspace / relative
    if path.resolve() != path:
        raise ServiceError(
            "artifact path is unavailable", status=403, code="invalid_workspace_path"
        )
    return path


class OrganizationArtifactsServiceMixin:
    @staticmethod
    def publish_organization_artifact_part(transfer: Mapping[str, Any], data: bytes) -> str:
        if transfer.get("method") != "PUT":
            raise ServiceError(
                "upload capability required", status=400, code="invalid_transfer_authorization"
            )
        with _open(transfer, data=data) as response:
            if response.status >= 300:
                raise ServiceError(
                    "organization upload failed", status=503, code="storage_unavailable"
                )
            etag = str(response.headers.get("ETag") or "").strip()
            if not etag:
                raise ServiceError(
                    "organization upload response is invalid",
                    status=503,
                    code="storage_unavailable",
                )
            return etag

    def inspect_organization_artifact(
        self, agent_id: str, body: Mapping[str, Any], *, workspace: Path | None = None
    ) -> dict[str, Any]:
        relative = _validate_create_path(body.get("path"))
        source = (
            _private_artifact_path(workspace, relative)
            if workspace is not None
            else self.workspace_file(agent_id, relative)
        )
        if source.is_symlink() or not source.is_file():
            raise ServiceError(
                "artifact source must be a regular file", status=400, code="invalid_workspace_path"
            )
        digest = hashlib.sha256()
        size = 0
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
        return {
            "name": source.name,
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "path": relative,
            "ownership": "personal",
        }

    def publish_organization_artifact(
        self, agent_id: str, body: Mapping[str, Any], *, workspace: Path | None = None
    ) -> dict[str, Any]:
        if body.get("approved") is not True:
            raise ServiceError(
                "publication audience approval is required",
                status=409,
                code="publication_approval_required",
            )
        transfer = dict(body.get("transfer") or {})
        info = self.inspect_organization_artifact(agent_id, body, workspace=workspace)
        if transfer.get("method") != "PUT":
            raise ServiceError(
                "upload capability required", status=400, code="invalid_transfer_authorization"
            )
        source = (
            _private_artifact_path(workspace, info["path"])
            if workspace is not None
            else self.workspace_file(agent_id, body.get("path"))
        )
        expected = int(transfer.get("headers", {}).get("Content-Length", info["size_bytes"]))
        if expected != info["size_bytes"]:
            raise ServiceError("artifact size changed", status=409, code="artifact_changed")
        with source.open("rb") as stream:
            with _open(transfer, data=stream.read()) as response:
                if response.status >= 300:
                    raise ServiceError(
                        "organization upload failed", status=503, code="storage_unavailable"
                    )
        return {
            **info,
            "file_id": body["file_id"],
            "version_id": body["version_id"],
            "ownership": "organization",
        }

    def import_organization_artifact(
        self, agent_id: str, body: Mapping[str, Any], *, workspace: Path | None = None
    ) -> dict[str, Any]:
        transfer = dict(body.get("transfer") or {})
        expected = int(body["size_bytes"])
        digest_expected = _digest(str(body["sha256"]))
        relative = _validate_create_path(body.get("destination"))
        if workspace is not None:
            root = workspace
            target = _private_artifact_path(root, relative)
        else:
            root = self.agents.workspace_dir(agent_id).resolve()
            target = self.agents._workspace_path(agent_id, relative, require_file=True)
        blocked = {"memory", "skills", "config.yaml", "credentials", ".credentials", ".env"}
        parts = set(Path(relative).parts)
        if parts & blocked:
            raise ServiceError(
                "organization import destination is protected",
                status=403,
                code="protected_workspace_destination",
            )
        if target.exists():
            collision = body.get("collision", "cancel")
            if collision == "cancel":
                raise ServiceError(
                    "destination already exists", status=409, code="destination_exists"
                )
            if collision == "keep_both":
                stem, suffix = target.stem, target.suffix
                i = 2
                while target.exists():
                    target = target.with_name(f"{stem} ({i}){suffix}")
                    i += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".org-import-", dir=target.parent)
        size = 0
        digest = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as out:
                with _open(transfer) as response:
                    while True:
                        chunk = response.read(min(1024 * 1024, expected - size + 1))
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > expected:
                            raise ServiceError(
                                "artifact size mismatch", status=422, code="file_checksum_mismatch"
                            )
                        digest.update(chunk)
                        out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            if size != expected or digest.hexdigest() != digest_expected:
                raise ServiceError(
                    "artifact checksum mismatch", status=422, code="file_checksum_mismatch"
                )
            checkpoint = (
                self.checkpoints.mutation(
                    agent_id, f"before organization artifact import: {relative}"
                )
                if target.exists() and body.get("collision") == "replace"
                else nullcontext()
            )
            with checkpoint:
                os.replace(tmp, target)
            parent_fd = os.open(target.parent, os.O_RDONLY)
            os.fsync(parent_fd)
            os.close(parent_fd)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        return {
            "file_id": body["file_id"],
            "version_id": body["version_id"],
            "path": target.relative_to(root).as_posix(),
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "ownership": "personal",
        }
