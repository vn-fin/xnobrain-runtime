"""Outbound-only connector for delegated organization work.

The member's browser hands this Runtime a one-time enrollment token per
organization. Each organization then gets its own device credential and its
own loop for inventory, heartbeat and command polling, so one organization's
failure never stops another.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..integrations import organization_funding
from ..integrations.team_room_isolation import available as room_isolation_available
from ..repositories.base import StoreError
from ..repositories.organization_connector import (
    ORGANIZATION_ID,
    OrganizationConnectorRepository,
)
from ..repositories.runtime_update_gate import workspace_activity
from ..trusted_context import TrustedRequestContext
from .base import ServiceError
from .organization_artifacts import artifact_io, import_command_artifact, upload_command_artifact
from .organization_room_workspace import (
    LEASE_HEADER,
    WORKSPACE_TOOL_INSTRUCTIONS,
    OrganizationRoomWorkspace,
    request_room_workspace,
)

logger = logging.getLogger(__name__)

TERMINAL = {"completed", "failed", "timed_out", "cancelled"}
MAX_BACKOFF_SECONDS = 300
MAINTENANCE_CODES = frozenset(
    {
        "runtime_update_maintenance",
        "workspace_rebalance_maintenance",
        "workspace_memory_maintenance",
    }
)


class EnrollmentRejected(Exception):
    """Control refused the enrollment token; a new token is required."""


class DeviceRevoked(Exception):
    """Control no longer accepts this device's refresh token."""


def runner_poll_request():
    request = {"max_commands": 20, "wait_seconds": 0}
    if room_isolation_available():
        request["room_isolation_supported"] = True
        request["room_workspace_supported"] = True
    return request


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class OrganizationConnector:
    def __init__(self, platform):
        self.platform = platform
        self.store = OrganizationConnectorRepository(platform.repository)
        self.endpoint = os.getenv("RUNTIME_CONTROL_URL", "").rstrip("/")
        self.env_organization = os.getenv("RUNTIME_ORGANIZATION_ID", "")
        self.env_proof = os.getenv("RUNTIME_RUNNER_ENROLLMENT_PROOF", "")
        self.interval = max(2, int(os.getenv("RUNTIME_CONNECTOR_INTERVAL_SECONDS", "10")))
        self.task = None
        self.stop_event = asyncio.Event()
        self.wake = asyncio.Event()
        self.dispatch_paused = False
        self.active_commands: dict[str, tuple[str, str, str]] = {}
        self.links: dict[str, asyncio.Task] = {}
        self.key_path = self.store.root / "device-ed25519.key"

    @property
    def enabled(self):
        return bool(self.endpoint)

    async def start(self):
        if self.enabled and self.task is None:
            self.seed_env_connection()
            self.task = asyncio.create_task(self.run(), name="xnobrain-organization-connector")

    def seed_env_connection(self) -> None:
        """Unattended installs pass one Control-issued token through the env."""
        organization, proof = self.env_organization, self.env_proof.strip()
        if not (organization and proof) or not ORGANIZATION_ID.match(organization):
            return
        store = self.store.for_organization(organization)
        if store.state():
            return
        token = proof if proof.startswith(f"{organization}.") else f"{organization}.{proof}"
        store.save_state({"status": "pending", "enrollment_token": token, "updated_at": _now()})

    async def pause_dispatch(self) -> None:
        self.dispatch_paused = True

    def resume_dispatch(self) -> None:
        self.dispatch_paused = False

    async def cancel_active_commands(self) -> None:
        for agent_id, conversation_id, run_id in list(self.active_commands.values()):
            try:
                await self.platform.stop_run(agent_id, conversation_id, run_id)
            except Exception:
                continue

    async def stop(self):
        self.stop_event.set()
        tasks = [task for task in (self.task, *self.links.values()) if task]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.links.clear()

    def key(self):
        if self.key_path.exists():
            return Ed25519PrivateKey.from_private_bytes(self.key_path.read_bytes())
        key = Ed25519PrivateKey.generate()
        self.platform.repository.atomic_write(
            self.key_path,
            key.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            ),
            mode=0o600,
            replace=False,
        )
        return key

    def inventory(self):
        activity = self.platform.agent_activity()["agents"]
        return [
            {
                "agent_public_id": a["id"],
                "display_name": a.get("display_name") or a.get("name") or a["id"],
                # Control refuses personal worker dispatch to older runtimes
                # that would interpret the command as organization-owned work.
                "capabilities": ["personal_execution_v1"],
                "availability": "busy" if activity.get(a["id"]) == "running" else "available",
                "revision": 1,
            }
            for a in self.platform.list_agents()
        ]

    @staticmethod
    def execution_body(cmd, instruction, deadline):
        allowed_tools = list(cmd.get("allowed_toolsets") or [])
        allowed_skills = list(cmd.get("allowed_skills") or [])
        limits = dict(cmd.get("limits") or {})
        seconds = int(limits.get("max_duration_seconds") or 3600)
        seconds = min(
            seconds, max(30, int((deadline - datetime.now(timezone.utc)).total_seconds()))
        )
        return {
            "input": instruction,
            "run_mode": "background",
            "timeout_seconds": seconds,
            "toolsets": allowed_tools,
            "skills": allowed_skills,
            "organization_command": True,
            "approval_mode": cmd.get("approval_mode") or "local",
        }

    def link(self, organization_id: str) -> OrganizationLink:
        return OrganizationLink(self, self.store.for_organization(organization_id))

    # Browser-facing connection management. The browser only ever supplies a
    # Control-issued enrollment token, never its own credential.

    def connections(self) -> dict[str, Any]:
        return {"items": [self.link(org).view() for org in self.store.organizations()]}

    def connect(self, body: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled:
            raise StoreError(
                "organization connector is not configured",
                status=503,
                code="organization_connector_unavailable",
            )
        organization = str(body.get("organization_id") or "")
        token = str(body.get("enrollment_token") or "").strip()
        if not ORGANIZATION_ID.match(organization) or not token.startswith(f"{organization}."):
            raise StoreError(
                "enrollment token does not match the organization",
                status=400,
                code="invalid_enrollment_token",
            )
        self._stop_link(organization)
        link = self.link(organization)
        link.store.save_state(
            {"status": "pending", "enrollment_token": token, "updated_at": _now()}
        )
        self.wake.set()
        return link.view()

    def disconnect(self, organization_id: str) -> dict[str, Any]:
        if not ORGANIZATION_ID.match(organization_id):
            raise StoreError("invalid organization id", status=400, code="invalid_organization_id")
        self._stop_link(organization_id)
        self.store.for_organization(organization_id).remove()
        return {"organization_id": organization_id, "state": "removed"}

    def _stop_link(self, organization_id: str) -> None:
        task = self.links.pop(organization_id, None)
        if task is not None:
            task.cancel()

    def _sync_links(self, client) -> None:
        stored = set(self.store.organizations())
        for organization in list(self.links):
            if organization not in stored:
                self._stop_link(organization)
        for organization in stored:
            task = self.links.get(organization)
            if task is None or task.done():
                self.links[organization] = asyncio.create_task(
                    self.link(organization).run(client),
                    name=f"xnobrain-organization-connector-{organization}",
                )

    async def run(self):
        async with httpx.AsyncClient(timeout=20, verify=True) as client:
            while not self.stop_event.is_set():
                self._sync_links(client)
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=self.interval)
                except asyncio.TimeoutError:
                    pass


class OrganizationLink:
    """Connection to one organization, sharing the Runtime's device key."""

    def __init__(self, connector: OrganizationConnector, store: OrganizationConnectorRepository):
        self.connector = connector
        self.store = store
        self.organization = store.organization_id
        self.delay = connector.interval
        self.running: dict[str, asyncio.Task] = {}

    @property
    def platform(self):
        return self.connector.platform

    @property
    def endpoint(self):
        return self.connector.endpoint

    @property
    def dispatch_paused(self):
        return self.connector.dispatch_paused

    @property
    def active_commands(self):
        return self.connector.active_commands

    def key(self):
        return self.connector.key()

    def execution_body(self, cmd, instruction, deadline):
        return self.connector.execution_body(cmd, instruction, deadline)

    def view(self) -> dict[str, Any]:
        state = self.store.state()
        return {
            "organization_id": self.organization,
            "state": state.get("status") or "pending",
            "last_heartbeat_at": state.get("last_heartbeat_at"),
            "error_code": state.get("error_code"),
        }

    def _mark(self, status: str, error_code: str | None = None, **changes) -> dict[str, Any]:
        state = self.store.state()
        state.update(changes)
        state.update({"status": status, "error_code": error_code, "updated_at": _now()})
        self.store.save_state(state)
        return state

    @workspace_activity(lambda self: self.platform.repository.data_dir)
    def failed(self, error: Exception, delay: float) -> float | None:
        """Record a failed tick; return the next delay or None to stop."""
        if isinstance(error, EnrollmentRejected):
            self._mark("error", "enrollment_token_invalid", enrollment_token=None)
            return None
        if isinstance(error, DeviceRevoked):
            self._mark("revoked", "device_revoked", access_token=None, refresh_token=None)
            return None
        if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 401:
            # Force a refresh on the next tick; a refused refresh revokes.
            self._mark("error", "device_unauthorized", expires_at="1970-01-01T00:00:00+00:00")
            return self.connector.interval
        code = (
            "control_unreachable" if isinstance(error, httpx.TransportError) else "connector_failed"
        )
        self._mark("error", code)
        return min(MAX_BACKOFF_SECONDS, max(self.connector.interval, delay * 2))

    async def run_once(self, client) -> float | None:
        """Run one tick; return the delay before the next or None to stop."""
        try:
            try:
                await self.tick(client)
            except asyncio.CancelledError:
                raise
            except StoreError as error:
                if error.code in MAINTENANCE_CODES:
                    raise
                self.delay = self.failed(error, self.delay)
            except Exception as error:
                self.delay = self.failed(error, self.delay)
            else:
                self.delay = self.connector.interval
        except StoreError as error:
            # Admission may close before tick OR between a failed tick and its
            # error write. Maintenance is a pause, never a connection failure.
            if error.code not in MAINTENANCE_CODES:
                raise
            self.delay = self.connector.interval
        return self.delay

    async def run(self, client):
        try:
            while not self.connector.stop_event.is_set():
                delay = await self.run_once(client)
                if delay is None:
                    return
                await asyncio.sleep(delay)
        finally:
            for task in list(self.running.values()):
                task.cancel()

    def dispatch(self, client, state, cmd) -> None:
        """Run a command beside the loop so heartbeats continue during it."""
        cid = str(cmd.get("command_id") or "")
        if not cid or cid in self.running:
            return
        task = asyncio.create_task(
            self.command(client, state, cmd), name=f"xnobrain-organization-command-{cid}"
        )
        self.running[cid] = task

        def finished(done: asyncio.Task) -> None:
            self.running.pop(cid, None)
            if not done.cancelled() and done.exception() is not None:
                # An unacknowledged command's lease expires and Control
                # re-queues it; the error itself stays local.
                logger.warning(
                    "organization command failed",
                    extra={
                        "command_id": cid,
                        "error": getattr(done.exception(), "code", "")
                        or type(done.exception()).__name__,
                    },
                )

        task.add_done_callback(finished)

    def headers(self, state):
        # Long commands outlive the 15-minute access token; always send the
        # token the loop refreshed most recently.
        token = self.store.state().get("access_token") or state["access_token"]
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    async def enroll(self, client, token):
        key = self.key()
        pub = key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        response = await client.post(
            f"{self.endpoint}/xnobrain/api/control/v1/runner/enrollment-challenges",
            json={"enrollment_token": token, "device_public_key": base64.b64encode(pub).decode()},
        )
        if 400 <= response.status_code < 500:
            raise EnrollmentRejected
        response.raise_for_status()
        challenge = response.json()["data"]
        response = await client.post(
            f"{self.endpoint}/xnobrain/api/control/v1/runner/enroll",
            json={
                "challenge_id": challenge["challenge_id"],
                "signature": base64.b64encode(key.sign(challenge["challenge"].encode())).decode(),
                "device_metadata": {"runtime_version": os.getenv("XNOBRAIN_VERSION", "dev")},
            },
        )
        if 400 <= response.status_code < 500:
            raise EnrollmentRejected
        response.raise_for_status()
        enrolled = response.json()["data"]
        state = {
            "status": "pending",
            "device_id": enrolled["device_id"],
            "access_token": enrolled["access_token"],
            "expires_at": enrolled["expires_at"],
            "refresh_token": enrolled["refresh_token"],
            "heartbeat_sequence": 0,
            "inventory_revision": 0,
            "updated_at": _now(),
        }
        self.store.save_state(state)
        return state

    async def refresh_if_needed(self, client, state):
        expires = datetime.fromisoformat(str(state["expires_at"]).replace("Z", "+00:00"))
        if (expires - datetime.now(timezone.utc)).total_seconds() > 60:
            return state
        nonce = str(time.time_ns())
        signature = base64.b64encode(self.key().sign(nonce.encode())).decode()
        response = await client.post(
            f"{self.endpoint}/xnobrain/api/control/v1/runner/token",
            json={"refresh_token": state["refresh_token"], "nonce": nonce, "signature": signature},
        )
        if response.status_code in {401, 403}:
            raise DeviceRevoked
        response.raise_for_status()
        value = response.json()["data"]
        state["access_token"], state["expires_at"] = value["access_token"], value["expires_at"]
        self.store.save_state(state)
        return state

    async def send_outbox(self, client, state):
        for item in self.store.outbox():
            response = await client.post(
                item["url"], headers=self.headers(state), json=item["body"]
            )
            if response.status_code < 300:
                self.store.complete(item["idempotency_key"])

    async def renew(self, client, state, cmd, stop, *, progress=None):
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=10)
                continue
            except asyncio.TimeoutError:
                pass
            await self.renew_command(client, state, cmd, progress() if progress else "running")

    async def renew_command(self, client, state, cmd, progress):
        response = await client.post(
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/commands/{cmd['command_id']}/lease",
            headers=self.headers(state),
            json={
                "lease_id": cmd["lease_id"],
                "extend_seconds": 30,
                "progress_state": progress,
            },
        )
        if response.status_code in {401, 403, 404, 409, 410}:
            raise asyncio.CancelledError
        response.raise_for_status()

    async def import_inputs(self, client, state, cmd, agent_id, *, workspace=None):
        response = await client.get(
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/commands/{cmd['command_id']}/artifacts",
            headers=self.headers(state),
        )
        response.raise_for_status()
        imported = []
        for item in response.json().get("data", {}).get("items", []):
            destination = f"organization-runs/{cmd['run_id']}/inputs/{item['name']}"
            result = await artifact_io(
                import_command_artifact,
                self.platform,
                agent_id,
                item,
                destination,
                cmd["run_id"],
                workspace=workspace,
            )
            imported.append(
                {
                    "artifact_id": item["artifact_id"],
                    "version_id": item["version_id"],
                    "path": result["path"],
                }
            )
        return imported

    async def room_workspace_request(
        self, client, state, cmd, suffix, body, *, idempotency_key=None
    ):
        url = (
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}"
            f"/runner/commands/{cmd['command_id']}"
        )
        headers = {**self.headers(state), LEASE_HEADER: cmd["lease_id"]}
        if suffix.startswith("/workspace/"):
            body = {**body, "lease_id": cmd["lease_id"]}
        elif suffix == "/output-uploads" and body.get("workspace_path"):
            body = {**body, "agent_id": cmd["registration_id"]}
        return await request_room_workspace(
            client, url, headers, suffix, body, idempotency_key=idempotency_key
        )

    async def publish_outputs(self, client, state, cmd, agent_id, *, workspace=None):
        base = (
            workspace
            if workspace is not None
            else self.platform.agents.workspace_dir(agent_id).resolve()
        )
        root = (base / "organization-runs" / cmd["run_id"] / "outputs").resolve()
        artifacts = []
        if not root.is_dir():
            return artifacts
        url = (
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}"
            f"/runner/commands/{cmd['command_id']}/output-uploads"
        )

        for source in sorted(root.rglob("*")):
            if source.is_symlink() or not source.is_file():
                continue
            relative = source.relative_to(base).as_posix().encode()
            key = f"{cmd['idempotency_key']}:{hashlib.sha256(relative).hexdigest()}"

            async def authorize(body, key=key):
                if cmd.get("room_workspace") is True:
                    return await self.room_workspace_request(
                        client, state, cmd, "/output-uploads", body, idempotency_key=key
                    )
                response = await client.post(
                    url, headers={**self.headers(state), "Idempotency-Key": key}, json=body
                )
                response.raise_for_status()
                return response.json()["data"]

            async def complete(upload_id, body, key=key):
                if cmd.get("room_workspace") is True:
                    return await self.room_workspace_request(
                        client,
                        state,
                        cmd,
                        f"/output-uploads/{upload_id}/complete",
                        body,
                        idempotency_key=f"{key}:complete",
                    )
                response = await client.post(
                    f"{url}/{upload_id}/complete", headers=self.headers(state), json=body
                )
                response.raise_for_status()
                return response.json()["data"]

            artifacts.append(
                await upload_command_artifact(
                    self.platform, agent_id, source, authorize, complete, workspace=workspace
                )
            )
        return artifacts

    @workspace_activity(lambda self: self.platform.repository.data_dir, independent=True)
    async def command(self, client, state, cmd):
        if self.dispatch_paused:
            return
        digest_command = dict(cmd)
        if "router_token" in (cmd.get("funding") or {}):
            digest_command["funding"] = {
                key: value for key, value in cmd["funding"].items() if key != "router_token"
            }
        canonical = json.dumps(digest_command, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(canonical).hexdigest()
        cid = cmd["command_id"]
        if self.store.seen(cid):
            return
        deadline = datetime.fromisoformat(cmd["deadline"].replace("Z", "+00:00"))
        if deadline <= datetime.now(timezone.utc):
            raise ValueError("expired command")
        if (
            cmd.get("device_id") != state["device_id"]
            or cmd.get("organization_id") != self.organization
        ):
            raise ValueError("wrong command target")
        instruction = str(cmd.get("payload_reference") or "").strip()
        expected = base64.urlsafe_b64decode(str(cmd["payload_digest"]) + "==")
        if not instruction or hashlib.sha256(instruction.encode()).digest() != expected:
            raise ValueError("invalid task payload digest")
        registration = str(cmd["registration_id"])
        mapped = dict(self.store.state().get("registrations") or {})
        agent_id = mapped.get(registration)
        if not agent_id:
            raise ValueError("unknown agent registration")
        self.store.record(cid, digest, "acknowledged")
        response = await client.post(
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/commands/{cid}/ack",
            headers=self.headers(state),
            json={
                "state": "acknowledged",
                "local_sequence": int(time.time_ns()),
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        response.raise_for_status()
        try:
            await self.execute_acknowledged(
                client, state, cmd, digest, agent_id, instruction, deadline
            )
        except Exception:
            # Control never re-leases an acknowledged command. Report it failed
            # so the run, and any team waiting on it, ends instead of waiting
            # for the deadline.
            self.refuse(cmd, digest, "runtime_execution_failed")
            raise

    async def execute_acknowledged(
        self, client, state, cmd, digest, agent_id, instruction, deadline
    ):
        """Import inputs, run the agent and enqueue the command result."""
        context_id = str(cmd.get("work_context_id") or "").strip()
        sponsor_grant_id = str(cmd.get("sponsor_grant_id") or "").strip()
        if not context_id:
            raise ValueError("organization command has no work context")
        funding = dict(cmd.get("funding") or {})
        room_isolated = cmd.get("room_isolated") is True
        if "room_isolated" in cmd and type(cmd["room_isolated"]) is not bool:
            raise ValueError("invalid room isolation marker")
        if "room_workspace" in cmd and (
            type(cmd["room_workspace"]) is not bool or cmd["room_workspace"] and not room_isolated
        ):
            self.refuse(cmd, digest, "room_isolation_unavailable")
            return
        if room_isolated and not room_isolation_available():
            self.refuse(cmd, digest, "room_isolation_unavailable")
            return
        if room_isolated and (
            cmd.get("work_owner_kind") != "organization"
            or cmd.get("work_payer_organization_id") != self.organization
            or funding.get("mode") != organization_funding.ORGANIZATION
            or (
                not str(funding.get("router_token") or "").startswith("xno-org-run.")
                and not (
                    funding.get("workspace") is True
                    and organization_funding.owns_organization_context(self.organization)
                )
            )
        ):
            self.refuse(cmd, digest, "room_agent_not_runnable")
            return
        if room_isolated or funding.get("router_token"):
            from ..integrations.accounting_context import accounting_enabled

            if not accounting_enabled():
                raise ValueError("organization inference requires router accounting")
        mode = str(funding.get("mode") or "")
        model = str(funding.get("model") or "")
        if mode == organization_funding.ORGANIZATION:
            payer_kind, sponsor_grant_id = "organization", ""
            if not funding.get("workspace") and self.platform.agents.pinned_auxiliary_models(
                agent_id
            ):
                self.refuse(cmd, digest, "organization_auxiliary_model_configured")
                return
        elif mode == organization_funding.OWNER:
            if model and model not in (funding.get("allowed_models") or []):
                self.refuse(cmd, digest, "stage_model_not_allowed")
                return
            payer_kind = "organization_sponsor" if sponsor_grant_id else "personal"
        else:
            raise ValueError("organization command has no funding")
        personal = cmd.get("work_owner_kind") == "personal"
        owner_kind = "personal" if personal else "organization"
        ownership = {
            "schema_version": 1,
            "id": context_id,
            "owner_kind": owner_kind,
            "organization_id": None if personal else self.organization,
            "payer_kind": payer_kind,
            "sponsor_grant_id": sponsor_grant_id or None,
            "membership_revision_at_create": cmd.get("membership_revision"),
            "policy_revision_at_create": cmd.get("policy_revision"),
            "state": "active",
        }
        if personal and payer_kind == "organization":
            if cmd.get("work_payer_organization_id") != self.organization:
                raise ValueError("personal command has no bound organization payer")
            ownership["payer_organization_id"] = self.organization
        sandbox = (
            TemporaryDirectory(prefix="xnobrain-room-worker-") if room_isolated else nullcontext()
        )
        with sandbox as directory:
            await self._run_command(
                client,
                state,
                cmd,
                digest,
                agent_id,
                instruction,
                deadline,
                funding,
                ownership,
                workspace=Path(directory).resolve() if directory else None,
            )

    async def _run_command(
        self,
        client,
        state,
        cmd,
        digest,
        agent_id,
        instruction,
        deadline,
        funding,
        ownership,
        *,
        workspace,
    ):
        cid = cmd["command_id"]
        personal = ownership["owner_kind"] == "personal"
        room_isolated = workspace is not None
        file_scope = {"workspace": workspace} if room_isolated else {}
        if not personal:
            inputs = await self.import_inputs(client, state, cmd, agent_id, **file_scope)
            instruction += (
                f"\n\nWrite organization deliverables only under organization-runs/{cmd['run_id']}/outputs/. "
                "Files there will be published after completion."
                + (
                    "\n\nApproved organization inputs:\n"
                    + "\n".join("- " + row["path"] for row in inputs)
                    if inputs
                    else ""
                )
            )
        room_options = {"room_isolated": True} if room_isolated else {}
        conversation = self.platform.create_conversation(
            agent_id,
            {
                "title": f"{'Personal delegated' if personal else 'Organization'} run {str(cmd['run_id'])[-8:]}",
                "ownership_context": ownership,
            },
            TrustedRequestContext(
                subject=str(cmd.get("subject_user_id") or "organization-runner"),
                organization_id="" if personal else self.organization,
                ownership_context=ownership,
            ),
            **room_options,
        )
        organization_funding.register(
            conversation["id"],
            str(funding["mode"]),
            str(funding.get("model") or ""),
            workspace=funding.get("workspace") is True,
            router_token=str(funding.get("router_token") or ""),
        )
        body = self.execution_body(cmd, instruction, deadline)
        execution_options = {}
        file_tools = None
        if room_isolated:
            body.update(
                _room_isolated=True,
                _room_file_root=f"organization-runs/{cmd['run_id']}",
                _room_file_workspace=str(workspace),
                skills=[],
            )
            if cmd.get("room_workspace") is True and "file" in body["toolsets"]:

                async def request(suffix, payload, *, idempotency_key=None):
                    return await self.room_workspace_request(
                        client, state, cmd, suffix, payload, idempotency_key=idempotency_key
                    )

                file_tools = OrganizationRoomWorkspace(
                    self.platform,
                    agent_id,
                    cmd["run_id"],
                    request,
                    f"{self.organization}/{cmd['run_id']}/{cid}:{agent_id}",
                )
                body["_room_workspace_operation"] = file_tools
                body["input"] += WORKSPACE_TOOL_INSTRUCTIONS
            execution_options["room_authorize"] = lambda: self.renew_command(
                client, state, cmd, "acknowledged"
            )
        if funding.get("model"):
            # Both funding modes honor an authorized stage pin.
            body["model"] = str(funding["model"])
        self.platform.runtime_updates.register_organization_command(cid)
        try:
            run = await self.platform.start_conversation_run(
                agent_id, conversation["id"], body, **execution_options
            )
        except (asyncio.CancelledError, Exception):
            organization_funding.release(conversation["id"])
            await self.platform.runtime_updates.release_organization_command(cid)
            raise
        self.active_commands[cid] = (agent_id, conversation["id"], run["id"])
        done = asyncio.Event()
        running = False
        renew_options = (
            {"progress": lambda: "running" if running else "acknowledged"} if room_isolated else {}
        )
        renew = asyncio.create_task(self.renew(client, state, cmd, done, **renew_options))
        try:
            while True:
                current = self.platform.conversation_runs.get_run(
                    agent_id, conversation["id"], run["id"]
                )
                if current["status"] in TERMINAL:
                    break
                if renew.done():
                    await renew
                if room_isolated and current["status"] == "running" and not running:
                    await self.renew_command(client, state, cmd, "running")
                    running = True
                await asyncio.sleep(0.1 if room_isolated else 0.25)
        except (asyncio.CancelledError, httpx.HTTPError):
            try:
                await self.platform.stop_run(agent_id, conversation["id"], run["id"])
            except ServiceError as error:
                if error.code != "run_already_finished":
                    raise
            raise
        finally:
            done.set()
            renew.cancel()
            organization_funding.release(conversation["id"])
            self.active_commands.pop(cid, None)
            await self.platform.runtime_updates.release_organization_command(cid)
            try:
                await renew
            except asyncio.CancelledError:
                pass
        completed = current["status"] == "completed"
        summary = {
            "conversation_id": conversation["id"],
            # The Router records this run ID; Control needs it to attribute costs.
            "runtime_run_id": run["id"],
            "output": str(current.get("output") or "")[:4000],
        }
        if personal or room_isolated:
            summary.pop("conversation_id", None)
            summary.pop("runtime_run_id", None)
        artifacts = list(file_tools.artifacts.values()) if file_tools else []
        code = ""
        if completed and not personal:
            try:
                artifacts.extend(
                    await self.publish_outputs(client, state, cmd, agent_id, **file_scope)
                )
            except (ServiceError, httpx.HTTPError, ValueError, KeyError) as error:
                code = str(getattr(error, "code", "") or "output_publish_failed")
                summary["output_publish_error"] = code
                if room_isolated:
                    completed = False
                logger.warning(
                    "organization outputs not published",
                    extra={"command_id": cid, "error": code},
                )
        result = {
            "state": (
                "completed"
                if completed
                else "cancelled"
                if room_isolated and current["status"] == "cancelled"
                else "failed"
            ),
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "safe_summary": summary,
            "usage": dict(current.get("usage") or {}),
            "artifacts": artifacts,
            "error_code": "" if completed else code or "runtime_execution_failed",
            "result_digest": hashlib.sha256(
                (cid + digest + str(current.get("output") or "")).encode()
            ).hexdigest(),
        }
        self.store.enqueue(
            {
                "idempotency_key": cmd["idempotency_key"],
                "url": f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/commands/{cid}/result",
                "body": result,
            }
        )
        self.store.record(cid, digest, "completed")

    def refuse(self, cmd, digest: str, error_code: str) -> None:
        """Report a command as failed before it starts."""
        cid = str(cmd["command_id"])
        self.store.enqueue(
            {
                "idempotency_key": cmd["idempotency_key"],
                "url": f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/commands/{cid}/result",
                "body": {
                    "state": "failed",
                    "occurred_at": datetime.now(timezone.utc).isoformat(),
                    "safe_summary": {},
                    "usage": {},
                    "artifacts": [],
                    "error_code": error_code,
                    "result_digest": hashlib.sha256(
                        (cid + digest + error_code).encode()
                    ).hexdigest(),
                },
            }
        )
        self.store.record(cid, digest, "completed")

    @workspace_activity(lambda self: self.platform.repository.data_dir)
    async def tick(self, client):
        state = self.store.state()
        if state.get("status") == "revoked":
            raise DeviceRevoked
        if not state.get("access_token"):
            token = state.get("enrollment_token")
            if not token:
                raise EnrollmentRejected
            state = await self.enroll(client, token)
        state = await self.refresh_if_needed(client, state)
        await self.send_outbox(client, state)
        agents = self.connector.inventory()
        digest = hashlib.sha256(json.dumps(agents, sort_keys=True).encode()).hexdigest()
        if digest != state.get("inventory_digest"):
            state["inventory_revision"] = int(state.get("inventory_revision") or 0) + 1
            state["inventory_digest"] = digest
        response = await client.put(
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/agent-registrations",
            headers=self.headers(state),
            json={"inventory_revision": state["inventory_revision"], "agents": agents},
        )
        response.raise_for_status()
        state["registrations"] = {
            r["registration_id"]: r["agent_public_id"]
            for r in response.json().get("data", {}).get("registrations", [])
        }
        state["heartbeat_sequence"] = int(state.get("heartbeat_sequence") or 0) + 1
        response = await client.post(
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/heartbeat",
            headers=self.headers(state),
            json={
                "sequence": state["heartbeat_sequence"],
                "inventory_revision": state["inventory_revision"],
                "availability": "online",
                "runtime_version": os.getenv("XNOBRAIN_VERSION", "dev"),
            },
        )
        response.raise_for_status()
        state.update(
            {
                "status": "connected",
                "error_code": None,
                "last_heartbeat_at": _now(),
                "updated_at": _now(),
            }
        )
        self.store.save_state(state)
        response = await client.post(
            f"{self.endpoint}/xnobrain/api/control/v1/organizations/{self.organization}/runner/commands:poll",
            headers=self.headers(state),
            json=runner_poll_request(),
        )
        response.raise_for_status()
        for cmd in response.json().get("data", {}).get("commands", []):
            self.dispatch(client, state, cmd)
