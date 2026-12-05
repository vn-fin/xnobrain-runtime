"""Persistent Personal Team Room lifecycle and execution projection."""

import asyncio
import hashlib
import json
import os
import re
import uuid
from contextlib import suppress
from urllib.parse import quote

from xnobrain.defaults import BIG_BROTHER_AGENT_ID
from xnobrain.integrations.run_admission import managed
from xnobrain.integrations.team_room_isolation import available as room_isolation_available
from xnobrain.models.team_rooms import RoomSnapshot, RoomSummary
from xnobrain.repositories.runtime_update_gate import workspace_activity
from xnobrain.repositories.team_rooms import TeamRoomRepository
from xnobrain.runtime_limits import max_parallel_agents

from .base import ServiceError, iso
from .errors import EXPECTED_ERRORS
from .team_room_context import (
    ROOM_RUN_PREFIX,
    asks_for_approvals,
    is_revision,
    needs_workflow,
    revision_candidates,
    room_prompt,
    select_history,
    workspace_path_candidates,
)
from .team_room_execution import room_agent_chat
from .team_runs import TERMINAL_STATUSES
from .teams import enabled_team_agent_ids

# Personal budgets use soft admission with Router spend as the authority.
# Hold the final cent against competing room admissions until it settles.
ROOM_ADMISSION_USD = 0.01
_ROOM_MENTION = re.compile(r"(?<![\w@])@[\w-]+")
_BIG_BROTHER_MENTION = re.compile(r"(?<![\w@])@big(?:[ \t]+|-)?brother(?![\w-])", re.IGNORECASE)


class RoomError(ServiceError):
    def __init__(self, message, *, status, code, **details):
        super().__init__(message, status=status, code=code)
        self.details = {"code": code, **details}


def not_found():
    return RoomError("Team Room is unavailable", status=404, code="room_not_found")


def member_unavailable():
    return RoomError(
        "The selected agent cannot run for this team",
        status=403,
        code="room_agent_not_runnable",
    )


def budget_exhausted():
    return RoomError(
        "Weekly room execution budget reached",
        status=429,
        code="room_budget_exhausted",
    )


class TeamRoomService:
    def __init__(self, platform):
        self.platform = platform
        self.repository = TeamRoomRepository(platform.repository)
        self._admission = asyncio.Lock()
        self._tasks = {}

    @staticmethod
    def authorize(principal):
        context = principal.ownership_context or {}
        workspace_owner_kind = os.environ.get("RUNTIME_WORKSPACE_OWNER_KIND", "").strip()
        workspace_org_id = os.environ.get("RUNTIME_WORKSPACE_ORGANIZATION_ID", "").strip()
        if managed() and not principal.subject:
            raise not_found()
        if workspace_owner_kind == "organization" and workspace_org_id:
            owner_kind = context.get("owner_kind")
            if principal.organization_id != workspace_org_id or (
                owner_kind and owner_kind != "organization"
            ):
                raise not_found()
            return
        if principal.organization_id or context.get("owner_kind", "personal") != "personal":
            raise not_found()

    @staticmethod
    def room_id(team_id):
        return "room_" + team_id

    def _team(self, team_id):
        try:
            return self.platform._get_team_with_room_revision(team_id)
        except EXPECTED_ERRORS as error:
            if error.status in {400, 403, 404}:
                raise not_found() from error
            raise

    def _agents(self):
        return {item["id"]: item for item in self.platform.list_agents()}

    def _summary(self, team, state, agents):
        latest = next(
            (row for row in reversed(state["messages"]) if row["role"] in {"user", "agent"}),
            None,
        )
        members = []
        external = {row["agent_id"] for row in team.get("members", []) if row.get("external_agent")}
        for agent_id in enabled_team_agent_ids(team):
            agent = agents.get(agent_id, {}) if agent_id not in external else {}
            members.append(
                {
                    "agent_id": agent_id,
                    "display_name": agent.get("display_name") or agent.get("name") or agent_id,
                    "avatar_url": agent.get("avatar_url"),
                }
            )
        return {
            "room_id": self.room_id(team["id"]),
            "team_id": team["id"],
            "name": team["name"],
            "members": members,
            "created_at": team.get("created_at") or "1970-01-01T00:00:00Z",
            "last_message": {
                key: latest[key] for key in ("id", "text", "created_at", "has_attachments")
            }
            if latest
            else None,
        }

    def list_rooms(self, principal):
        self.authorize(principal)
        agents = self._agents()
        rooms = []
        for team in self.platform.list_teams():
            rooms.append(self._summary(team, self._recover(team["id"]), agents))
        rooms.sort(key=lambda row: row["team_id"])
        rooms.sort(
            key=lambda row: (
                row["last_message"] is not None,
                (row["last_message"] or row)["created_at"],
            ),
            reverse=True,
        )
        return [RoomSummary.model_validate(room).model_dump() for room in rooms]

    def _read_snapshot(self, team_id, principal):
        self.authorize(principal)
        with self.repository.files._lock:
            team, definition_revision = self._team(team_id)
            state = self._recover(team_id)
        return team, state, definition_revision + state["revision"]

    def snapshot(self, team_id, principal):
        team, state, revision = self._read_snapshot(team_id, principal)
        result = RoomSnapshot.model_validate(
            {
                "room": self._summary(team, state, self._agents()),
                "revision": revision,
                "messages": state["messages"],
                "turns": list(state["turns"].values()),
                "pinned_message_ids": state["pinned_message_ids"],
            }
        ).model_dump(exclude_none=True)
        result["room"].setdefault("last_message", None)
        return result

    def revision(self, team_id, principal):
        _, _, revision = self._read_snapshot(team_id, principal)
        return revision

    def _require_member(self, team, agent_id):
        if not team.get("enabled", True) or agent_id not in enabled_team_agent_ids(team):
            raise member_unavailable()
        member = next(
            (item for item in team.get("members", []) if item["agent_id"] == agent_id),
            {},
        )
        if member.get("external_agent") or not member.get("enabled", True):
            raise member_unavailable()
        try:
            self.platform.agents.describe_agent(agent_id, include_memory=False)
        except EXPECTED_ERRORS as error:
            if error.status not in {400, 403, 404}:
                raise
            raise member_unavailable() from error

    def _target(self, team, body):
        if body.get("mention_agent_id"):
            return body["mention_agent_id"]
        text = body["text"]
        if not _ROOM_MENTION.search(text):
            return team["orchestrator_id"]
        if _BIG_BROTHER_MENTION.search(text):
            return BIG_BROTHER_AGENT_ID
        agents = self._agents()
        names = {}
        for agent_id in enabled_team_agent_ids(team):
            if not agent_id:
                continue
            names[agent_id.casefold()] = agent_id
            display = str((agents.get(agent_id) or {}).get("display_name") or "")
            if display:
                names.setdefault(display.casefold(), agent_id)
        for name in sorted(names, key=len, reverse=True):
            if re.search(rf"(?<![\w@])@{re.escape(name)}(?![\w-])", text, re.IGNORECASE):
                return names[name]
        raise member_unavailable()

    def _source(self, team_id, principal, messages, body):
        message_id = body.get("reply_to_message_id")
        artifact = body.get("artifact_ref")
        source = next((row for row in messages if row["id"] == message_id), None)
        if message_id and source is None:
            raise not_found()
        if artifact:
            rows = [
                row
                for row in messages
                if row["role"] == "agent"
                and (row.get("artifact_ref") or {}).get("id") == artifact["id"]
                and (
                    not artifact.get("version")
                    or row["artifact_ref"].get("version") == artifact["version"]
                )
            ]
            if source:
                source_artifact = source.get("artifact_ref")
                if not source_artifact:
                    raise not_found()
                rows = [row for row in rows if row["artifact_ref"] == source_artifact]
            if not rows:
                raise not_found()
            source = source or rows[-1]
        elif not source and is_revision(body["text"]):
            text = body["text"]
            path = self.platform.team_room_workspace.resolve_file(
                team_id, principal, workspace_path_candidates(text)
            )
            if path is not None:
                return None, path
            candidates = revision_candidates(messages, text)
            if len(candidates) > 1:
                raise RoomError(
                    "Choose the room result you want to revise",
                    status=409,
                    code="room_target_ambiguous",
                    candidates=[
                        {
                            "message_id": row["id"],
                            "text": row["text"][:240],
                            "agent_id": row["agent_id"],
                            "artifact_ref": row["artifact_ref"],
                        }
                        for row in candidates[:20]
                    ],
                )
            if candidates:
                source = candidates[0]
        return source, None

    def _plan(self, team, body):
        mentioned = body.get("mention_agent_id") or _ROOM_MENTION.search(body["text"])
        if not mentioned and asks_for_approvals(body["text"]):
            return "status", None, {}, set()
        target = self._target(team, body)
        members = [row for row in team["members"] if row.get("enabled", True)]
        defined_workflow = list(team.get("workflow") or [])
        prefer_workflow = len(defined_workflow) >= 2
        if (
            mentioned
            or (not prefer_workflow and not needs_workflow(body["text"]))
            or not (members or defined_workflow)
        ):
            self._require_member(team, target)
            return "direct", target, {}, {target}
        input_body = {"task": body["text"]}
        if not defined_workflow:
            steps = []
            for index, member in enumerate(members):
                steps.append(
                    {
                        "id": f"worker-{index + 1}",
                        "agent_id": member["agent_id"],
                        "task": body["text"],
                        "needs": [steps[-1]["id"]] if steps else [],
                    }
                )
            input_body["workflow"] = steps
        workflow = self.platform._build_team_workflow(team, input_body)
        used = {
            team["orchestrator_id"],
            team.get("synthesis_agent_id") or team["orchestrator_id"],
            *(step["agent_id"] for step in workflow),
        }
        for agent_id in used:
            self._require_member(team, agent_id)
        return "team", None, input_body, used

    async def _reserve(self, agent_ids):
        if not agent_ids:
            return
        held = dict.fromkeys(agent_ids, 0)
        active = 0
        for team in self.platform.list_teams():
            for turn in self._recover(team["id"])["turns"].values():
                if turn["status"] in TERMINAL_STATUSES or not turn["reserved_agents"]:
                    continue
                active += 1
                for agent in agent_ids.intersection(turn["reserved_agents"]):
                    held[agent] += 1
        for agent in sorted(agent_ids):
            try:
                budget = await self.platform.analytics.require_execution_budget(agent)
            except EXPECTED_ERRORS as error:
                if error.status == 429:
                    raise budget_exhausted() from error
                raise
            if budget and budget.get("remaining_usd") is not None:
                if budget["remaining_usd"] <= round(held[agent] * ROOM_ADMISSION_USD, 6):
                    raise budget_exhausted()
        if active >= max(2, max_parallel_agents()):
            raise RoomError(
                "Too many room turns are active",
                status=409,
                code="room_capacity_reached",
            )

    @workspace_activity(lambda self: self.repository.files.data_dir)
    async def send(self, team_id, principal, body, header_key=None):
        self.authorize(principal)
        self._team(team_id)
        body = {key: value for key, value in body.items() if value is not None}
        if body.get("artifact_ref"):
            body["artifact_ref"] = {
                key: value for key, value in body["artifact_ref"].items() if value is not None
            }
        client_key = body["client_message_id"]
        if header_key is not None and header_key != client_key:
            raise RoomError(
                "Idempotency-Key must match client_message_id",
                status=409,
                code="room_idempotency_conflict",
            )
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        sender = hashlib.sha256(
            json.dumps([principal.tenant_id, principal.subject or "local"]).encode("utf-8")
        ).hexdigest()
        async with self._admission:
            team, _ = self._team(team_id)
            state = self._recover(team_id)
            for message in state["messages"]:
                if (
                    message.get("sender") != sender
                    or message.get("client_message_id") != client_key
                ):
                    continue
                if message["fingerprint"] != digest:
                    raise RoomError(
                        "The message key already belongs to different input",
                        status=409,
                        code="room_idempotency_conflict",
                    )
                return self.snapshot(team_id, principal)
            source, workspace_path = self._source(team_id, principal, state["messages"], body)
            mode, agent_id, input_body, agent_ids = self._plan(team, body)
            if agent_ids:
                self.platform.runtime_updates.require_dispatch()
                if not room_isolation_available():
                    raise RoomError(
                        "Room isolation is unavailable",
                        status=503,
                        code="room_isolation_unavailable",
                    )
                await self._reserve(agent_ids)
                current_team, _ = self._team(team_id)
                if current_team != team:
                    raise RoomError(
                        "The team changed during admission", status=409, code="room_team_changed"
                    )
            suffix = uuid.uuid4().hex
            turn = {
                "id": "turn_" + suffix,
                "message_id": "msg_" + suffix,
                "status": "pending",
                "active_agent_ids": [],
                "cancel_requested": False,
                "agent_id": agent_id,
                "mode": mode,
                "reserved_agents": sorted(agent_ids),
                "team_revision": team["source_revision"],
            }
            if mode == "team":
                turn["run_id"] = ROOM_RUN_PREFIX + suffix
            if workspace_path is not None:
                turn["workspace_path"] = workspace_path
            ref = source.get("artifact_ref") if source else None
            message = {
                "id": turn["message_id"],
                "role": "user",
                "text": body["text"],
                "created_at": iso(),
                "client_message_id": client_key,
                "turn_id": turn["id"],
                "reply_to_message_id": source["id"] if source else None,
                "artifact_ref": ref,
                "has_attachments": ref is not None,
                "sender": sender,
                "fingerprint": digest,
            }
            reply = self._approval_reply(team_id, body["text"]) if mode == "status" else None

            def accept(room):
                room["messages"].append(message)
                room["turns"][turn["id"]] = turn
                if reply is not None:
                    turn["status"] = "completed"
                    self._append_reply(room, turn, "status", None, reply)
                return True

            self.repository.mutate(team_id, accept)
            if mode != "status":
                task = asyncio.create_task(
                    self._dispatch(team_id, turn, input_body),
                    name="team-room-" + turn["id"],
                )
                self._tasks[turn["id"]] = task
                task.add_done_callback(lambda _: self._tasks.pop(turn["id"], None))
            return self.snapshot(team_id, principal)

    def _approval_reply(self, team_id, text):
        items = self.platform.kanban.team_review_tasks(team_id)
        vietnamese = bool(re.search(r"[À-ỹ]", text))
        if not items:
            return (
                "Không có đầu việc nào chờ duyệt."
                if vietnamese
                else "No tasks are awaiting review."
            )
        heading = "Đầu việc chờ duyệt" if vietnamese else "Tasks awaiting review"
        links = []
        for slug, task_id, title in items:
            url = f"/kanban/boards/{quote(slug, safe='')}/tasks/{quote(task_id, safe='')}"
            escaped = re.sub(r"([\\\[\]])", r"\\\1", " ".join(title.split()))
            links.append(f"- [{escaped}]({url})")
        return heading + "\n\n" + "\n".join(links)

    def _prompt(self, team_id, turn):
        state = self.repository.read(team_id)
        previous = []
        for row in state["messages"]:
            if row["id"] == turn["message_id"]:
                source_id = row.get("reply_to_message_id")
                history = select_history(previous, state["pinned_message_ids"], source_id)
                return room_prompt(
                    row["text"],
                    history,
                    state["pinned_message_ids"],
                    source_id,
                    row.get("artifact_ref"),
                    workspace_path=turn.get("workspace_path"),
                )
            previous.append(row)
        raise not_found()

    def _guard(self, team_id, turn_id, agent_id):
        team, _ = self._team(team_id)
        self._require_member(team, agent_id)
        current = self.repository.read(team_id)["turns"].get(turn_id)
        if not current or current["cancel_requested"] or current["status"] in TERMINAL_STATUSES:
            raise RoomError(
                "The room turn is no longer active", status=409, code="room_turn_inactive"
            )
        if current.get("team_revision", team["source_revision"]) != team["source_revision"]:
            raise member_unavailable()
        return team

    @staticmethod
    def _role_tools(team, agent_id, phase):
        if phase == "synthesis":
            return team.get("synthesis_allowed_tools") or []
        if phase != "step" and agent_id == team["orchestrator_id"]:
            return team.get("coordinator_allowed_tools") or []
        for row in team["members"]:
            if row["agent_id"] == agent_id and row.get("enabled", True):
                return row.get("allowed_tools") or []
        if phase == "step" and agent_id == team["orchestrator_id"]:
            return ["todo"]
        return team.get("synthesis_allowed_tools") or []

    async def _dispatch(self, team_id, turn, input_body):
        turn_id = turn["id"]
        try:
            if turn["mode"] == "team":
                result = await self.platform.team_runs.start_run(
                    team_id, input_body, run_id=turn["run_id"]
                )
                self.observe_team_run(result)
                return
            agent_id = turn["agent_id"]
            team = self._guard(team_id, turn_id, agent_id)
            model = None
            if agent_id == team["orchestrator_id"]:
                model = team.get("coordinator_model")
            elif not any(
                row["agent_id"] == agent_id and row.get("enabled", True) for row in team["members"]
            ):
                model = team.get("synthesis_model")
            request = {
                "message": self._prompt(team_id, turn),
                "toolsets": self._role_tools(team, agent_id, "direct") or ["file"],
                "model": model,
            }
            result = await room_agent_chat(
                self.platform,
                agent_id,
                request,
                room_record={"team_id": team_id, "turn_id": turn_id},
                on_link=lambda link: self._change_turn(team_id, turn_id, execution=link),
                on_started=lambda: self._change_turn(
                    team_id, turn_id, status="running", active_agent_ids=[agent_id]
                ),
                guard=lambda: self._guard(team_id, turn_id, agent_id),
            )
            self._observe_direct(team_id, turn_id, result)
        except asyncio.CancelledError:
            self._change_turn(team_id, turn_id, status="cancelled", active_agent_ids=[])
            raise
        except EXPECTED_ERRORS as error:
            code = "room_budget_exhausted" if error.status == 429 else error.code
            self._fail(team_id, turn_id, code)
        except Exception:
            self._fail(team_id, turn_id, "room_execution_failed")

    def run_turn(self, record):
        if str(record["id"]).startswith(ROOM_RUN_PREFIX):
            turn_id = "turn_" + record["id"].removeprefix(ROOM_RUN_PREFIX)
            return self.repository.read(record["team_id"])["turns"].get(turn_id)
        return None

    async def chat_stage(self, record, turn, agent_id, request, on_started):
        team_id, turn_id = record["team_id"], turn["id"]
        team = self._guard(team_id, turn_id, agent_id)
        phase = request.get("_room_stage")
        role_tools = self._role_tools(team, agent_id, phase)
        step_tools = request.get("toolsets") if phase == "step" else None
        # Empty tool lists inherit the role or room defaults. An explicit stage
        # allowlist can narrow the role policy but cannot add permissions.
        if phase == "review":
            tools = request["toolsets"]
        elif step_tools and role_tools:
            tools = [tool for tool in step_tools if tool in role_tools]
        else:
            tools = step_tools or role_tools or ["file"]
        stage = request["message"].encode("utf-8")[:125_000].decode("utf-8", errors="ignore")
        prompt = self._prompt(team_id, turn) + "\n\nAssigned stage:\n" + stage
        result = await room_agent_chat(
            self.platform,
            agent_id,
            {**request, "message": prompt, "toolsets": tools},
            room_record={"team_id": team_id, "turn_id": turn_id},
            on_started=on_started,
            guard=lambda: self._guard(team_id, turn_id, agent_id),
        )
        if result["status"] != "completed":
            raise ServiceError("Room worker failed", code=self._run_error(result), status=502)
        return {"response": result["output"]}

    @staticmethod
    def _run_error(record):
        code = str(record.get("error") or "")
        if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
            return code
        return "room_execution_failed"

    @staticmethod
    def _error(code):
        messages = {
            "room_agent_not_runnable": "The selected agent cannot run for this team",
            "room_budget_exhausted": "Weekly room execution budget reached",
            "interrupted_by_restart": "The runtime restarted before this turn finished",
        }
        return {"code": code, "message": messages.get(code, "The room turn could not finish")}

    def _fail(self, team_id, turn_id, code):
        self._change_turn(
            team_id, turn_id, status="failed", active_agent_ids=[], error=self._error(code)
        )

    def _change_turn(self, team_id, turn_id, **updates):
        def change(room):
            turn = room["turns"].get(turn_id)
            if not turn or turn["status"] in TERMINAL_STATUSES:
                return False
            if all(turn.get(key) == value for key, value in updates.items()):
                return False
            turn.update(updates)
            return True

        return self.repository.mutate(team_id, change)

    @staticmethod
    def _append_reply(room, turn, suffix, agent_id, text, *, final=False):
        message_id = f"msg_{hashlib.sha256((turn['id'] + ':' + suffix).encode()).hexdigest()[:32]}"
        if not text.strip() or any(row["id"] == message_id for row in room["messages"]):
            return False
        source = next(row for row in room["messages"] if row["id"] == turn["message_id"])
        original = source.get("artifact_ref")
        artifact = None
        if agent_id:
            artifact = {
                "id": original["id"]
                if final and original and is_revision(source["text"])
                else message_id,
                "version": message_id,
            }
        room["messages"].append(
            {
                "id": message_id,
                "role": "agent" if agent_id else "system",
                "agent_id": agent_id,
                "text": text[:100_128],
                "turn_id": turn["id"],
                "reply_to_message_id": turn["message_id"],
                "artifact_ref": artifact,
                "has_attachments": artifact is not None,
                "created_at": iso(),
            }
        )
        return True

    def _observe_direct(self, team_id, turn_id, record):
        status = record["status"]

        def change(room):
            turn = room["turns"][turn_id]
            if turn["status"] in TERMINAL_STATUSES:
                return False
            if status == "running":
                if turn["status"] == "running":
                    return False
                turn.update(status="running", active_agent_ids=[turn["agent_id"]])
            elif status == "completed" and str(record.get("output") or "").strip():
                self._append_reply(
                    room, turn, "answer", turn["agent_id"], record["output"], final=True
                )
                turn.update(status="completed", active_agent_ids=[])
            elif status == "cancelled":
                turn.update(status="cancelled", active_agent_ids=[])
            elif status != "queued":
                turn.update(
                    status="failed",
                    active_agent_ids=[],
                    error=self._error(self._run_error(record)),
                )
            else:
                return False
            return True

        return self.repository.mutate(team_id, change)

    def observe_team_run(self, record):
        if not str(record["id"]).startswith(ROOM_RUN_PREFIX):
            return
        team_id = record["team_id"]
        turn_id = "turn_" + record["id"].removeprefix(ROOM_RUN_PREFIX)

        def change(room):
            turn = room["turns"].get(turn_id)
            if (
                not turn
                or turn["status"] in TERMINAL_STATUSES
                or record["revision"] <= turn.get("run_revision", -1)
            ):
                return False
            status = record["status"]
            updates = {
                "status": (
                    "pending"
                    if status == "running"
                    and not record.get("active_agent_ids")
                    and turn["status"] == "pending"
                    else status
                ),
                "active_agent_ids": list(dict.fromkeys(record.get("active_agent_ids") or [])),
            }
            if status == "failed":
                updates["error"] = self._error(record.get("error") or "room_execution_failed")
            changed = any(turn.get(key) != value for key, value in updates.items())
            turn.update(updates, run_revision=record["revision"])
            for step in record["steps"]:
                if step["status"] == "completed":
                    changed |= self._append_reply(
                        room, turn, "step:" + step["id"], step["agent_id"], step["summary"]
                    )
            if status == "completed":
                changed |= self._append_reply(
                    room,
                    turn,
                    "synthesis",
                    record["synthesis_agent_id"],
                    record["orchestrator_summary"],
                    final=True,
                )
            return changed

        self.repository.mutate(team_id, change)

    def _recover(self, team_id):
        state = self.repository.read(team_id)
        for turn in state["turns"].values():
            if turn["status"] in TERMINAL_STATUSES:
                continue
            live = turn["id"] in self._tasks
            try:
                if turn.get("run_id"):
                    record = self.platform.team_runs.get_run(team_id, turn["run_id"])
                    self.observe_team_run(record)
                elif turn.get("execution"):
                    link = turn["execution"]
                    record = self.platform.conversation_runs.get_run(
                        turn["agent_id"], link["conversation_id"], link["run_id"]
                    )
                    self._observe_direct(team_id, turn["id"], record)
                elif not live:
                    self._fail(team_id, turn["id"], "interrupted_by_restart")
            except EXPECTED_ERRORS as error:
                if error.status != 404:
                    raise
                if not live:
                    self._fail(team_id, turn["id"], "interrupted_by_restart")
        return self.repository.read(team_id) if state["turns"] else state

    @workspace_activity(lambda self: self.repository.files.data_dir, passive=True)
    async def cancel(self, team_id, turn_id, principal):
        self.authorize(principal)
        self._team(team_id)
        turn = self._recover(team_id)["turns"].get(turn_id)
        if turn is None:
            raise not_found()
        if turn["status"] not in TERMINAL_STATUSES:
            self._change_turn(team_id, turn_id, cancel_requested=True)
            try:
                if turn.get("run_id"):
                    record = await self.platform.team_runs.cancel_run(team_id, turn["run_id"])
                    self.observe_team_run(record)
                    return self.snapshot(team_id, principal)
                if turn.get("execution"):
                    link = turn["execution"]
                    record = await self.platform.stop_run(
                        turn["agent_id"], link["conversation_id"], link["run_id"]
                    )
                    self._observe_direct(team_id, turn_id, record)
                    return self.snapshot(team_id, principal)
            except EXPECTED_ERRORS as error:
                if error.status == 409 and error.code == "run_already_finished":
                    return self.snapshot(team_id, principal)
                if error.status != 404:
                    raise
            task = self._tasks.get(turn_id)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            self._change_turn(team_id, turn_id, status="cancelled", active_agent_ids=[])
        return self.snapshot(team_id, principal)

    @workspace_activity(lambda self: self.repository.files.data_dir)
    def pin(self, team_id, message_id, principal, *, pinned):
        self.authorize(principal)
        self._team(team_id)

        def change(room):
            if not any(row["id"] == message_id for row in room["messages"]):
                raise not_found()
            pins = room["pinned_message_ids"]
            if pinned != (message_id in pins):
                if pinned:
                    pins.append(message_id)
                else:
                    pins.remove(message_id)
                return True
            return False

        self.repository.mutate(team_id, change)
        return self.snapshot(team_id, principal)

    async def shutdown(self):
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
