"""Run native Team stages locally and registered stages through Control runners."""

import asyncio
import hashlib
import hmac
import mimetypes
import os
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from ..defaults import BRAIN_AGENT_ID
from ..integrations.accounting_context import organization_inference
from ..integrations.organization_team_executions import (
    OrganizationTeamExecutionClient,
    room_source_unavailable,
    stage_binding,
)
from ..integrations.team_room_isolation import available as room_isolation_available
from ..models.organization_team_executions import OrganizationTeamExecutionStart
from ..models.team_rooms import RoomArtifactRef
from ..repositories import StoreError
from ..repositories.organization_team_executions import OrganizationTeamExecutionRepository
from .base import ServiceError, iso
from .errors import EXPECTED_ERRORS
from .organization_artifacts import artifact_io, import_command_artifact, upload_command_artifact
from .organization_room_workspace import WORKSPACE_TOOL_INSTRUCTIONS, OrganizationRoomWorkspace
from .team_room_context import is_revision, room_prompt
from .team_room_execution import room_agent_chat
from .team_runs import MAX_ACTIVE_TEAM_RUNS, TERMINAL_STATUSES, TeamRunService
from .teams import TeamsServiceMixin, enabled_team_agent_ids


class _ExecutionAdmission:
    """Use the workspace queue while keeping organization records isolated."""

    def __init__(self, capacity, repository, organization_id):
        self.capacity = capacity
        self.store = capacity.store
        self.repository = repository
        self.organization_id = organization_id

    def enqueue_team(self, record, team, workflow, *, execution_context=None):
        return self.capacity.enqueue_team(
            record,
            team,
            workflow,
            repository=self.repository,
            execution_context=execution_context,
            organization_id=self.organization_id,
        )


class _ExecutionPlatform(TeamsServiceMixin):
    distributed_workers = True

    def __init__(self, platform, repository, organization_id):
        self.repository = repository
        self.native_platform = platform
        self.organization_id = organization_id
        self.runtime_updates = platform.runtime_updates
        self.agents = platform.agents
        capacity = getattr(platform, "run_admission", None)
        self.run_admission = (
            _ExecutionAdmission(capacity, repository, organization_id) if capacity else None
        )

    def _enabled_team_skills(self, agent_id):
        if agent_id == BRAIN_AGENT_ID:
            return super()._enabled_team_skills(agent_id)
        return []


class _ExecutionAgents:
    def __init__(self, local, client, members):
        self.local = local
        self.client = client
        self.members = members
        self.coordinator_tokens = {}
        self.native_default_model = None
        self.require_native_funding = False

    def list_skills(self, agent_id):
        return self.local.list_skills(agent_id) if agent_id == BRAIN_AGENT_ID else {}

    def native_token(self, model):
        token = self.coordinator_tokens.get(model or self.native_default_model)
        if not isinstance(token, str) or not token.startswith("xno-org-run."):
            raise ServiceError("Organization inference authority unavailable", status=503)
        return token

    async def chat(self, agent_id, request):
        if agent_id == BRAIN_AGENT_ID:
            request = {
                key: value
                for key, value in request.items()
                if key not in {"_room_stage", "_room_step_id"}
            }
            if self.require_native_funding or self.coordinator_tokens:
                request["model"] = request.get("model") or self.native_default_model
                token = self.native_token(request["model"])
                with organization_inference(token):
                    return await self.local.chat(agent_id, request)
            return await self.local.chat(agent_id, request)
        if agent_id not in self.members:
            raise ServiceError("worker outside organization team", status=403)
        return await self.client.chat(agent_id, request)


def _direct_policy(team, agent_id):
    if agent_id == team["orchestrator_id"]:
        return team.get("coordinator_model"), team.get("coordinator_allowed_tools") or []
    for member in team["members"]:
        if member["agent_id"] == agent_id and member.get("enabled", True):
            return None, member.get("allowed_tools") or []
    return team.get("synthesis_model"), team.get("synthesis_allowed_tools") or []


class _ExecutionRun(TeamRunService):
    def __init__(self, repository, agents, platform, run_id, analytics):
        super().__init__(repository, agents, platform, analytics)
        self.run_id = run_id
        self.room = None

    def _build_workflow(self, team, body):
        if self.room and self.room["mode"] == "direct":
            return []
        return super()._build_workflow(team, body)

    def _room_turn(self, record):
        return self.room

    async def _execute_workflow(self, record, team, workflow):
        if not self.room or self.room["mode"] == "team":
            return await super()._execute_workflow(record, team, workflow)
        agent_id = self.room["target_agent_id"]
        model, tools = _direct_policy(team, agent_id)
        reply = await self._chat_stage(
            record,
            self.room,
            agent_id,
            {"_room_stage": "direct", "model": model, "toolsets": tools},
        )
        text = str(reply.get("response") or "")
        artifact = reply.get("artifact_ref")
        if not text.strip() and not artifact:
            raise ServiceError(
                "Room agent did not return a result", status=502, code="worker_failed"
            )
        record["room_reply"] = {"agent_id": agent_id, "text": self._cap(text)}
        if artifact:
            record["room_reply"]["artifact_ref"] = artifact
        return text

    async def _room_chat(self, record, turn, agent_id, request, on_started):
        task = turn["input"].get("task") or ""
        turn_attachments = list(turn.get("attachments") or [])
        context = room_prompt(
            task,
            turn["messages"],
            turn["pinned_message_ids"],
            turn.get("reply_to_message_id"),
            turn.get("artifact_ref"),
            attachments=turn_attachments,
        )
        stage_prompt = request.get("message")
        if stage_prompt:
            remaining = max(0, min(55_000, 99_000 - len(context.encode("utf-8"))))
            context += "\n\nAssigned stage:\n" + stage_prompt.encode("utf-8")[:remaining].decode(
                "utf-8", errors="ignore"
            )
        request = {**request, "message": context, "skills": []}
        if agent_id != BRAIN_AGENT_ID:
            if agent_id not in self.agents.members:
                raise ServiceError(
                    "Room agent is outside the team", status=403, code="room_agent_not_runnable"
                )
            return await self.agents.client.chat(
                agent_id, request, room_isolated=True, on_started=on_started
            )
        request["model"] = request.get("model") or self.agents.native_default_model
        token = self.agents.native_token(request["model"])
        binding = stage_binding(request)
        stage = binding["stage"]
        artifact_stage = stage in {"direct", "step", "synthesis"}
        source = turn.get("artifact_ref") if artifact_stage else None
        if not source and artifact_stage and turn.get("reply_to_message_id"):
            source = next(
                row.get("artifact_ref")
                for row in turn["messages"]
                if row["id"] == turn["reply_to_message_id"]
            )
        authorize = partial(self.agents.client.authorize, agent_id, **binding)
        shared_workspace = turn.get("workspace") is True
        may_use_files = (artifact_stage or shared_workspace) and "file" in (
            request.get("toolsets") or []
        )
        if not may_use_files and not turn_attachments:
            if source and (stage == "direct" or (stage == "synthesis" and is_revision(task))):
                raise room_source_unavailable()
            return await self._local_room_agent(agent_id, request, on_started, authorize, token)
        if source and not source.get("version"):
            raise room_source_unavailable()
        if source:
            authorize = partial(authorize, input_artifact=source)
        with TemporaryDirectory(prefix="xnobrain-team-room-") as directory:
            workspace = Path(directory).resolve()
            scope = f"organization-runs/{record['id']}"
            outputs = workspace / scope / "outputs"
            outputs.mkdir(parents=True)
            message = request["message"]
            file_tools = None
            attachment_scope = {}
            if turn_attachments:
                attachments_dir = workspace / scope / "attachments"
                attachments_dir.mkdir(parents=True, exist_ok=True)
                allowed_paths = []
                for item in turn_attachments:
                    raw = await self.agents.client.download_attachment(item["id"])
                    expected_sha = str(item.get("sha256") or "").strip().lower()
                    if expected_sha and hashlib.sha256(raw).hexdigest() != expected_sha:
                        raise ServiceError(
                            "Conversation attachment checksum mismatch",
                            status=422,
                            code="file_checksum_mismatch",
                        )
                    att_dir = attachments_dir / item["id"]
                    att_dir.mkdir(parents=True, exist_ok=True)
                    dest = att_dir / Path(item["name"]).name
                    dest.write_bytes(raw)
                    allowed_paths.append(f"{item['id']}/{dest.name}")
                attachment_scope = {
                    "attachments_root": f"{scope}/attachments",
                    "attachments_workspace": workspace,
                    "allowed_attachment_paths": allowed_paths,
                }
            if shared_workspace and may_use_files:
                client = self.agents.client
                label = f"step:{binding['step_id']}" if stage == "step" else stage

                async def workspace_request(suffix, body, *, idempotency_key=None):
                    return await client.workspace_request(
                        suffix, {**body, **binding}, idempotency_key=idempotency_key
                    )

                file_tools = OrganizationRoomWorkspace(
                    self.platform.native_platform,
                    agent_id,
                    record["id"],
                    workspace_request,
                    f"{client.execution_scope}\n{label}:{agent_id}",
                    native=True,
                )
                message += WORKSPACE_TOOL_INSTRUCTIONS
            if source and may_use_files:
                item = await authorize()
                try:
                    imported = await artifact_io(
                        import_command_artifact,
                        self.platform.native_platform,
                        agent_id,
                        item,
                        f"{scope}/inputs/{item['name']}",
                        record["id"],
                        workspace=workspace,
                    )
                except (*EXPECTED_ERRORS, OSError, ValueError, KeyError) as error:
                    if getattr(error, "code", None) == "file_checksum_mismatch":
                        raise error from None
                    raise room_source_unavailable() from None
                message += f"\n\nApproved room input (read-only): {imported['path']}"
            if artifact_stage and may_use_files and (source or not shared_workspace):
                message += (
                    "\n\nIf the current request requires a new or revised file, write one UTF-8 "
                    f"deliverable under {scope}/outputs/. A written deliverable is published after "
                    "the stage completes. Keep the source file intact."
                )
            file_kwargs = (
                {
                    "file_root": scope,
                    "file_workspace": workspace,
                    "file_operation": file_tools,
                }
                if may_use_files
                else {}
            )
            result = await self._local_room_agent(
                agent_id,
                {**request, "message": message},
                on_started,
                authorize,
                token,
                **file_kwargs,
                **attachment_scope,
            )
            if not artifact_stage or not may_use_files:
                return result
            reply = {
                "agent_id": agent_id,
                "stage": stage,
                "text": self._cap(str(result["response"] or "")),
            }
            if stage == "step":
                reply["step_id"] = binding["step_id"]
            artifact = await self._publish_room_output(record, workspace, outputs, reply)
            if not artifact and not source and file_tools and file_tools.artifacts:
                published = next(reversed(file_tools.artifacts.values()))
                artifact = {"id": published["artifact_id"], "version": published["version_id"]}
            if artifact:
                result["artifact_ref"] = artifact
            elif source and stage != "step" and is_revision(task):
                raise ServiceError("Room agent did not write a revised file", code="output_missing")
            return result

    async def _local_room_agent(self, agent_id, request, on_started, authorize, token, **files):
        native = await room_agent_chat(
            self.platform.native_platform,
            agent_id,
            request,
            on_started=on_started,
            authorize=authorize,
            organization_id=self.platform.organization_id,
            organization_token=token,
            **files,
        )
        if native["status"] != "completed":
            error = str(native.get("error") or "")
            if error not in {
                "organization_execution_revoked",
                "organization_execution_unavailable",
                "room_agent_not_runnable",
                "room_artifact_unavailable",
                "room_budget_exhausted",
                "room_funding_unavailable",
            }:
                error = "room_execution_failed"
            raise ServiceError("Room agent could not run", status=502, code=error)
        return {"response": native["output"]}

    async def _publish_room_output(self, record, workspace, outputs, reply):
        candidates = [
            entry for entry in outputs.iterdir() if not entry.is_symlink() and entry.is_file()
        ]
        if not candidates:
            return None
        if len(candidates) != 1:
            raise ServiceError(
                "Room agent must write one deliverable", code="output_publish_failed"
            )
        source = candidates[0]
        client = self.agents.client
        stage = reply["stage"]
        label = f"step:{reply['step_id']}" if stage == "step" else stage
        key = client.output_key(f"{label}:{source.name}")
        binding = {"stage": stage}
        if stage == "step":
            binding["step_id"] = reply["step_id"]

        async def authorize(body):
            marker = {
                **reply,
                "create_key": f"{key}:create",
                **{field: body[field] for field in ("sha256", "name", "size_bytes")},
            }
            if record.get("pending_room_output") != marker:
                record["pending_room_output"] = marker
                await TeamRunService._persist(self, record)
            if record["status"] in TERMINAL_STATUSES:
                raise asyncio.CancelledError
            return await client.authorize_output({**body, **binding}, key)

        async def complete(upload_id, body):
            return await client.complete_output(upload_id, {**body, **binding}, key)

        try:
            published = await upload_command_artifact(
                self.platform.native_platform,
                reply["agent_id"],
                source,
                authorize,
                complete,
                workspace=workspace,
                media_type=mimetypes.guess_type(source.name)[0] or "text/plain",
            )
            if published.get("purpose") != "output" or not published.get("version_id"):
                raise ValueError("invalid room publication receipt")
            return RoomArtifactRef.model_validate(
                {"id": published["artifact_id"], "version": published["version_id"]}
            ).model_dump(exclude_none=True)
        except ServiceError:
            raise
        except (*EXPECTED_ERRORS, OSError, ValueError, KeyError, AttributeError) as error:
            raise ServiceError(
                "Room output could not be published", code="output_publish_failed"
            ) from error

    def _new_record(self, team, body, workflow, *, mode):
        record = super()._new_record(team, body, workflow, mode=mode)
        record["id"] = self.run_id
        if self.room:
            record["active_agent_ids"] = []
            if self.room["mode"] == "team":
                record["synthesis_agent_id"] = team["synthesis_agent_id"]
        return record

    async def _require_execution_budgets(self, team, workflow):
        if self.room and self.room["mode"] == "direct":
            agent_id = self.room["target_agent_id"]
            model, _ = _direct_policy(team, agent_id)
            stages = [(agent_id, model)]
        else:
            stages = [
                (team["orchestrator_id"], team.get("coordinator_model")),
                (team["synthesis_agent_id"], team.get("synthesis_model")),
                *((step["agent_id"], step.get("model")) for step in workflow),
            ]
        native_models = {model for agent, model in stages if agent == BRAIN_AGENT_ID}
        if native_models and self.agents.require_native_funding:
            try:
                for model in native_models:
                    self.agents.native_token(model)
            except ServiceError as error:
                code = (
                    "room_funding_unavailable" if self.room else "organization_funding_unavailable"
                )
                raise ServiceError(str(error), status=503, code=code) from error
        elif native_models and self.analytics is not None:
            await self.analytics.require_execution_budget(BRAIN_AGENT_ID)

    async def _persist(self, record):
        marker = record.get("pending_room_output")
        if (
            marker
            and record.get("error") != "interrupted_by_restart"
            and (
                record["status"] in TERMINAL_STATUSES
                or (
                    marker["stage"] == "step"
                    and any(
                        step["id"] == marker["step_id"]
                        and step["status"] == "completed"
                        and step.get("artifact_ref")
                        for step in record["steps"]
                    )
                )
            )
        ):
            record.pop("pending_room_output")
        await super()._persist(record)
        if record.get("error") == "interrupted_by_restart" and record.get("pending_room_output"):
            # Reconciliation needs the private marker before settling the room turn.
            return
        # Local execution state remains durable during a Control outage; GET
        # reconciles it. Remote dispatch itself fails closed without Control.
        try:
            await self.agents.client.record(execution_snapshot(record))
        except ServiceError as error:
            if error.code == "organization_execution_revoked":
                raise asyncio.CancelledError from error


def execution_snapshot(record, *, reconcile=False):
    if reconcile and record.get("error") == "interrupted_by_restart":
        return record
    return {key: value for key, value in record.items() if key != "pending_room_output"}


class OrganizationTeamExecutions:
    def _repository(self, organization_id):
        return OrganizationTeamExecutionRepository(self.platform.repository, organization_id)

    def _execution_platform(self, repo, organization_id):
        return _ExecutionPlatform(self.platform, repo, organization_id)

    def _prepare_team(self, team):
        if any(member.get("external_agent") for member in team["members"]):
            raise ServiceError("invalid organization team member", status=400)
        team["synthesis_agent_id"] = team.get("synthesis_agent_id") or team["orchestrator_id"]
        members = {member["agent_id"]: member.get("enabled", True) for member in team["members"]}
        members.setdefault(BRAIN_AGENT_ID, True)
        eligible = {agent_id for agent_id, enabled in members.items() if enabled}
        if not {team["orchestrator_id"], team["synthesis_agent_id"]} <= eligible:
            raise ServiceError("organization team role requires an enabled member", status=400)

    def _client(self, endpoint, organization_id, run_id, capability):
        return OrganizationTeamExecutionClient(endpoint, organization_id, run_id, capability)

    def _agents(self, client, team):
        return _ExecutionAgents(
            self.platform.agents,
            client,
            {member["agent_id"] for member in team["members"] if member.get("enabled", True)},
        )

    def _engine(self, repo, agents, platform, run_id):
        return _ExecutionRun(repo, agents, platform, run_id, self.platform.analytics)

    def __init__(self, platform):
        self.platform = platform
        self.executions = {}
        self.lock = asyncio.Lock()

    async def handle(self, request, body):
        secret = os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
        raw = await request.body()
        message = "\n".join((request.method, request.url.path, hashlib.sha256(raw).hexdigest()))
        expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
        supplied = request.headers.get("x-xnobrain-team-signature", "")
        if not secret or not hmac.compare_digest(expected, supplied):
            raise ServiceError("private execution authorization required", status=403)
        params = request.path_params
        repo = self._repository(params["organization_id"])
        team_id = repo._id(params["team_id"])
        run_id = repo._id(params["run_id"])
        key = (params["organization_id"], team_id, run_id)
        if request.method == "POST":
            async with self.lock:
                return execution_snapshot(await self._start(key, repo, body))
        if "session_id" in params:
            session_id = repo._id(params["session_id"], "session id")
            reader = TeamRunService(
                repo,
                self.platform.agents,
                self._execution_platform(repo, params["organization_id"]),
            )
            return await reader.get_run_session(team_id, run_id, session_id)
        engine = self.executions.get(key)
        if engine is None:
            engine = TeamRunService(
                repo,
                self.platform.agents,
                self._execution_platform(repo, params["organization_id"]),
            )
        if request.method == "DELETE":
            return execution_snapshot(await engine.cancel_run(team_id, run_id))
        return execution_snapshot(engine.get_run(team_id, run_id), reconcile=True)

    async def _start(self, key, repo, body):
        organization_id, team_id, run_id = key
        room = body.get("room")
        if room is not None:
            if not room_isolation_available():
                raise ServiceError(
                    "Room isolation is unavailable", status=503, code="room_isolation_unavailable"
                )
            body = OrganizationTeamExecutionStart.model_validate(body).model_dump(
                exclude_unset=True, exclude_none=True
            )
            room = body["room"]
        run_input = room["input"] if room else body["input"]
        if key in self.executions:
            return self.executions[key].get_run(team_id, run_id)
        try:
            previous = repo.get_team_run(team_id, run_id)
        except StoreError as error:
            if error.status != 404:
                raise
        else:
            engine = TeamRunService(
                repo,
                self.platform.agents,
                self._execution_platform(repo, organization_id),
            )
            return engine._heal_if_stale(previous)
        active = sum(bool(engine._active) for engine in self.executions.values())
        if active + len(self.platform.team_runs._active) >= MAX_ACTIVE_TEAM_RUNS:
            raise ServiceError("too many active team runs", status=409)
        team = {**body["team"], "id": team_id}
        team.setdefault("members", [])
        self._prepare_team(team)
        if (
            room
            and room["mode"] == "direct"
            and room["target_agent_id"] not in enabled_team_agent_ids(team)
        ):
            raise ServiceError(
                "Room agent is outside the team", status=403, code="room_agent_not_runnable"
            )
        repo.put_team(team)
        endpoint = os.getenv("RUNTIME_CONTROL_URL", "")
        if not endpoint:
            raise ServiceError("Control is unavailable", status=503)
        client = self._client(endpoint, organization_id, run_id, body["capability"])
        agents = self._agents(client, team)
        if isinstance(agents, _ExecutionAgents):
            agents.coordinator_tokens = body.get("coordinator_tokens") or {}
            agents.native_default_model = body.get("native_default_model")
            if not agents.native_default_model and team["orchestrator_id"] == BRAIN_AGENT_ID:
                agents.native_default_model = team.get("coordinator_model")
            # Older non-Room dispatches could omit tokens for the two native roles.
            legacy_native_roles = (
                team["orchestrator_id"] == team["synthesis_agent_id"] == BRAIN_AGENT_ID
                and BRAIN_AGENT_ID not in agents.members
                and not body.get("native_default_model")
            )
            agents.require_native_funding = bool(
                room or agents.coordinator_tokens or not legacy_native_roles
            )
        engine = self._engine(repo, agents, self._execution_platform(repo, organization_id), run_id)
        if room:
            engine.room = room
        self.executions[key] = engine
        try:
            record = await engine.start_run(team_id, run_input)
        except (ServiceError, StoreError) as error:
            record = {
                "id": run_id,
                "team_id": team_id,
                "status": "failed",
                "error": error.code,
                "revision": 1,
                "mode": "async",
                "task": run_input.get("task", ""),
                "active_agent_ids": [],
                "steps": [],
                "orchestrator_id": team["orchestrator_id"],
                "orchestrator_summary": "",
                "created_at": iso(),
                "updated_at": iso(),
                "ended_at": iso(),
            }
            repo.put_team_run(record)
            self.executions.pop(key, None)
            return record
        entry = engine.registry_entry(run_id)
        if entry is not None and entry.task is not None:
            entry.task.add_done_callback(lambda _task: self.executions.pop(key, None))
        return record

    async def reconcile_admission(self, row):
        organization_id = row["payload"]["organization_id"]
        key = (organization_id, row["conversation"], row["id"])
        engine = self.executions.get(key)
        if engine is None:
            # The callback capability lives only in memory. After a restart,
            # release the durable admission without replaying remote side effects
            # or persisting credentials. Control reconciles the terminal record
            # through the existing signed GET endpoint.
            repo = self._repository(organization_id)
            engine = TeamRunService(
                repo,
                self.platform.agents,
                self._execution_platform(repo, organization_id),
            )
            try:
                record = repo.get_team_run(row["conversation"], row["id"])
            except StoreError as error:
                if error.status != 404:
                    raise
                record = row["payload"]["_record"]
                repo.put_team_run(record)
            if record["status"] in {"pending", "running"}:
                # Another process may still own the executor fence.
                if self.platform.run_admission.store.team_active(row["id"]):
                    return
                await engine._finalize(record, "failed", error="interrupted_by_restart")
        try:
            await self.platform.run_admission._tick_team(row, teams=engine)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            # A revoked callback cancels this run, not the workspace queue loop.
            # Persist locally without invoking the revoked callback again.
            record = engine.repository.get_team_run(row["conversation"], row["id"])
            record["status"] = "cancelled"
            if "active_agent_ids" in record:
                record["active_agent_ids"] = []
            record["error"] = "organization_execution_revoked"
            record["ended_at"] = iso()
            record["completed_at"] = None
            engine._cancel_open_steps(record)
            await TeamRunService._persist(engine, record)
            await self.platform.run_admission._tick_team(row, teams=engine)
        if not self.platform.run_admission.store.contains(row["id"]):
            self.executions.pop(key, None)

    async def shutdown(self):
        await asyncio.gather(*(engine.shutdown() for engine in self.executions.values()))
