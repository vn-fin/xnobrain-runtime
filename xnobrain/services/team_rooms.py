"""Persistent Personal Team Room lifecycle, multi-conversation history, and execution projection."""

import asyncio
import hashlib
import json
import os

import mimetypes
import re
import uuid
from contextlib import suppress
from urllib.parse import quote

from xnobrain.defaults import BRAIN_AGENT_ID
from xnobrain.integrations.team_room_isolation import available as room_isolation_available
from xnobrain.models.team_rooms import (
    RoomAttachmentRef,
    RoomConversationSummary,
    RoomSnapshot,
    RoomSummary,
)
from xnobrain.repositories.runtime_update_gate import workspace_activity
from xnobrain.repositories.team_room_workspace import room_path
from xnobrain.repositories.team_rooms import TeamRoomRepository
from xnobrain.runtime_limits import max_parallel_agents

from .base import ServiceError, iso
from .errors import EXPECTED_ERRORS
from .storage_budget import require_storage_growth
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
MAX_CONVERSATION_ATTACHMENT_BYTES = 20 * 1024 * 1024
_ROOM_MENTION = re.compile(r"(?<![\w@])@[\w-]+")
# The former coordinator name always addresses Brain. "@Brain" resolves through
# member display names first so a legacy named agent called "brain" keeps it.
_LEGACY_BRAIN_MENTION = re.compile(r"(?<![\w@])@big(?:[ \t]+|-)?brother(?![\w-])", re.IGNORECASE)
_BRAIN_MENTION = re.compile(r"(?<![\w@])@brain(?![\w-])", re.IGNORECASE)


class RoomError(ServiceError):
    def __init__(self, message, *, status, code, **details):
        super().__init__(message, status=status, code=code)
        self.details = {"code": code, **details}


def not_found():
    return RoomError("Team Room is unavailable", status=404, code="room_not_found")


def conversation_not_found():
    return RoomError(
        "Team conversation is unavailable", status=404, code="room_conversation_not_found"
    )


def attachment_unavailable():
    return RoomError(
        "The selected attachment is unavailable in this conversation",
        status=403,
        code="room_attachment_unavailable",
    )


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


def _auto_title(text, attachments=()):
    collapsed = " ".join(str(text or "").split())
    if collapsed:
        return collapsed[:80]
    for item in attachments:
        name = str(item.get("name") or "").strip()
        if name:
            return name[:80]
    return ""


def _is_intermediate_message(row):
    if row.get("is_intermediate") or row.get("step_id"):
        return True
    source_key = str(row.get("source_key") or "")
    return source_key.startswith("step:")


def _visible_messages(conversation):
    return [row for row in conversation.get("messages", []) if not _is_intermediate_message(row)]


def _public_attachment(meta):
    return {
        "id": meta["id"],
        "name": meta["name"],
        "media_type": meta.get("media_type") or "application/octet-stream",
        "size_bytes": int(meta.get("size_bytes") or 0),
        "created_at": meta.get("created_at") or "1970-01-01T00:00:00Z",
    }


def _sent_attachments(conversation):
    bound = []
    for meta in conversation.get("attachments", {}).values():
        if isinstance(meta, dict) and meta.get("message_id"):
            bound.append(meta)
    bound.sort(key=lambda row: (row.get("created_at") or "", row.get("id") or ""))
    return bound


class TeamRoomService:
    def __init__(self, platform):
        self.platform = platform
        self.repository = TeamRoomRepository(platform.repository)
        self._admission = asyncio.Lock()
        self._tasks = {}

    @staticmethod
    def authorize(principal):
        # Imported lazily: run_admission imports services, which imports this module.
        from xnobrain.integrations.run_admission import managed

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

    @staticmethod
    def _sorted_conversations(state):
        items = list(state.get("conversations", {}).values())
        items.sort(key=lambda row: row["id"])
        items.sort(
            key=lambda row: (
                row.get("last_activity_at") or row.get("updated_at") or row.get("created_at") or "",
                row.get("created_at") or "",
            ),
            reverse=True,
        )
        return items

    @classmethod
    def _latest_message(cls, state):
        latest = None
        for conv in state.get("conversations", {}).values():
            for row in reversed(_visible_messages(conv)):
                if row["role"] not in {"user", "agent"}:
                    continue
                if latest is None or row["created_at"] >= latest["created_at"]:
                    latest = row
                break
        return latest

    @staticmethod
    def _conversation_summary(team_id, conv):
        visible = _visible_messages(conv)
        latest = next((row for row in reversed(visible) if row["role"] in {"user", "agent"}), None)
        last_message = (
            {key: latest[key] for key in ("id", "text", "created_at", "has_attachments")}
            if latest
            else None
        )
        return RoomConversationSummary.model_validate(
            {
                "id": conv["id"],
                "team_id": team_id,
                "title": conv.get("title") or "",
                "created_at": conv.get("created_at") or "1970-01-01T00:00:00Z",
                "updated_at": conv.get("updated_at") or conv.get("created_at") or "1970-01-01T00:00:00Z",
                "last_activity_at": conv.get("last_activity_at")
                or conv.get("updated_at")
                or conv.get("created_at")
                or "1970-01-01T00:00:00Z",
                "message_count": len(visible),
                "last_message": last_message,
            }
        ).model_dump()

    def _summary(self, team, state, agents):
        latest = self._latest_message(state)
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

    def list_conversations(self, team_id, principal):
        self.authorize(principal)
        self._team(team_id)
        state = self._recover(team_id)
        return [
            self._conversation_summary(team_id, conv)
            for conv in self._sorted_conversations(state)
        ]

    @workspace_activity(lambda self: self.repository.files.data_dir)
    def create_conversation(self, team_id, principal, body=None):
        self.authorize(principal)
        self._team(team_id)
        raw_title = str((body or {}).get("title") or "").strip()[:200]
        now = iso()
        conversation_id = "rc_" + uuid.uuid4().hex[:24]
        created = {
            "id": conversation_id,
            "title": raw_title,
            "title_customized": bool(raw_title),
            "created_at": now,
            "updated_at": now,
            "last_activity_at": now,
            "is_legacy": False,
            "messages": [],
            "turns": {},
            "pinned_message_ids": [],
            "attachments": {},
        }

        def accept(room):
            room["conversations"][conversation_id] = created
            room["default_conversation_id"] = conversation_id
            return True

        state = self.repository.mutate(team_id, accept)
        return self._conversation_summary(team_id, state["conversations"][conversation_id])

    @workspace_activity(lambda self: self.repository.files.data_dir)
    def rename_conversation(self, team_id, conversation_id, principal, body):
        self.authorize(principal)
        self._team(team_id)
        title = str((body or {}).get("title") or "").strip()
        if not title or len(title) > 200:
            raise RoomError("Conversation title is invalid", status=400, code="invalid_request")

        def change(room):
            conv = room["conversations"].get(conversation_id)
            if conv is None:
                raise conversation_not_found()
            if conv.get("title") == title and conv.get("title_customized"):
                return False
            conv["title"] = title
            conv["title_customized"] = True
            conv["updated_at"] = iso()
            return True

        state = self.repository.mutate(team_id, change)
        return self._conversation_summary(team_id, state["conversations"][conversation_id])

    @workspace_activity(lambda self: self.repository.files.data_dir)
    def upload_attachment(self, team_id, conversation_id, principal, *, file_name, media_type, content):
        self.authorize(principal)
        self._team(team_id)
        require_storage_growth()
        safe_name = room_path(str(file_name or "").strip())
        if "/" in safe_name:
            raise RoomError("Invalid attachment filename", status=400, code="invalid_request")
        if len(content) > MAX_CONVERSATION_ATTACHMENT_BYTES:
            raise RoomError(
                "Attachment exceeds the 20 MiB limit",
                status=413,
                code="room_attachment_too_large",
            )
        state = self.repository.read(team_id)
        if conversation_id not in state["conversations"]:
            raise conversation_not_found()
        attachment_id = "ratt_" + uuid.uuid4().hex[:24]
        digest = hashlib.sha256(content).hexdigest()
        resolved_media = (
            str(media_type or "").strip()
            or mimetypes.guess_type(safe_name)[0]
            or "application/octet-stream"
        )
        store = self.repository.attachment_store(team_id, conversation_id)
        relative_path = f"{attachment_id}/{safe_name}"
        store.write(relative_path, lambda output: output.write(content), create_only=True)
        now = iso()
        record = {
            "id": attachment_id,
            "name": safe_name,
            "media_type": resolved_media,
            "size_bytes": len(content),
            "sha256": digest,
            "created_at": now,
            "message_id": None,
        }

        def accept(room):
            conv = room["conversations"].get(conversation_id)
            if conv is None:
                raise conversation_not_found()
            conv["attachments"][attachment_id] = record
            return True

        self.repository.mutate(team_id, accept)
        return RoomAttachmentRef.model_validate(_public_attachment(record)).model_dump(
            exclude_none=True
        )

    def open_attachment(self, team_id, conversation_id, attachment_id, principal):
        self.authorize(principal)
        self._team(team_id)
        state = self.repository.read(team_id)
        conv = state["conversations"].get(conversation_id)
        if conv is None:
            raise conversation_not_found()
        meta = conv.get("attachments", {}).get(attachment_id)
        if not isinstance(meta, dict):
            raise attachment_unavailable()
        store = self.repository.attachment_store(team_id, conversation_id)
        source, size = store.open_file(f"{meta['id']}/{meta['name']}")
        return source, size, meta

    def _select_conversation(self, state, conversation_id=None):
        conversations = state.get("conversations", {})
        if conversation_id:
            conv = conversations.get(conversation_id)
            if conv is None:
                raise conversation_not_found()
            return conv
        ordered = self._sorted_conversations(state)
        if ordered:
            return ordered[0]
        return None

    def _read_snapshot(self, team_id, principal):
        self.authorize(principal)
        with self.repository.files._lock:
            team, definition_revision = self._team(team_id)
            state = self._recover(team_id)
        return team, state, definition_revision + state["revision"]

    def snapshot(self, team_id, principal, conversation_id=None):
        team, state, revision = self._read_snapshot(team_id, principal)
        conv = self._select_conversation(state, conversation_id)
        visible_messages = _visible_messages(conv) if conv else []
        visible_ids = {row["id"] for row in visible_messages}
        pinned_ids = [
            msg_id for msg_id in (conv.get("pinned_message_ids", []) if conv else []) if msg_id in visible_ids
        ]
        turns = list(conv.get("turns", {}).values()) if conv else []
        attachments = [_public_attachment(meta) for meta in _sent_attachments(conv)] if conv else []
        payload = {
            "room": self._summary(team, state, self._agents()),
            "revision": revision,
            "conversation_id": conv["id"] if conv else None,
            "conversation": self._conversation_summary(team_id, conv) if conv else None,
            "messages": visible_messages,
            "turns": turns,
            "pinned_message_ids": pinned_ids,
            "attachments": attachments,
        }
        result = RoomSnapshot.model_validate(payload).model_dump(exclude_none=True)
        result["room"].setdefault("last_message", None)
        return result

    def revision(self, team_id, principal, conversation_id=None):
        _, state, revision = self._read_snapshot(team_id, principal)
        if conversation_id and conversation_id not in state["conversations"]:
            raise conversation_not_found()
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
        text = body.get("text") or ""
        if not _ROOM_MENTION.search(text):
            return team["orchestrator_id"]
        if _LEGACY_BRAIN_MENTION.search(text):
            return BRAIN_AGENT_ID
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
        if _BRAIN_MENTION.search(text):
            return BRAIN_AGENT_ID
        raise member_unavailable()

    def _source(self, team_id, principal, messages, body):
        message_id = body.get("reply_to_message_id")
        artifact = body.get("artifact_ref")
        text = body.get("text") or ""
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
        elif not source and is_revision(text):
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
        text = body.get("text") or ""
        mentioned = body.get("mention_agent_id") or _ROOM_MENTION.search(text)
        if not mentioned and asks_for_approvals(text):
            return "status", None, {}, set()
        target = self._target(team, body)
        members = [row for row in team["members"] if row.get("enabled", True)]
        defined_workflow = list(team.get("workflow") or [])
        prefer_workflow = len(defined_workflow) >= 2
        if (
            mentioned
            or (not prefer_workflow and not needs_workflow(text))
            or not (members or defined_workflow)
        ):
            self._require_member(team, target)
            return "direct", target, {}, {target}
        input_body = {"task": text or "Inspect the attached conversation files."}
        if not defined_workflow:
            steps = []
            for index, member in enumerate(members):
                steps.append(
                    {
                        "id": f"worker-{index + 1}",
                        "agent_id": member["agent_id"],
                        "task": input_body["task"],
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
            state = self._recover(team["id"])
            for conv in state["conversations"].values():
                for turn in conv["turns"].values():
                    if turn["status"] in TERMINAL_STATUSES or not turn.get("reserved_agents"):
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
    async def send(self, team_id, principal, body, header_key=None, conversation_id=None):
        self.authorize(principal)
        self._team(team_id)
        body = {key: value for key, value in body.items() if value is not None}
        body.setdefault("text", "")
        if body.get("artifact_ref"):
            body["artifact_ref"] = {
                key: value for key, value in body["artifact_ref"].items() if value is not None
            }
        requested_conv_id = body.get("conversation_id") or conversation_id
        if requested_conv_id:
            body["conversation_id"] = requested_conv_id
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
            for conv in state["conversations"].values():
                for message in conv["messages"]:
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
                    return self.snapshot(team_id, principal, conv["id"])
            if requested_conv_id:
                target_conv = state["conversations"].get(requested_conv_id)
                if target_conv is None:
                    raise conversation_not_found()
                target_conv_id = requested_conv_id
                existing_messages = _visible_messages(target_conv)
            else:
                target_conv = self._select_conversation(state)
                if target_conv is None:
                    target_conv_id = "rc_" + uuid.uuid4().hex[:24]
                    existing_messages = []
                else:
                    target_conv_id = target_conv["id"]
                    existing_messages = _visible_messages(target_conv)

            attachment_ids = list(body.get("attachment_ids") or [])
            attached_refs = []
            if attachment_ids:
                conv_attachments = (target_conv or {}).get("attachments", {})
                for att_id in attachment_ids:
                    meta = conv_attachments.get(att_id)
                    if not isinstance(meta, dict):
                        raise attachment_unavailable()
                    attached_refs.append(_public_attachment(meta))

            source, workspace_path = self._source(team_id, principal, existing_messages, body)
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
            now = iso()
            turn = {
                "id": "turn_" + suffix,
                "message_id": "msg_" + suffix,
                "conversation_id": target_conv_id,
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
                "conversation_id": target_conv_id,
                "role": "user",
                "text": body["text"],
                "created_at": now,
                "client_message_id": client_key,
                "turn_id": turn["id"],
                "reply_to_message_id": source["id"] if source else None,
                "artifact_ref": ref,
                "attachments": attached_refs,
                "has_attachments": ref is not None or bool(attached_refs),
                "sender": sender,
                "fingerprint": digest,
            }
            reply = self._approval_reply(team_id, body["text"]) if mode == "status" else None

            def accept(room):
                conv = room["conversations"].get(target_conv_id)
                if conv is None:
                    if requested_conv_id:
                        raise conversation_not_found()
                    conv = {
                        "id": target_conv_id,
                        "title": "",
                        "title_customized": False,
                        "created_at": now,
                        "updated_at": now,
                        "last_activity_at": now,
                        "is_legacy": False,
                        "messages": [],
                        "turns": {},
                        "pinned_message_ids": [],
                        "attachments": {},
                    }
                    room["conversations"][target_conv_id] = conv
                for att_id in attachment_ids:
                    meta = conv["attachments"].get(att_id)
                    if not isinstance(meta, dict):
                        raise attachment_unavailable()
                    if not meta.get("message_id"):
                        meta["message_id"] = message["id"]
                conv["messages"].append(message)
                conv["turns"][turn["id"]] = turn
                if not conv.get("title_customized") and not conv.get("title"):
                    conv["title"] = _auto_title(body["text"], attached_refs)
                conv["updated_at"] = now
                conv["last_activity_at"] = now
                room["default_conversation_id"] = target_conv_id
                if reply is not None:
                    turn["status"] = "completed"
                    self._append_reply(conv, turn, "status", None, reply)
                return True

            self.repository.mutate(team_id, accept)
            if mode != "status":
                task = asyncio.create_task(
                    self._dispatch(team_id, target_conv_id, turn, input_body),
                    name="team-room-" + turn["id"],
                )
                self._tasks[turn["id"]] = task
                task.add_done_callback(lambda _: self._tasks.pop(turn["id"], None))
            return self.snapshot(team_id, principal, target_conv_id)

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

    @staticmethod
    def _find_turn(state, turn_id):
        for conv_id, conv in state.get("conversations", {}).items():
            turn = conv.get("turns", {}).get(turn_id)
            if turn is not None:
                return conv_id, conv, turn
        return None, None, None

    def _prompt_and_attachments(self, team_id, turn):
        state = self.repository.read(team_id)
        conv_id = turn.get("conversation_id")
        conv = state["conversations"].get(conv_id) if conv_id else None
        if conv is None:
            conv_id, conv, _ = self._find_turn(state, turn["id"])
        if conv is None:
            raise not_found()
        previous = []
        sent_attachments = _sent_attachments(conv)
        for row in _visible_messages(conv):
            if row["id"] == turn["message_id"]:
                source_id = row.get("reply_to_message_id")
                history = select_history(previous, conv["pinned_message_ids"], source_id)
                prompt = room_prompt(
                    row["text"],
                    history,
                    conv["pinned_message_ids"],
                    source_id,
                    row.get("artifact_ref"),
                    workspace_path=turn.get("workspace_path"),
                    attachments=sent_attachments,
                )
                return conv_id, prompt, sent_attachments
            previous.append(row)
        raise not_found()

    def _attachment_scope(self, team_id, conv_id, sent_attachments):
        if not sent_attachments:
            return {}
        return {
            "attachments_root": f"team-room-attachments/{team_id}/{conv_id}",
            "attachments_workspace": str(self.repository.files.data_dir.resolve()),
            "allowed_attachment_paths": [
                f"{item['id']}/{item['name']}" for item in sent_attachments
            ],
        }

    def _guard(self, team_id, turn_id, agent_id):
        team, _ = self._team(team_id)
        self._require_member(team, agent_id)
        _, _, current = self._find_turn(self.repository.read(team_id), turn_id)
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

    async def _dispatch(self, team_id, conversation_id, turn, input_body):
        turn_id = turn["id"]
        try:
            if turn["mode"] == "team":
                result = await self.platform.team_runs.start_run(
                    team_id,
                    {**input_body, "room_conversation_id": conversation_id},
                    run_id=turn["run_id"],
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
            conv_id, prompt, sent_attachments = self._prompt_and_attachments(team_id, turn)
            request = {
                "message": prompt,
                "toolsets": self._role_tools(team, agent_id, "direct") or ["file"],
                "model": model,
            }
            result = await room_agent_chat(
                self.platform,
                agent_id,
                request,
                room_record={
                    "team_id": team_id,
                    "turn_id": turn_id,
                    "conversation_id": conv_id,
                },
                on_link=lambda link: self._change_turn(team_id, turn_id, execution=link),
                on_started=lambda: self._change_turn(
                    team_id, turn_id, status="running", active_agent_ids=[agent_id]
                ),
                guard=lambda: self._guard(team_id, turn_id, agent_id),
                **self._attachment_scope(team_id, conv_id, sent_attachments),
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
            _, _, turn = self._find_turn(self.repository.read(record["team_id"]), turn_id)
            return turn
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
        conv_id, base_prompt, sent_attachments = self._prompt_and_attachments(team_id, turn)
        prompt = base_prompt + "\n\nAssigned stage:\n" + stage
        result = await room_agent_chat(
            self.platform,
            agent_id,
            {**request, "message": prompt, "toolsets": tools},
            room_record={
                "team_id": team_id,
                "turn_id": turn_id,
                "conversation_id": conv_id,
            },
            on_started=on_started,
            guard=lambda: self._guard(team_id, turn_id, agent_id),
            **self._attachment_scope(team_id, conv_id, sent_attachments),
        )
        if result["status"] != "completed":
            raise ServiceError("Room worker failed", code=self._run_error(result), status=502)
        return {
            "response": result["output"],
            "conversation_id": result.get("conversation_id"),
        }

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
            _, _, turn = self._find_turn(room, turn_id)
            if not turn or turn["status"] in TERMINAL_STATUSES:
                return False
            if all(turn.get(key) == value for key, value in updates.items()):
                return False
            turn.update(updates)
            return True

        return self.repository.mutate(team_id, change)

    @staticmethod
    def _append_reply(conversation, turn, suffix, agent_id, text, *, final=False):
        message_id = f"msg_{hashlib.sha256((turn['id'] + ':' + suffix).encode()).hexdigest()[:32]}"
        if not text.strip() or any(row["id"] == message_id for row in conversation["messages"]):
            return False
        source = next(row for row in conversation["messages"] if row["id"] == turn["message_id"])
        original = source.get("artifact_ref")
        artifact = None
        if agent_id:
            artifact = {
                "id": original["id"]
                if final and original and is_revision(source["text"])
                else message_id,
                "version": message_id,
            }
        now = iso()
        conversation["messages"].append(
            {
                "id": message_id,
                "conversation_id": conversation["id"],
                "role": "agent" if agent_id else "system",
                "agent_id": agent_id,
                "text": text[:100_128],
                "turn_id": turn["id"],
                "reply_to_message_id": turn["message_id"],
                "artifact_ref": artifact,
                "has_attachments": artifact is not None,
                "created_at": now,
            }
        )
        conversation["updated_at"] = now
        conversation["last_activity_at"] = now
        return True

    def _observe_direct(self, team_id, turn_id, record):
        status = record["status"]

        def change(room):
            _, conv, turn = self._find_turn(room, turn_id)
            if not turn or turn["status"] in TERMINAL_STATUSES:
                return False
            if status == "running":
                if turn["status"] == "running":
                    return False
                turn.update(status="running", active_agent_ids=[turn["agent_id"]])
            elif status == "completed" and str(record.get("output") or "").strip():
                self._append_reply(
                    conv, turn, "answer", turn["agent_id"], record["output"], final=True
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
            _, conv, turn = self._find_turn(room, turn_id)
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
            # Main conversation stream shows only the final synthesized result for each request;
            # intermediate worker step summaries stay on the Team Run record for detail views.
            if status == "completed":
                changed |= self._append_reply(
                    conv,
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
        had_turns = False
        for conv in state["conversations"].values():
            for turn in conv["turns"].values():
                had_turns = True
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
        return self.repository.read(team_id) if had_turns else state

    @workspace_activity(lambda self: self.repository.files.data_dir, passive=True)
    async def cancel(self, team_id, turn_id, principal):
        self.authorize(principal)
        self._team(team_id)
        conv_id, _, turn = self._find_turn(self._recover(team_id), turn_id)
        if turn is None:
            raise not_found()
        if turn["status"] not in TERMINAL_STATUSES:
            self._change_turn(team_id, turn_id, cancel_requested=True)
            try:
                if turn.get("run_id"):
                    record = await self.platform.team_runs.cancel_run(team_id, turn["run_id"])
                    self.observe_team_run(record)
                    return self.snapshot(team_id, principal, conv_id)
                if turn.get("execution"):
                    link = turn["execution"]
                    record = await self.platform.stop_run(
                        turn["agent_id"], link["conversation_id"], link["run_id"]
                    )
                    self._observe_direct(team_id, turn_id, record)
                    return self.snapshot(team_id, principal, conv_id)
            except EXPECTED_ERRORS as error:
                if error.status == 409 and error.code == "run_already_finished":
                    return self.snapshot(team_id, principal, conv_id)
                if error.status != 404:
                    raise
            task = self._tasks.get(turn_id)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            self._change_turn(team_id, turn_id, status="cancelled", active_agent_ids=[])
        return self.snapshot(team_id, principal, conv_id)

    @workspace_activity(lambda self: self.repository.files.data_dir)
    def pin(self, team_id, message_id, principal, *, pinned):
        self.authorize(principal)
        self._team(team_id)
        target_conv_id = None

        def change(room):
            nonlocal target_conv_id
            for conv_id, conv in room["conversations"].items():
                if any(row["id"] == message_id for row in _visible_messages(conv)):
                    target_conv_id = conv_id
                    pins = conv["pinned_message_ids"]
                    if pinned != (message_id in pins):
                        if pinned:
                            pins.append(message_id)
                        else:
                            pins.remove(message_id)
                        return True
                    return False
            raise not_found()

        self.repository.mutate(team_id, change)
        return self.snapshot(team_id, principal, target_conv_id)

    async def shutdown(self):
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
