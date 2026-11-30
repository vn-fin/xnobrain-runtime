"""Use Control's Team workspace authority from a single authorized Room stage."""

import asyncio
import hashlib
import mimetypes
import re
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

import httpx

from ..integrations.team_room_isolation import room_read_result
from ..repositories.team_room_workspace import ROOM_TEXT_BYTES, room_path, room_text
from .base import ServiceError
from .organization_artifacts import artifact_io, import_command_artifact, upload_command_artifact

LEASE_HEADER = "X-XNOBrain-Runner-Lease-ID"
WORKSPACE_TOOL_INSTRUCTIONS = (
    "\n\nTeam workspace: use list_files, read_file and write_file with workspace/ paths. "
    "List workspace for the root. Read a file before editing it. Writes to workspace/ publish "
    "to this Team immediately when authorized. Report any file operation errors."
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_CODES = {
    401: "organization_execution_revoked",
    403: "organization_execution_revoked",
    404: "workspace_path_not_found",
    409: "workspace_conflict",
    410: "organization_execution_revoked",
    413: "workspace_file_too_large",
    422: "invalid_workspace_path",
    429: "room_budget_exhausted",
}


def _identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _workspace_error(code="organization_execution_unavailable", status=503):
    return ServiceError("Team workspace operation unavailable", status=status, code=code)


async def request_room_workspace(client, url, headers, suffix, body, *, idempotency_key=None):
    if idempotency_key:
        headers = {**headers, "Idempotency-Key": idempotency_key}
    # Only a stable key lets a lost response safely retry publication.
    for attempt in range(2 if idempotency_key else 1):
        try:
            response = await client.post(url + suffix, headers=headers, json=body)
            if response.status_code in _CODES:
                raise _workspace_error(_CODES[response.status_code], response.status_code)
            response.raise_for_status()
            envelope = response.json()
            data = envelope["data"]
            if envelope.get("success") is False or not isinstance(data, dict):
                raise ValueError("invalid workspace response")
            return data
        except ServiceError:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            if attempt or not idempotency_key:
                raise _workspace_error() from None


class OrganizationRoomWorkspace:
    def __init__(self, platform, agent_id, run_id, request, operation_scope, *, native=False):
        self.platform = platform
        self.agent_id = agent_id
        self.run_id = run_id
        self.request = request
        self.binding = {"agent_id": agent_id} if native else {}
        self.operation_scope = operation_scope
        self._observed = {}
        self._read_versions = {}
        self.artifacts = {}
        self._lock = asyncio.Lock()

    async def __call__(self, operation, args):
        async with self._lock:
            path = room_path(args.get("path"), root=operation == "list_files")
            if operation == "list_files":
                return await self._list(path, args.get("cursor"))
            if operation == "read_file":
                return await self._read(path, args)
            return await self._write(path, room_text(args.get("content")))

    async def _list(self, path, cursor):
        body = {**self.binding, "path": path, "limit": 100}
        if cursor:
            if not isinstance(cursor, str) or len(cursor) > 2048:
                raise _workspace_error("invalid_workspace_cursor", 400)
            body["cursor"] = cursor
        page = await self.request("/workspace/manifest", body)
        rows = page.get("entries")
        writable = page.get("can_write")
        next_cursor = page.get("next_cursor")
        if (
            not isinstance(rows, list)
            or len(rows) > body["limit"]
            or type(writable) is not bool
            or next_cursor is not None
            and (not isinstance(next_cursor, str) or len(next_cursor) > 2048)
        ):
            raise _workspace_error()
        entries = []
        for row in rows:
            entries.append(self._entry(row, path))
        return {"path": path, "entries": entries, "can_write": writable, "next_cursor": next_cursor}

    def _entry(self, row, parent):
        if not isinstance(row, dict):
            raise _workspace_error()
        path = room_path(row.get("path"))
        directory, _, name = path.rpartition("/")
        kind = row.get("type")
        writable = row.get("can_write")
        if directory != parent or kind not in {"file", "directory"} or type(writable) is not bool:
            raise _workspace_error()
        entry = {"name": name, "path": path, "type": kind, "can_write": writable}
        if kind == "file":
            artifact, version, size = (
                row.get(field) for field in ("artifact_id", "version_id", "size_bytes")
            )
            if (
                not _identifier(artifact)
                or not _identifier(version)
                or type(size) is not int
                or size < 0
            ):
                raise _workspace_error()
            entry["size_bytes"] = size
            self._observed[path] = (artifact, version)
        return entry

    async def _read(self, path, args):
        body = {**self.binding, "path": path}
        observed = self._observed.get(path)
        if observed:
            body["version_id"] = observed[1]
        try:
            item = await self.request("/workspace/read", body)
        except ServiceError as error:
            if error.status in {404, 409}:
                self._forget(path)
            raise
        artifact, version = self._reference(item, "input")
        transfer, size = item.get("transfer"), item.get("size_bytes")
        if (
            observed
            and (artifact, version) != observed
            or not isinstance(transfer, dict)
            or transfer.get("method") != "GET"
            or type(size) is not int
            or size < 0
            or not all(
                isinstance(item.get(field), str) for field in ("name", "digest", "media_type")
            )
        ):
            raise _workspace_error("room_artifact_unavailable", 403)
        if size > ROOM_TEXT_BYTES:
            raise _workspace_error("workspace_file_too_large", 413)
        with TemporaryDirectory(prefix="xno-room-file-") as directory:
            scratch = Path(directory).resolve()
            await artifact_io(
                import_command_artifact,
                self.platform,
                self.agent_id,
                item,
                "content",
                self.run_id,
                workspace=scratch,
            )
            answer = room_read_result(path, (scratch / "content").read_bytes(), args)
        if "error" not in answer:
            self._read_versions[path] = (artifact, version)
        return answer

    async def _write(self, path, content):
        previous = self._read_versions.get(path) or self._observed.get(path)
        version = previous[1] if previous else ""
        digest = hashlib.sha256(content).hexdigest()
        key = hashlib.sha256(
            f"{self.operation_scope}\n{path}\n{version}\n{digest}".encode()
        ).hexdigest()

        async def authorize(body):
            return await self.request(
                "/output-uploads",
                {**body, "workspace_path": path, "base_version_id": version},
                idempotency_key=f"{key}:create",
            )

        async def complete(upload_id, body):
            if not _identifier(upload_id):
                raise _workspace_error()
            return await self.request(
                f"/output-uploads/{upload_id}/complete", body, idempotency_key=f"{key}:complete"
            )

        with TemporaryDirectory(prefix="xno-room-file-") as directory:
            scratch = Path(directory).resolve()
            source = scratch / PurePosixPath(path).name
            source.write_bytes(content)
            try:
                published = await upload_command_artifact(
                    self.platform,
                    self.agent_id,
                    source,
                    authorize,
                    complete,
                    workspace=scratch,
                    media_type=mimetypes.guess_type(source.name)[0] or "text/plain",
                )
            except ServiceError as error:
                if error.status in {404, 409}:
                    self._forget(path)
                raise
            except (TypeError, ValueError, KeyError):
                raise _workspace_error("output_publish_failed", 502) from None
        artifact, new_version = self._reference(published, "output")
        checksum = f"sha256:{digest}"
        size = published.get("size_bytes", len(content))
        if (
            previous
            and previous[0] != artifact
            or published.get("digest", checksum) != checksum
            or type(size) is not int
            or size != len(content)
        ):
            raise _workspace_error("output_publish_failed", 502)
        self._observed[path] = self._read_versions[path] = (artifact, new_version)
        self.artifacts.pop(path, None)
        self.artifacts[path] = {
            "artifact_id": artifact,
            "version_id": new_version,
            "purpose": "output",
            "digest": checksum,
            "size_bytes": size,
        }
        return {"path": path, "bytes_written": len(content)}

    def _forget(self, path):
        self._observed.pop(path, None)
        self._read_versions.pop(path, None)

    @staticmethod
    def _reference(item, purpose):
        if not isinstance(item, dict):
            raise _workspace_error("room_artifact_unavailable", 403)
        artifact, version = item.get("artifact_id"), item.get("version_id")
        if item.get("purpose") != purpose or not _identifier(artifact) or not _identifier(version):
            raise _workspace_error("room_artifact_unavailable", 403)
        return artifact, version
