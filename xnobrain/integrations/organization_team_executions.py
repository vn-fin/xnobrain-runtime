"""Run-scoped Control protocol for remote member workers."""

import asyncio
import hashlib
import re
import uuid
from pathlib import PurePath

import httpx

from ..services.base import ServiceError
from ..services.organization_room_workspace import request_room_workspace

# Conflicts meaning the execution itself is gone or superseded.
_REVOKING_CONFLICTS = {"revision_conflict", "revoked"}


def stage_binding(request):
    binding = {}
    if request.get("_room_stage"):
        binding["stage"] = request["_room_stage"]
    if request.get("_room_step_id"):
        binding["step_id"] = request["_room_step_id"]
    return binding


class OrganizationTeamExecutionClient:
    def __init__(self, endpoint, organization_id, run_id, capability):
        self.url = (
            endpoint.rstrip("/")
            + f"/xnobrain/api/control/v1/organizations/{organization_id}"
            + f"/agent-team-executions/{run_id}"
        )
        self.headers = {"Authorization": f"Bearer {capability}"}
        self.execution_scope = f"{organization_id}/{run_id}"

    async def request(self, method, suffix, body=None, *, idempotency_key=None):
        headers = self.headers
        if idempotency_key:
            headers = {**headers, "Idempotency-Key": idempotency_key}
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.request(
                    method, self.url + suffix, headers=headers, json=body
                )
                message = ""
                if response.status_code in {403, 409, 422, 429, 503}:
                    try:
                        envelope = response.json()
                    except ValueError:
                        envelope = {}
                    if isinstance(envelope, dict):
                        details = envelope.get("data")
                        message = (
                            details.get("code")
                            if isinstance(details, dict)
                            else envelope.get("message")
                        ) or ""
                    if not isinstance(message, str):
                        message = ""
                code = (
                    message
                    if len(message) <= 100
                    and re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", message)
                    else ""
                )
                # A specific Control conflict (for example an offline source
                # agent) is a step failure the team shows; only a forbidden or
                # superseded execution revokes the whole run.
                if response.status_code == 409 and code and code not in _REVOKING_CONFLICTS:
                    raise ServiceError(code, status=409, code=code)
                if response.status_code in {403, 429, 503} and code in {
                    "room_agent_not_runnable",
                    "room_artifact_unavailable",
                    "room_budget_exhausted",
                    "room_funding_unavailable",
                }:
                    raise ServiceError(code, status=response.status_code, code=code)
                if response.status_code in {403, 409}:
                    raise ServiceError(
                        "organization execution revoked",
                        status=403,
                        code="organization_execution_revoked",
                    )
                if response.status_code == 422:
                    raise ServiceError(
                        message or "organization execution invalid",
                        status=422,
                        code=code or "organization_execution_invalid",
                    )
                response.raise_for_status()
                if suffix == "/authorize" and response.status_code != 200:
                    return None
                return response.json()["data"]
        except ServiceError:
            raise
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise ServiceError(
                "organization execution unavailable",
                status=503,
                code="organization_execution_unavailable",
            ) from error

    async def record(self, record):
        await self.request("PUT", "/record", record)

    async def authorize(self, agent_id, *, input_artifact=None, stage=None, step_id=None):
        body = {"agent_id": agent_id}
        if stage:
            body["stage"] = stage
        if step_id:
            body["step_id"] = step_id
        if input_artifact is not None:
            body["include_input_artifact"] = True
        data = await self.request("POST", "/authorize", body)
        if not isinstance(data, dict) or data.get("authorized") is not True:
            raise ServiceError(
                "Organization execution revoked", status=403, code="organization_execution_revoked"
            )
        if input_artifact is None:
            return None
        approved = data.get("input_artifact")
        if not isinstance(approved, dict):
            raise room_source_unavailable()
        name = approved.get("name")
        transfer = approved.get("transfer")
        if (
            not input_artifact.get("version")
            or approved.get("artifact_id") != input_artifact["id"]
            or approved.get("version_id") != input_artifact["version"]
            or approved.get("purpose") != "input"
            or not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or PurePath(name).name != name
            or "\\" in name
            or any(ord(character) < 32 for character in name)
            or type(approved.get("size_bytes")) is not int
            or approved["size_bytes"] < 0
            or not isinstance(approved.get("digest"), str)
            or not isinstance(approved.get("media_type"), str)
            or not isinstance(transfer, dict)
            or transfer.get("method") != "GET"
        ):
            raise room_source_unavailable()
        return approved

    async def _upload_request(self, path, body, key):
        try:
            return await self.request("POST", path, body, idempotency_key=key)
        except ServiceError as error:
            if error.code != "organization_execution_unavailable":
                raise
            return await self.request("POST", path, body, idempotency_key=key)

    def output_key(self, output):
        return hashlib.sha256(f"{self.execution_scope}\n{output}".encode()).hexdigest()

    async def workspace_request(self, suffix, body, *, idempotency_key=None):
        async with httpx.AsyncClient(timeout=20) as client:
            return await request_room_workspace(
                client, self.url, self.headers, suffix, body, idempotency_key=idempotency_key
            )

    async def download_attachment(self, attachment_id):
        if not isinstance(attachment_id, str) or not re.fullmatch(
            r"[A-Za-z0-9._-]{1,128}", attachment_id
        ):
            raise ServiceError(
                "Invalid conversation attachment", status=403, code="room_attachment_unavailable"
            )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.get(
                    f"{self.url}/attachments/{attachment_id}", headers=self.headers
                )
                if response.status_code in {403, 404}:
                    raise ServiceError(
                        "Conversation attachment is unavailable",
                        status=403,
                        code="room_attachment_unavailable",
                    )
                response.raise_for_status()
                return response.content
        except ServiceError:
            raise
        except httpx.HTTPError as error:
            raise ServiceError(
                "Conversation attachment is unavailable",
                status=503,
                code="organization_execution_unavailable",
            ) from error

    async def authorize_output(self, body, key):
        return await self._upload_request("/output-uploads", body, f"{key}:create")

    async def complete_output(self, upload_id, body, key):
        if not isinstance(upload_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", upload_id):
            raise ValueError("invalid output upload identifier")
        return await self._upload_request(
            f"/output-uploads/{upload_id}/complete", body, f"{key}:complete"
        )

    async def chat(self, agent_id, request, *, room_isolated=False, on_started=None):
        submission = {
            "call_id": uuid.uuid4().hex,
            "agent_id": agent_id,
            "message": request["message"],
            "model": request.get("model"),
            "toolsets": request.get("toolsets", []),
            "skills": request.get("skills", []),
            **stage_binding(request),
        }
        if room_isolated:
            submission["room_isolated"] = True
        try:
            work = await self.request("POST", "/workers", submission)
        except ServiceError as error:
            if not room_isolated or error.code != "organization_execution_unavailable":
                raise
            work = await self.request("POST", "/workers", submission)
        worker_id = work["id"]
        finished = False
        notified = False
        try:
            async with asyncio.timeout(30 * 60):
                while True:
                    work = await self.request("GET", f"/workers/{worker_id}")
                    steps = work.get("steps") or []
                    if steps and steps[0]["status"] == "running" and on_started and not notified:
                        await on_started()
                        notified = True
                    if steps and steps[0]["status"] == "completed":
                        finished = True
                        result = {
                            "response": (steps[0].get("safe_summary") or {}).get("output", "")
                        }
                        artifacts = steps[0].get("artifact_refs") or []
                        if room_isolated and artifacts:
                            artifact = artifacts[0]
                            if artifact.get("artifact_id"):
                                result["artifact_ref"] = {"id": artifact["artifact_id"]}
                                if artifact.get("version_id"):
                                    result["artifact_ref"]["version"] = artifact["version_id"]
                        return result
                    if work["status"] in {"failed", "cancelled", "cancel_requested"} or (
                        steps and steps[0]["status"] in {"failed", "cancelled"}
                    ):
                        finished = True
                        # Keep the member Runtime's reason so the team step shows it.
                        reason = str((steps[0].get("error_code") if steps else "") or "")
                        raise ServiceError(
                            "member worker failed", code=reason or "member_worker_failed"
                        )
                    await asyncio.sleep(1)
        finally:
            if not finished:
                try:
                    await asyncio.shield(self.request("DELETE", f"/workers/{worker_id}"))
                except ServiceError:
                    pass  # Control also cancels all workers on the final run callback.


def room_source_unavailable():
    return ServiceError(
        "The selected room result is unavailable", status=403, code="room_artifact_unavailable"
    )
