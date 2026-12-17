"""Durable, reconnectable background execution for conversation turns."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from xnobrain.models.conversations import ChatRequest, ConversationOwnershipContext
from xnobrain.runtime_limits import (
    concurrent_work_max_depth,
    concurrent_work_max_turns,
    max_parallel_agents,
    session_timeout_seconds,
)

from ..defaults import BRAIN_AGENT_ID
from ..diagram_attachment import (
    DiagramAttachmentError,
    merge_attachments,
    validate_attachments,
)
from ..feature_flags import (
    FEATURE_AGENT_CUSTOM_PAGE,
    FEATURE_UI_CUSTOMIZATION,
)
from ..feature_flags import (
    enabled as feature_enabled,
)
from ..integrations.llm_router_support import brain_model
from ..repositories import StoreError
from ..repositories.team_room_workspace import TeamRoomWorkspace
from .base import ServiceError, iso
from .conversation_authority import HostAuthority
from .conversation_failure import conversation_failure

TERMINAL_STATUSES = frozenset({"completed", "failed", "timed_out", "cancelled"})
BACKGROUND_HINT = re.compile(
    r"\b(pdf|report|research|survey|workspace|paper|papers|kdd|neurips|nips|icml|iclr|acl|"
    r"delegate|subagent|multi[- ]?step|dataset|benchmark|implementation|build|compile)\b",
    re.IGNORECASE,
)


@dataclass
class _ActiveConversationRun:
    run_id: str
    agent_id: str
    conversation_id: str
    task: asyncio.Task | None = None
    lifecycle_lease: Any = None
    conversation_lease: Any = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class ConversationRunService:
    """Own chat execution independently from any browser SSE connection."""

    def __init__(self, repository, agents, analytics=None):
        self.repository = repository
        self.agents = agents
        self.analytics = analytics
        self.room_authorizations = {}
        self._active: dict[str, _ActiveConversationRun] = {}
        self._by_conversation: dict[tuple[str, str], str] = {}

    @staticmethod
    def _reject_conflicting_context(
        body: Mapping[str, Any],
        context: Mapping[str, Any],
    ) -> None:
        aliases = {
            "ownership_context": context,
            "work_context_id": context.get("id"),
            "owner_kind": context.get("owner_kind"),
            "organization_id": context.get("organization_id"),
            "payer_kind": context.get("payer_kind"),
            "sponsor_grant_id": context.get("sponsor_grant_id"),
        }
        for name, expected in aliases.items():
            if name not in body:
                continue
            supplied = body.get(name)
            if supplied != expected:
                raise ServiceError(
                    "run ownership or payer conflicts with the conversation binding",
                    status=409,
                    code="conversation_context_conflict",
                )
            raise ServiceError(
                "run ownership and payer are loaded from the conversation",
                code="conversation_context_not_accepted",
            )

    async def start_run(
        self,
        agent_id: str,
        conversation_id: str,
        body: Mapping[str, Any],
        *,
        ownership_context: Mapping[str, Any] | None = None,
        trusted_context: Any = None,
        custom_page_datasets: list[str] | None = None,
        custom_page_revision: int | None = None,
        custom_page_action: dict | None = None,
        dispatch_guard=None,
        custom_page_schedule: str | None = None,
        ui_assistance: dict | None = None,
        mcp_grant: str = "",
        host_authority: HostAuthority | None = None,
        execution_id: str | None = None,
        room_authorize=None,
    ) -> dict[str, Any]:
        from ..integrations.team_room_isolation import SESSION_PREFIX, available

        room_isolated = body.get("_room_isolated") is True
        if room_isolated != conversation_id.startswith(SESSION_PREFIX) or (
            room_isolated and not available()
        ):
            raise ServiceError(
                "Room isolation is unavailable", status=403, code="room_isolation_unavailable"
            )
        runtime_updates = getattr(self, "runtime_updates", None)
        if runtime_updates is not None:
            runtime_updates.require_dispatch()
        if dispatch_guard is not None:
            dispatch_guard()
        loader = getattr(self.agents, "get_conversation_summary", None)
        if callable(loader):
            loader(agent_id, conversation_id)
        else:
            self.agents.get_conversation(agent_id, conversation_id)
        context = dict(ownership_context or {})
        signed = bool(getattr(trusted_context, "subject", ""))
        host = None if signed else host_authority
        if host is not None and not isinstance(host, HostAuthority):
            raise ServiceError(
                "host authority is invalid",
                status=403,
                code="conversation_owner_forbidden",
            )

        def require_current_binding():
            if signed:
                from .conversation_authority import require_binding

                require_binding(
                    self.repository,
                    agent_id,
                    conversation_id,
                    trusted_context,
                    active=True,
                    expected=context,
                )
            elif host is not None:
                from .conversation_authority import require_host_binding

                require_host_binding(
                    self.repository,
                    agent_id,
                    conversation_id,
                    host,
                    active=True,
                )

        require_current_binding()
        self._reject_conflicting_context(body, context)
        context_state = str(context.get("state") or "active")
        if context_state != "active":
            raise ServiceError(
                "conversation context does not permit new execution",
                status=403,
                code="conversation_context_inactive",
            )
        try:
            raw_input = str(body.get("input") or body.get("message") or "")
            if not raw_input.strip() and "attachment" not in body and "attachments" not in body:
                raw_input = " "
            selection = ChatRequest.model_validate(
                {
                    key: value
                    for key, value in body.items()
                    if key
                    in {
                        "input",
                        "model",
                        "skills",
                        "toolsets",
                        "timeout_seconds",
                        "run_mode",
                        "idempotency_key",
                        "feature",
                        "capabilities",
                        "attachment",
                        "attachments",
                        "image_paths",
                        "conversation_attachment_ids",
                        "target_agent_id",
                    }
                }
                | {"input": raw_input}
            )
        except ValidationError as exc:
            raise ServiceError(
                "invalid composer capability selection",
                status=422,
                code="invalid_capabilities",
            ) from exc
        target_agent_id = ""
        target_agent_name = ""
        if selection.target_agent_id:
            clean_target = selection.target_agent_id.strip()
            if clean_target and clean_target != agent_id:
                if room_isolated:
                    raise ServiceError(
                        "target_agent_id is not allowed in room sessions",
                        status=422,
                        code="invalid_target_agent",
                    )
                target_info = self.agents.describe_agent(clean_target)
                target_agent_id = str(target_info.get("id") or clean_target)
                target_agent_name = str(
                    (target_info.get("config") or {}).get("name")
                    or target_info.get("name")
                    or target_agent_id
                )
        try:
            raw_attachments: list[object] = []
            if "attachment" in body and body.get("attachment") is not None:
                raw_attachments.append(body.get("attachment"))
            extra_attachments = body.get("attachments") if "attachments" in body else None
            if extra_attachments is not None:
                if not isinstance(extra_attachments, list):
                    raise DiagramAttachmentError(
                        "diagram XML is malformed",
                        status=422,
                        code="attachment_malformed",
                    )
                raw_attachments.extend(extra_attachments)
            attachments = validate_attachments(raw_attachments or None)
        except DiagramAttachmentError as exc:
            raise ServiceError(str(exc), status=exc.status, code=exc.code) from exc
        runner_message = merge_attachments(selection.input, attachments)
        target_prompt = ""
        target_agent_id = ""
        target_agent_name = ""
        if selection.target_agent_id and selection.target_agent_id != str(agent_id):
            if str(agent_id) != BRAIN_AGENT_ID or room_isolated:
                raise ServiceError(
                    "Only Brain can hand a turn to another agent",
                    status=422,
                    code="invalid_target_agent",
                )
            from .agent_persona import agent_turn_prompt

            clean_target = selection.target_agent_id.strip()
            target_prompt = agent_turn_prompt(self.repository, clean_target)
            target_agent_id = clean_target
            try:
                target_info = self.agents.describe_agent(clean_target)
                target_agent_name = str(
                    (target_info.get("config") or {}).get("name")
                    or target_info.get("name")
                    or target_agent_id
                ).strip()
            except Exception:
                target_agent_name = target_agent_id
        if not room_isolated and (
            selection.conversation_attachment_ids
            or (
                self.repository.data_dir
                / "conversation-attachments"
                / self.repository._id(conversation_id, "conversation id")
                / "manifest.json"
            ).is_file()
        ):
            clean_conv = self.repository._id(conversation_id, "conversation id")
            manifest_path = (
                self.repository.data_dir / "conversation-attachments" / clean_conv / "manifest.json"
            )
            with self.repository._lock:
                try:
                    raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (FileNotFoundError, OSError, ValueError):
                    raw_manifest = {}
                stored_attachments = (
                    raw_manifest.get("attachments")
                    if isinstance(raw_manifest, dict)
                    and isinstance(raw_manifest.get("attachments"), dict)
                    else {}
                )
                changed = False
                for att_id in selection.conversation_attachment_ids or []:
                    meta = stored_attachments.get(att_id)
                    if not isinstance(meta, dict):
                        raise ServiceError(
                            "Attachment is unavailable in this conversation",
                            status=403,
                            code="conversation_attachment_unavailable",
                        )
                    if not meta.get("sent"):
                        meta["sent"] = True
                        changed = True
                if changed:
                    self.repository.atomic_json(
                        manifest_path,
                        {"conversation_id": conversation_id, "attachments": stored_attachments},
                    )
                conv_attachments = sorted(
                    (
                        dict(meta)
                        for meta in stored_attachments.values()
                        if isinstance(meta, dict) and meta.get("sent")
                    ),
                    key=lambda row: (row.get("created_at") or "", row.get("id") or ""),
                )
            if conv_attachments:
                requested_ids = set(selection.conversation_attachment_ids or [])
                att_store = TeamRoomWorkspace(
                    self.repository.data_dir.resolve(),
                    f"conversation-attachments/{clean_conv}",
                )
                blocks = []
                for meta in conv_attachments:
                    label = (
                        "Conversation attachment"
                        if meta["id"] in requested_ids
                        else "Prior conversation attachment"
                    )
                    header = f"[{label}: {meta['name']} (id={meta['id']})]"
                    try:
                        reader, size = att_store.open_file(f"{meta['id']}/{meta['name']}")
                        with reader:
                            snippet = reader.read(64 * 1024).decode("utf-8")
                            if size > 64 * 1024:
                                snippet += "\n…[truncated]"
                        blocks.append(f"{header}\n{snippet}")
                    except (OSError, UnicodeDecodeError, StoreError):
                        blocks.append(
                            f"{header}\n(Binary file, {meta.get('size_bytes', 0)} bytes, "
                            f"media_type={meta.get('media_type', 'application/octet-stream')})"
                        )
                runner_message = (
                    runner_message.rstrip()
                    + "\n\nConversation-scoped attachments (read-only, bound to this conversation):\n"
                    + "\n\n".join(blocks)
                )

        capabilities = selection.capabilities
        if capabilities is None:
            capabilities = [selection.feature] if selection.feature else []
        custom_page_requested = "custom_page" in capabilities or custom_page_datasets is not None
        if custom_page_requested and not feature_enabled(FEATURE_AGENT_CUSTOM_PAGE):
            raise ServiceError("custom pages are disabled", status=404, code="feature_disabled")
        if ui_assistance is not None and not feature_enabled(FEATURE_UI_CUSTOMIZATION):
            raise ServiceError("UI customization is disabled", status=404, code="feature_disabled")
        if ("custom_page" in capabilities or custom_page_datasets is not None) and (
            context.get("owner_kind") != "personal" or not getattr(trusted_context, "subject", "")
        ):
            raise ServiceError(
                "Custom pages require a verified Personal conversation",
                status=403,
                code="custom_page_personal_required",
            )
        idempotency_key = str(body.get("idempotency_key") or "").strip()
        scope = None
        if custom_page_datasets is not None:
            if not custom_page_datasets or not custom_page_revision:
                raise ServiceError(
                    "invalid custom page scope", status=422, code="custom_page_scope_invalid"
                )
            custom_page_datasets = sorted(set(custom_page_datasets))
            scope = {"datasets": custom_page_datasets, "revision": custom_page_revision}
            if custom_page_schedule:
                scope["schedule_id"] = custom_page_schedule
        if ui_assistance is not None:
            scope = {"ui_assistance": ui_assistance}
        fingerprint = self.repository.conversation_run_fingerprint(body, custom_page_scope=scope)

        def replay_idempotent() -> dict[str, Any] | None:
            if not idempotency_key:
                return None
            existing = self.repository.find_conversation_run_by_idempotency(
                agent_id,
                conversation_id,
                idempotency_key,
            )
            if existing is None:
                return None
            if signed:
                from .conversation_authority import principal_matches

                if not principal_matches(existing, trusted_context):
                    raise ServiceError(
                        "Run identity is unavailable",
                        status=403,
                        code="conversation_owner_forbidden",
                    )
            elif host is not None:
                from .conversation_authority import host_principal_matches

                if not host_principal_matches(existing, host):
                    raise ServiceError(
                        "Run identity is unavailable",
                        status=403,
                        code="conversation_owner_forbidden",
                    )
            if existing.get("request_fingerprint") != fingerprint:
                raise ServiceError(
                    "run idempotency key was already used for different input",
                    status=409,
                    code="run_idempotency_conflict",
                )
            return self._heal_if_stale(existing)

        if idempotency_key:
            replay = replay_idempotent()
            if replay is not None:
                return replay
        key = (str(agent_id), str(conversation_id))
        active_id = self._by_conversation.get(key)
        if active_id and active_id in self._active:
            raise ServiceError(
                "a response is already running for this conversation",
                status=409,
                code="conversation_running",
            )
        # Heal a record left non-terminal by a previous runtime process before
        # accepting a new writer for the same conversation.
        if self.active_run(agent_id, conversation_id) is not None:
            raise ServiceError(
                "a response is already running for this conversation",
                status=409,
                code="conversation_running",
            )
        # This is the only enforcement point. Once accepted, a run is allowed
        # to finish even when its cost pushes the weekly total over 100%.
        if self.analytics is not None and not (
            room_isolated and context.get("owner_kind") == "organization"
        ):
            from ..integrations.accounting_context import accounting_enabled

            if accounting_enabled():
                await self.analytics.require_execution_budget(
                    agent_id,
                    context_id=str(
                        context.get("organization_id")
                        or context.get("payer_organization_id")
                        or "personal"
                    ),
                    conversation_id=str(conversation_id),
                )
            else:
                await self.analytics.require_execution_budget(agent_id)
        # Budget verification yields to the event loop. Another request may
        # have claimed this conversation while it was pending. Recheck before
        # the synchronous record/worker registration critical section below.
        active_id = self._by_conversation.get(key)
        replay = replay_idempotent()
        if replay is not None:
            return replay
        if (active_id and active_id in self._active) or self.active_run(
            agent_id, conversation_id
        ) is not None:
            raise ServiceError(
                "a response is already running for this conversation",
                status=409,
                code="conversation_running",
            )
        from ..repositories.custom_page_locks import ConversationLease, ExecutionLease

        capacity = getattr(self, "capacity", None)
        from ..integrations.run_admission import current_admission

        if (custom_page_schedule is not None or room_isolated) and current_admission() is not None:
            capacity = None
        lease = None if capacity else ExecutionLease(self.repository.data_dir, str(agent_id))
        registered = False
        conversation_lease = None
        try:
            conversation_lease = ConversationLease(
                self.repository.data_dir, str(agent_id), str(conversation_id)
            )
            # Another process may have committed while budget admission waited
            # or between the earlier check and this exclusive conversation lock.
            replay = replay_idempotent()
            if replay is not None:
                return replay
            if self.active_run(agent_id, conversation_id) is not None:
                raise ServiceError(
                    "conversation has an active writer", status=409, code="conversation_running"
                )
            profile = self.repository.live_profile_path(agent_id)
            if profile.is_symlink() or not profile.is_dir():
                raise ServiceError("agent not found", status=404, code="agent_not_found")
            if runtime_updates is not None:
                runtime_updates.require_dispatch()
            require_current_binding()
            if dispatch_guard is not None:
                dispatch_guard()
            mode = self._mode(body)
            timeout_seconds = session_timeout_seconds(body.get("timeout_seconds"))
            now = time.time()
            run_id = execution_id or "run_" + uuid.uuid4().hex
            from .conversation_reasoning import FEATURE, snapshot

            reasoning = (
                snapshot(self, agent_id, conversation_id, model=body.get("model"))
                if feature_enabled(FEATURE) and not room_isolated
                else None
            )
            if reasoning is not None and reasoning["source"] == "conversation":
                from .conversation_reasoning import validate

                config = self.agents.describe_agent(agent_id)["config"]
                await validate(
                    self.agents.llm_router,
                    brain_model(
                        getattr(self.agents, "root_profile", None),
                        body.get("model"),
                        config.get("model"),
                        required=False,
                    ),
                    reasoning["effective_preference"],
                )
                require_current_binding()
            from ..chat_images import snapshot_images

            image_paths = (
                snapshot_images(self.agents._workspace_dir(agent_id), selection.image_paths)
                if selection.image_paths
                else []
            )
            record = {
                "image_paths": image_paths,
                "reasoning": reasoning,
                "custom_page_datasets": custom_page_datasets,
                "custom_page_revision": custom_page_revision,
                "custom_page_action": custom_page_action,
                "custom_page_schedule": custom_page_schedule,
                "ui_assistance": ui_assistance,
                "id": run_id,
                "actor_user_id": (
                    trusted_context.subject if signed else getattr(host, "subject", None)
                ),
                "actor_tenant_id": (
                    trusted_context.tenant_id if signed else getattr(host, "tenant_id", None)
                ),
                "agent_id": str(agent_id),
                "target_agent_id": target_agent_id or None,
                "target_agent_name": target_agent_name or None,
                "conversation_id": str(conversation_id),
                "status": "queued",
                "mode": mode,
                "timeout_seconds": timeout_seconds,
                "created_at": now,
                "started_at": None,
                "ended_at": None,
                "updated_at": now,
                "last_activity_at": now,
                "deadline_at": None,
                "revision": 0,
                "idempotency_key": idempotency_key or None,
                "request_fingerprint": fingerprint,
                "links": {
                    "goal_id": (f"goal:{conversation_id}" if "goal" in capabilities else None),
                    "todo_revision": 0 if "todo" in capabilities else None,
                    "children": {},
                },
                "execution_budget": {
                    "turn_limit": 10
                    if ui_assistance is not None
                    else 20
                    if custom_page_datasets is not None
                    else concurrent_work_max_turns(),
                    "turns_used": 0,
                    "concurrency_limit": max_parallel_agents(),
                    "active_children": 0,
                    "peak_children": 0,
                    "depth_limit": concurrent_work_max_depth(),
                },
                "cancellation": {
                    "requested": False,
                    "children_pending": [],
                    "unknown_in_flight": False,
                },
                "error": None,
                "output": "",
                "usage": {},
                "ownership_context": context,
                "composer_selection": {
                    "schema_version": 1,
                    "feature": selection.feature,
                    "capabilities": list(capabilities),
                },
            }
            if host is not None:
                record["channel_platform"] = host.platform
            payload = dict(body)
            payload["image_paths"] = image_paths
            payload.pop("_agent_maker_principal", None)
            payload.pop("_brain_workspace_principal", None)

            payload.pop("_channel_connect_principal", None)
            if (
                signed
                and not ui_assistance
                and custom_page_datasets is None
                and not custom_page_schedule
            ):
                payload["_agent_maker_principal"] = trusted_context
                if not room_isolated:
                    payload["_brain_workspace_principal"] = trusted_context
            payload.pop("_reasoning_snapshot", None)
            if reasoning is not None:
                payload["_reasoning_snapshot"] = reasoning
            # Host authority is never accepted from the request body.
            payload.pop("_channel_host_authority", None)
            payload.pop("_channel_host_authority_data", None)
            payload.pop("_channel_bot_prompt", None)
            payload.pop("_target_agent_prompt", None)
            payload.pop("target_agent_id", None)
            payload.pop("target_agent_name", None)
            if target_prompt:
                payload["_target_agent_prompt"] = target_prompt
            if target_agent_id:
                payload["target_agent_id"] = target_agent_id
                payload["target_agent_name"] = target_agent_name or target_agent_id
            payload.pop("attachment", None)
            payload.pop("attachments", None)
            payload["input"] = runner_message
            payload["message"] = runner_message
            if selection.capabilities is not None:
                payload["capabilities"] = list(selection.capabilities)
            payload["timeout_seconds"] = timeout_seconds
            payload["run_id"] = run_id
            payload["run_mode"] = mode
            if ui_assistance:
                payload["_ui_assistance"] = ui_assistance
            payload["conversation_id"] = str(conversation_id)
            payload["ownership_context"] = context
            payload.pop("target_agent_id", None)
            payload.pop("target_agent_name", None)
            if target_agent_id:
                payload["target_agent_id"] = target_agent_id
                payload["target_agent_name"] = target_agent_name
            # These fields are host-owned and remain in memory, outside the run
            # record. A channel turn supplies its grant explicitly because it
            # has no signed TrustedRequestContext.
            payload.pop("_xno_data_grant", None)
            payload.pop("_mcp_grant", None)
            if signed:
                payload["_xno_data_grant"] = getattr(trusted_context, "xno_data_grant", "")
                payload["_mcp_grant"] = getattr(trusted_context, "mcp_grant", "")
            if mcp_grant:
                payload["_mcp_grant"] = mcp_grant
            if host is not None:
                payload["_channel_host_authority"] = host
                channel_bot_prompt = str(body.get("_channel_bot_prompt") or "").strip()
                if channel_bot_prompt:
                    payload["_channel_bot_prompt"] = channel_bot_prompt

            if (
                context.get("owner_kind") == "personal"
                and trusted_context is not None
                and not ui_assistance
            ):
                payload["_custom_page_principal"] = trusted_context
            if capacity is not None:
                from ..integrations.run_admission import requires_immediate

                if not room_isolated and not ui_assistance and custom_page_datasets is None:
                    record["queued_input"] = str(body.get("input") or body.get("message") or "")
                # Release the submission lock before the coordinator acquires its
                # dispatch fence. The persisted queued record now owns the slot.
                queued = capacity.enqueue(record, payload, trusted_context, dispatch_guard)
                if room_authorize is not None:
                    self.room_authorizations[run_id] = room_authorize
                if requires_immediate():
                    conversation_lease.close()
                    conversation_lease = None
                    return await capacity.admit_immediate(queued)
                return queued
            self.repository.put_conversation_run(record)
            if room_authorize is not None:
                self.room_authorizations[run_id] = room_authorize
            entry = _ActiveConversationRun(
                run_id,
                str(agent_id),
                str(conversation_id),
                lifecycle_lease=lease,
                conversation_lease=conversation_lease,
            )
            self._active[run_id] = entry
            self._by_conversation[key] = run_id
            task = asyncio.create_task(
                lease.activity.run(self._drive, record, payload), name=f"conversation-run-{run_id}"
            )
            entry.task = task
            task.add_done_callback(lambda _task, rid=run_id: self._deregister(rid))
            registered = True
            return dict(record)
        finally:
            if not registered:
                if lease is not None:
                    lease.close()
                if conversation_lease is not None:
                    conversation_lease.close()

    def get_run(self, agent_id: str, conversation_id: str, run_id: str) -> dict[str, Any]:
        return self._heal_if_stale(
            self.repository.get_conversation_run(agent_id, conversation_id, run_id)
        )

    def list_runs(
        self, agent_id: str, conversation_id: str, limit: int = 20, cursor: str = ""
    ) -> dict[str, Any]:
        if not 1 <= limit <= 100:
            raise ServiceError("limit must be between 1 and 100", status=422)
        before = None
        if cursor:
            try:
                if len(cursor) > 2048:
                    raise ValueError()
                scope_agent, scope_session, created, run_id = json.loads(
                    base64.urlsafe_b64decode(cursor).decode()
                )
                if (scope_agent, scope_session) != (agent_id, conversation_id):
                    raise ValueError()
                before = (float(created), str(run_id))
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ServiceError("invalid run history cursor", status=422) from exc
        records = self.repository.list_conversation_runs(
            agent_id, conversation_id, limit=limit, before=before
        )
        fields = (
            "id",
            "agent_id",
            "conversation_id",
            "status",
            "mode",
            "timeout_seconds",
            "created_at",
            "started_at",
            "ended_at",
            "revision",
            "capacity",
        )
        runs = []
        for record in records:
            item = {key: record.get(key) for key in fields}
            item["error"] = conversation_failure(record["error"]) if record.get("error") else None
            item["user_message_id"] = record.get("user_message_id")
            item["children"] = self._public_children(record)
            runs.append(item)
        next_cursor = None
        if len(records) == limit:
            last = records[-1]
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    [agent_id, conversation_id, last.get("created_at") or 0, last["id"]]
                ).encode()
            ).decode()
        return {"runs": runs, "next_cursor": next_cursor}

    @staticmethod
    def _public_children(record: Mapping[str, Any]) -> list[dict[str, Any]]:
        links = record.get("links")
        if not isinstance(links, Mapping):
            return []
        raw_children = links.get("children")
        if not isinstance(raw_children, Mapping):
            return []

        def _sort_key(item: Mapping[str, Any]) -> tuple[int, float, str]:
            idx = item.get("task_index")
            task_order = idx if isinstance(idx, int) else 999_999
            return (task_order, float(item.get("updated_at") or 0), str(item.get("id") or ""))

        children: list[dict[str, Any]] = []
        for child in sorted(
            (v for v in raw_children.values() if isinstance(v, Mapping)),
            key=_sort_key,
        ):
            started_at = child.get("started_at")
            ended_at = child.get("ended_at")
            updated_at = child.get("updated_at")
            duration_seconds: float | None = None
            if isinstance(started_at, (int, float)):
                end_ref = (
                    ended_at
                    if isinstance(ended_at, (int, float))
                    else (updated_at if isinstance(updated_at, (int, float)) else None)
                )
                if end_ref is not None:
                    duration_seconds = round(max(0.0, float(end_ref) - float(started_at)), 2)
            children.append(
                {
                    "child_run_id": str(child.get("id") or ""),
                    "agent_id": child.get("agent_id") or child.get("subagent_id"),
                    "subagent_id": child.get("subagent_id"),
                    "child_session_id": child.get("child_session_id"),
                    "status": child.get("status"),
                    "task_index": child.get("task_index"),
                    "depth": child.get("depth"),
                    "goal": child.get("goal"),
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "updated_at": updated_at,
                    "duration_seconds": duration_seconds,
                    "summary": child.get("summary"),
                    "error": conversation_failure(child["error"]) if child.get("error") else None,
                    "tool_count": int(child.get("tool_count") or 0),
                    "last_tool": child.get("last_tool"),
                    "handoff_label": child.get("handoff_label"),
                    "api_calls": child.get("api_calls"),
                    "input_tokens": child.get("input_tokens"),
                    "output_tokens": child.get("output_tokens"),
                    "reasoning_tokens": child.get("reasoning_tokens"),
                    "files_read": list(child["files_read"])
                    if isinstance(child.get("files_read"), list)
                    else [],
                    "files_written": list(child["files_written"])
                    if isinstance(child.get("files_written"), list)
                    else [],
                }
            )
        return children

    def _bind_child_session_context(
        self,
        record: Mapping[str, Any],
        child_session_id: str,
        *,
        child_agent_id: str | None = None,
    ) -> None:
        if not child_session_id:
            return
        agent_id = str(record.get("agent_id") or "").strip()
        parent_id = str(record.get("conversation_id") or "").strip()
        if not agent_id or not parent_id:
            return
        try:
            profile = self.repository.live_profile_path(agent_id)
        except StoreError:
            return
        if not profile.is_dir():
            return
        parent_ctx: dict[str, Any] | None = None
        try:
            parent_ctx = self.repository.get_conversation_context(profile, parent_id)
        except StoreError:
            parent_ctx = None
        actor = ""
        tenant = ""
        base: dict[str, Any] = {}
        if isinstance(parent_ctx, Mapping) and parent_ctx.get("actor_user_id"):
            actor = str(parent_ctx.get("actor_user_id") or "")
            tenant = str(parent_ctx.get("actor_tenant_id") or "")
            for field_name in ConversationOwnershipContext.model_fields:
                if field_name in parent_ctx:
                    base[field_name] = parent_ctx.get(field_name)
            for extra in ("team_id", "channel_platform"):
                if parent_ctx.get(extra) is not None:
                    base[extra] = parent_ctx.get(extra)
        elif record.get("actor_user_id"):
            actor = str(record.get("actor_user_id") or "")
            tenant = str(record.get("actor_tenant_id") or "")
            ownership = record.get("ownership_context")
            if isinstance(ownership, Mapping):
                base.update(dict(ownership))
            if record.get("channel_platform"):
                base["channel_platform"] = record.get("channel_platform")
        if not actor:
            return
        target_agent_id = str(child_agent_id or "").strip() or agent_id
        target_profile = profile
        if target_agent_id != agent_id:
            try:
                candidate_profile = self.repository.live_profile_path(target_agent_id)
            except StoreError:
                candidate_profile = None
            if candidate_profile is not None and candidate_profile.is_dir():
                target_profile = candidate_profile
            else:
                target_agent_id = agent_id
        child_record = {
            **base,
            "conversation_id": child_session_id,
            "agent_id": target_agent_id,
            "actor_user_id": actor,
            "actor_tenant_id": tenant,
            "parent_conversation_id": parent_id,
            "parent_run_id": str(record.get("id") or ""),
            "executor_workspace_id": None,
            "created_at": iso(),
            "legacy_backfill": False,
        }
        try:
            self.repository.create_conversation_context(target_profile, child_record)
        except StoreError as error:
            if error.code != "conversation_context_exists":
                raise

    def active_run(self, agent_id: str, conversation_id: str) -> dict[str, Any] | None:
        for record in self.repository.list_conversation_runs(agent_id, conversation_id, limit=20):
            current = self._heal_if_stale(record)
            if current.get("status") not in TERMINAL_STATUSES:
                return current
        return None

    async def cancel_run(self, agent_id: str, conversation_id: str, run_id: str) -> dict[str, Any]:
        record = self.get_run(agent_id, conversation_id, run_id)
        if record.get("status") in TERMINAL_STATUSES:
            raise ServiceError("run has already finished", status=409, code="run_already_finished")
        entry = self._active.get(run_id)
        capacity = getattr(self, "capacity", None)
        if entry is None and capacity is not None and capacity.store.is_waiting(run_id):
            return await capacity.cancel(record)
        if entry is None or entry.agent_id != agent_id or entry.conversation_id != conversation_id:
            from ..repositories.custom_page_locks import execution_active

            if execution_active(self.repository.data_dir, agent_id):
                raise ServiceError(
                    "run belongs to another live executor",
                    status=409,
                    code="run_executor_unavailable",
                )
            return self._mark_terminal(record, "cancelled", "run is no longer attached to a worker")

        def request_cancellation(current: dict[str, Any]) -> dict[str, Any]:
            links = dict(current.get("links") or {})
            children = dict(links.get("children") or {})
            pending = [
                child_id
                for child_id, child in children.items()
                if isinstance(child, Mapping)
                and str(child.get("status") or "") in {"pending", "running"}
            ]
            current["cancellation"] = {
                "requested": True,
                "requested_at": time.time(),
                "children_pending": pending,
                "unknown_in_flight": bool(pending),
            }
            return current

        self.repository.mutate_conversation_run(
            agent_id,
            conversation_id,
            run_id,
            request_cancellation,
        )
        if entry.task and not entry.task.done():
            entry.task.cancel()
            with suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(entry.task), timeout=10)
        return self.get_run(agent_id, conversation_id, run_id)

    async def cancel_child_run(
        self,
        agent_id: str,
        conversation_id: str,
        run_id: str,
        child_run_id: str,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        expected_revision = int(body.get("expected_revision") or 0)
        idempotency_key = str(body.get("idempotency_key") or "")
        subagent_id = ""
        replayed = False

        def mutate(current: dict[str, Any]) -> dict[str, Any]:
            nonlocal subagent_id, replayed
            receipts = dict(current.get("child_cancel_receipts") or {})
            fingerprint = f"{child_run_id}:{expected_revision}"
            receipt = receipts.get(idempotency_key)
            if isinstance(receipt, Mapping):
                if receipt.get("fingerprint") != fingerprint:
                    raise ServiceError(
                        "child cancellation idempotency key was reused",
                        status=409,
                        code="child_cancel_idempotency_conflict",
                    )
                replayed = True
                return current
            links = dict(current.get("links") or {})
            children = dict(links.get("children") or {})
            child = dict(children.get(child_run_id) or {})
            if not child:
                raise ServiceError("child run not found", status=404, code="child_run_not_found")
            revision = int(child.get("revision") or 0)
            if revision != expected_revision:
                raise ServiceError(
                    "child run revision changed; reconcile before cancelling",
                    status=409,
                    code="child_run_revision_conflict",
                )
            if str(child.get("status") or "") in {
                "completed",
                "failed",
                "cancelled",
                "error",
                "timeout",
                "interrupted",
            }:
                raise ServiceError(
                    "child run has already finished",
                    status=409,
                    code="child_run_already_finished",
                )
            subagent_id = str(child.get("subagent_id") or "")
            child["status"] = "cancellation_pending"
            child["revision"] = revision + 1
            child["cancellation_requested_at"] = time.time()
            children[child_run_id] = child
            links["children"] = children
            current["links"] = links
            receipts[idempotency_key] = {
                "fingerprint": fingerprint,
                "child_revision": revision + 1,
            }
            current["child_cancel_receipts"] = receipts
            current["updated_at"] = time.time()
            return current

        updated = self.repository.mutate_conversation_run(
            agent_id,
            conversation_id,
            run_id,
            mutate,
        )
        if not replayed and subagent_id:
            stopped = await self.agents.stop_child_run(run_id, subagent_id)
            if not stopped:

                def mark_unknown(current: dict[str, Any]) -> dict[str, Any]:
                    links = dict(current.get("links") or {})
                    children = dict(links.get("children") or {})
                    child = dict(children.get(child_run_id) or {})
                    child["status"] = "unknown"
                    child["unknown_in_flight"] = True
                    children[child_run_id] = child
                    links["children"] = children
                    current["links"] = links
                    return current

                updated = self.repository.mutate_conversation_run(
                    agent_id,
                    conversation_id,
                    run_id,
                    mark_unknown,
                )
        return updated

    def update_todo(
        self,
        agent_id: str,
        conversation_id: str,
        run_id: str,
        todo_id: str,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        expected_revision = int(body.get("expected_revision") or 0)
        idempotency_key = str(body.get("idempotency_key") or "")
        status = str(body.get("status") or "")
        evidence = body.get("evidence")

        def mutate(current: dict[str, Any]) -> dict[str, Any]:
            receipts = dict(current.get("todo_update_receipts") or {})
            fingerprint = json.dumps(
                {
                    "todo_id": todo_id,
                    "expected_revision": expected_revision,
                    "status": status,
                    "evidence": evidence,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            receipt = receipts.get(idempotency_key)
            if isinstance(receipt, Mapping):
                if receipt.get("fingerprint") != fingerprint:
                    raise ServiceError(
                        "todo update idempotency key was reused",
                        status=409,
                        code="todo_idempotency_conflict",
                    )
                return current
            links = dict(current.get("links") or {})
            revision = int(links.get("todo_revision") or 0)
            if revision != expected_revision:
                raise ServiceError(
                    "todo revision changed; reconcile before updating",
                    status=409,
                    code="todo_revision_conflict",
                )
            todos = [dict(item) for item in list(links.get("todos") or [])]
            selected = next((item for item in todos if str(item.get("id")) == todo_id), None)
            if selected is None:
                raise ServiceError("todo not found", status=404, code="todo_not_found")
            next_revision = revision + 1
            selected["status"] = status
            selected["revision"] = next_revision
            if evidence is not None:
                selected["evidence"] = str(evidence)
            links["todo_revision"] = next_revision
            links["todos"] = todos
            current["links"] = links
            receipts[idempotency_key] = {
                "fingerprint": fingerprint,
                "revision": next_revision,
            }
            current["todo_update_receipts"] = receipts
            current["updated_at"] = time.time()
            return current

        return self.repository.mutate_conversation_run(
            agent_id,
            conversation_id,
            run_id,
            mutate,
        )

    async def events(
        self,
        agent_id: str,
        conversation_id: str,
        run_id: str,
        after: int = 0,
    ) -> AsyncIterator[dict[str, Any]]:
        cursor = max(0, int(after or 0))
        while True:
            record = self.get_run(agent_id, conversation_id, run_id)
            pending = self.repository.list_conversation_run_events(
                agent_id,
                conversation_id,
                run_id,
                cursor,
            )
            for event in pending:
                cursor = max(cursor, int(event.get("sequence") or 0))
                yield event
            if record.get("status") in TERMINAL_STATUSES and cursor >= int(
                record.get("revision") or 0
            ):
                return
            entry = self._active.get(run_id)
            if entry is None:
                await asyncio.sleep(0.25)
                continue
            entry.changed.clear()
            try:
                await asyncio.wait_for(entry.changed.wait(), timeout=1.0)
            except TimeoutError:
                pass

    async def legacy_stream(
        self,
        agent_id: str,
        conversation_id: str,
        body: Mapping[str, Any],
        *,
        ownership_context: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[bytes]:
        record = await self.start_run(
            agent_id,
            conversation_id,
            body,
            ownership_context=ownership_context,
        )
        async for event in self.events(agent_id, conversation_id, str(record["id"])):
            yield self._sse(event)
        yield b"data: [DONE]\n\n"

    async def shutdown(self) -> None:
        tasks = [
            entry.task for entry in self._active.values() if entry.task and not entry.task.done()
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task

    def registry_entry(self, run_id: str) -> _ActiveConversationRun | None:
        return self._active.get(run_id)

    @staticmethod
    def _mode(body: Mapping[str, Any]) -> str:
        requested = str(body.get("run_mode") or "auto").strip().lower()
        if requested in {"interactive", "background"}:
            return requested
        message = str(body.get("input") or body.get("message") or "")
        return "background" if BACKGROUND_HINT.search(message) else "interactive"

    async def _drive(self, initial: Mapping[str, Any], body: Mapping[str, Any]) -> None:
        record = self.repository.get_conversation_run(
            initial["agent_id"], initial["conversation_id"], initial["id"]
        )
        if record.get("status") in TERMINAL_STATUSES:
            return
        run_id = str(record["id"])
        try:
            if body.get("_room_isolated"):
                if (record.get("ownership_context") or {}).get("owner_kind") == "organization":
                    from ..integrations.accounting_context import accounting_enabled
                    from ..integrations.organization_funding import funding_for

                    authorize = self.room_authorizations.get(run_id)
                    if (
                        authorize is None
                        or not accounting_enabled()
                        or not funding_for(record["conversation_id"])
                    ):
                        raise ServiceError(
                            "Organization room authority unavailable",
                            status=403,
                            code="organization_execution_revoked",
                        )
                    await authorize()
                    body = {**body, "_room_authorize": authorize}
            async with AsyncExitStack() as scope:
                if initial.get("ui_assistance") or initial.get("custom_page_datasets") is not None:
                    await scope.enter_async_context(
                        asyncio.timeout(int(initial["timeout_seconds"]))
                    )
                buffer = ""
                async for chunk in self.agents.chat_stream(record["agent_id"], body):
                    buffer += chunk.decode("utf-8", errors="replace")
                    frames, buffer = self._frames(buffer)
                    for frame in frames:
                        event = self._parse_frame(frame)
                        if event is None:
                            continue
                        record = self._append(record, event)
                if buffer.strip():
                    event = self._parse_frame(buffer)
                    if event is not None:
                        record = self._append(record, event)
                if record.get("status") not in TERMINAL_STATUSES:
                    self._mark_terminal(record, "failed", "run ended without a completion event")
        except TimeoutError as error:
            if initial.get("ui_assistance"):
                self._mark_terminal(record, "timed_out", "layout assistance deadline exceeded")
            elif initial.get("custom_page_datasets") is not None:
                self._mark_terminal(record, "timed_out", "custom page action deadline exceeded")
            else:
                self._mark_terminal(record, "failed", str(error) or "conversation run failed")
        except asyncio.CancelledError:
            if record.get("status") not in TERMINAL_STATUSES:
                self._mark_terminal(record, "cancelled", "run cancelled")
            raise
        except Exception as error:
            message = str(error) or "conversation run failed"
            if body.get("_room_isolated"):
                message = getattr(error, "code", "room_execution_failed")
            self._mark_terminal(record, "failed", message)
        finally:
            self.room_authorizations.pop(run_id, None)
            entry = self._active.get(run_id)
            if entry is not None:
                entry.changed.set()
            from ..integrations.xno_data_tools import release_grant

            await release_grant(
                str(initial["conversation_id"]), str(initial["id"]), body.get("_xno_data_grant")
            )

    def _append(self, record: Mapping[str, Any], event: Mapping[str, Any]) -> dict[str, Any]:
        now = time.time()
        latest = self.repository.get_conversation_run(
            record["agent_id"], record["conversation_id"], record["id"]
        )
        record = {**dict(record), **latest}
        if record.get("status") in TERMINAL_STATUSES:
            return dict(record)
        payload = (
            dict(event.get("data") or {})
            if isinstance(event.get("data"), Mapping)
            else event.get("data")
        )
        event_name = str(
            (payload.get("event") if isinstance(payload, Mapping) else None)
            or event.get("event")
            or "message"
        )
        if event_name == "error":
            detail = payload
            for _ in range(5):
                if not isinstance(detail, Mapping):
                    break
                detail = detail.get("message") or detail.get("error") or detail.get("detail")
            payload = {
                "event": "run.failed",
                "run_id": record["id"],
                "timestamp": now,
                "message": conversation_failure(detail),
            }
            event_name = "run.failed"
        if (
            event_name in {"run.failed", "run.completed", "run.cancelled"}
            and record.get("status") in TERMINAL_STATUSES
        ):
            return dict(record)
        next_record = dict(record)
        if isinstance(payload, dict) and event_name in {
            "run.capacity_waiting",
            "run.capacity_admitted",
        }:
            if record.get("status") in TERMINAL_STATUSES:
                return dict(record)
            next_record["capacity"] = dict(payload["capacity"])
        elif isinstance(payload, dict) and event_name == "run.started":
            started = float(payload.get("timestamp") or now)
            next_record.update(
                {
                    "status": "running",
                    "started_at": started,
                    "deadline_at": started + int(next_record["timeout_seconds"]),
                }
            )
            payload.update(
                {
                    "durable": True,
                    "run_mode": next_record["mode"],
                    "timeout_seconds": next_record["timeout_seconds"],
                    "deadline_at": next_record["deadline_at"],
                    "ownership_context": next_record.get("ownership_context") or {},
                }
            )
        elif isinstance(payload, Mapping) and event_name == "reasoning.resolved":
            next_record["reasoning"] = {
                **(next_record.get("reasoning") or {}),
                "effective_effort": payload.get("effective_effort"),
                "model": payload.get("model"),
            }
        elif isinstance(payload, Mapping) and event_name == "run.completed":
            next_record.update(
                {
                    "status": "completed",
                    "output": str(payload.get("output") or ""),
                    "usage": dict(payload.get("usage") or {}),
                    "ended_at": float(payload.get("timestamp") or now),
                }
            )
        elif isinstance(payload, Mapping) and event_name == "run.cancelled":
            cancellation = dict(next_record.get("cancellation") or {})
            cancellation["requested"] = True
            cancellation["unknown_in_flight"] = bool(cancellation.get("children_pending"))
            next_record.update(
                {
                    "status": "cancelled",
                    "ended_at": float(payload.get("timestamp") or now),
                    "cancellation": cancellation,
                }
            )
        elif isinstance(payload, Mapping) and event_name == "run.failed":
            message = conversation_failure(payload.get("message"))
            payload = {**payload, "message": message}
            next_record.update(
                {
                    "status": "timed_out" if "timed out" in message.lower() else "failed",
                    "error": message,
                    "ended_at": float(payload.get("timestamp") or now),
                }
            )
        if isinstance(payload, Mapping):
            links = dict(next_record.get("links") or {})
            if event_name == "todo.updated":
                todo_revision = int(links.get("todo_revision") or 0) + 1
                links["todo_revision"] = todo_revision
                links["todos"] = []
                for item in list(payload.get("todos") or []):
                    if not isinstance(item, Mapping):
                        continue
                    todo = {**dict(item), "revision": todo_revision}
                    if todo.get("status") == "in_progress":
                        todo["status"] = "running"
                    links["todos"].append(todo)
                payload["todo_revision"] = todo_revision
            elif event_name == "goal.updated":
                links["goal"] = dict(payload.get("goal") or {})
            elif event_name.startswith("delegation.worker."):
                children = dict(links.get("children") or {})
                child_id = str(payload.get("child_run_id") or "")
                event_timestamp = float(payload.get("timestamp") or now)
                raw_child_session = str(payload.get("child_session_id") or "").strip()
                if child_id:
                    previous = dict(children.get(child_id) or {})
                    child_session_id = (
                        raw_child_session or str(previous.get("child_session_id") or "").strip()
                    )
                    state = {
                        "delegation.worker.queued": "pending",
                        "delegation.worker.started": "running",
                        "delegation.worker.completed": str(payload.get("status") or "completed"),
                    }.get(event_name, previous.get("status") or "running")
                    started_at = previous.get("started_at")
                    if started_at is None and event_name in {
                        "delegation.worker.started",
                        "delegation.worker.activity",
                        "delegation.worker.text",
                        "delegation.worker.completed",
                    }:
                        started_at = event_timestamp
                    ended_at = (
                        event_timestamp
                        if event_name == "delegation.worker.completed"
                        else previous.get("ended_at")
                    )
                    if "tool_count" in payload and payload.get("tool_count") is not None:
                        tool_count = int(payload.get("tool_count") or 0)
                    else:
                        tool_count = int(previous.get("tool_count") or 0) + (
                            1
                            if event_name == "delegation.worker.activity" and payload.get("tool")
                            else 0
                        )
                    child = {
                        **previous,
                        "id": child_id,
                        "revision": int(previous.get("revision") or 0) + 1,
                        "parent_run_id": next_record["id"],
                        "status": state,
                        "task_index": (
                            payload["task_index"]
                            if payload.get("task_index") is not None
                            else previous.get("task_index")
                        ),
                        "subagent_id": payload.get("subagent_id") or previous.get("subagent_id"),
                        "agent_id": (
                            payload.get("agent_id")
                            or payload.get("subagent_id")
                            or previous.get("agent_id")
                        ),
                        "child_session_id": child_session_id or None,
                        "depth": (
                            payload["depth"]
                            if payload.get("depth") is not None
                            else previous.get("depth")
                        ),
                        "goal": payload.get("goal") or previous.get("goal"),
                        "started_at": started_at,
                        "ended_at": ended_at,
                        "updated_at": event_timestamp,
                        "tool_count": tool_count,
                        "last_tool": (
                            payload.get("last_tool")
                            or payload.get("tool")
                            or previous.get("last_tool")
                        ),
                        "handoff_label": (
                            payload.get("handoff_label") or previous.get("handoff_label")
                        ),
                    }
                    for field_name in (
                        "todo_id",
                        "expected_todo_revision",
                        "summary",
                        "error",
                        "api_calls",
                        "input_tokens",
                        "output_tokens",
                        "reasoning_tokens",
                        "files_read",
                        "files_written",
                    ):
                        if field_name in payload:
                            child[field_name] = payload.get(field_name)
                    children[child_id] = child
                    links["children"] = children
                    raw_child_session = child_session_id
                if raw_child_session:
                    # Persist child session ownership before exposing worker events to SSE streams.
                    child_agent = (
                        str(payload.get("agent_id") or "").strip()
                        or (
                            str(children[child_id].get("agent_id") or "").strip()
                            if child_id and child_id in children
                            else ""
                        )
                        or None
                    )
                    self._bind_child_session_context(
                        next_record,
                        raw_child_session,
                        child_agent_id=child_agent,
                    )
            elif event_name == "execution.budget.updated":
                budget = dict(next_record.get("execution_budget") or {})
                budget["turns_used"] = int(payload.get("turns_used") or 0)
                budget["turn_limit"] = int(payload.get("turn_limit") or 0)
                next_record["execution_budget"] = budget
            elif event_name == "execution.concurrency.updated":
                budget = dict(next_record.get("execution_budget") or {})
                budget["active_children"] = int(payload.get("active_children") or 0)
                budget["peak_children"] = max(
                    int(budget.get("peak_children") or 0),
                    int(payload.get("peak_children") or 0),
                )
                next_record["execution_budget"] = budget
            next_record["links"] = links
        stored = self.repository.append_conversation_run_event(
            next_record["agent_id"],
            next_record["conversation_id"],
            next_record["id"],
            {"event": str(event.get("event") or "message"), "data": payload},
        )
        next_record.update(
            {
                "revision": int(stored["sequence"]),
                "updated_at": now,
                "last_activity_at": now,
            }
        )
        self.repository.put_conversation_run(next_record)
        entry = self._active.get(str(next_record["id"]))
        if entry is not None:
            entry.changed.set()
        return next_record

    def _mark_terminal(
        self, record: Mapping[str, Any], status: str, message: str
    ) -> dict[str, Any]:
        event_name = "run.cancelled" if status == "cancelled" else "run.failed"
        payload: dict[str, Any] = {
            "event": event_name,
            "run_id": record["id"],
            "timestamp": time.time(),
        }
        if event_name == "run.failed":
            payload["message"] = message
        updated = self._append(record, {"event": "message", "data": payload})
        if status == "timed_out":
            updated["status"] = "timed_out"
            self.repository.put_conversation_run(updated)
        return updated

    def _heal_if_stale(self, record: Mapping[str, Any]) -> dict[str, Any]:
        current = dict(record)
        if current.get("status") in TERMINAL_STATUSES or str(current.get("id")) in self._active:
            return current
        capacity = getattr(self, "capacity", None)
        if capacity is not None and capacity.store.is_waiting(str(current["id"])):
            return current
        from ..repositories.custom_page_locks import execution_active

        # Absence from this process is not evidence that another Runtime process
        # or an engine executor thread has stopped. Conservatively wait for the
        # agent's execution fence before repairing abandoned nonterminal records.
        if execution_active(self.repository.data_dir, str(current["agent_id"])):
            return current
        from ..repositories.base import StoreError
        from ..repositories.runtime_update_gate import WorkspaceActivity

        try:
            with WorkspaceActivity(self.repository.data_dir):
                # The caller may have read this record before the run finished.
                latest = self.repository.get_conversation_run(
                    str(current["agent_id"]), str(current["conversation_id"]), str(current["id"])
                )
                if latest.get("status") in TERMINAL_STATUSES:
                    return latest
                return self._mark_terminal(current, "failed", "run interrupted by runtime restart")
        except StoreError as error:
            if error.code in {"runtime_update_maintenance", "workspace_rebalance_maintenance"}:
                return current
            raise

    def _deregister(self, run_id: str) -> None:
        self.room_authorizations.pop(run_id, None)
        entry = self._active.pop(run_id, None)
        if entry is not None:
            if entry.conversation_lease is not None:
                entry.conversation_lease.close()
            if entry.lifecycle_lease is not None:
                entry.lifecycle_lease.close()
            key = (entry.agent_id, entry.conversation_id)
            if self._by_conversation.get(key) == run_id:
                self._by_conversation.pop(key, None)

    @staticmethod
    def _frames(buffer: str) -> tuple[list[str], str]:
        frames: list[str] = []
        while True:
            match = re.search(r"\r?\n\r?\n", buffer)
            if match is None:
                return frames, buffer
            frames.append(buffer[: match.start()])
            buffer = buffer[match.end() :]

    @staticmethod
    def _parse_frame(frame: str) -> dict[str, Any] | None:
        event_name = "message"
        data_lines: list[str] = []
        for raw_line in frame.splitlines():
            if raw_line.startswith("event:"):
                event_name = raw_line[6:].strip() or "message"
            elif raw_line.startswith("data:"):
                data_lines.append(raw_line[5:].lstrip())
        if not data_lines:
            return None
        raw_data = "\n".join(data_lines)
        if raw_data == "[DONE]":
            return None
        try:
            data: Any = json.loads(raw_data)
        except json.JSONDecodeError:
            data = raw_data
        return {"event": event_name, "data": data}

    @staticmethod
    def _sse(event: Mapping[str, Any]) -> bytes:
        sequence = int(event.get("sequence") or 0)
        name = str(event.get("event") or "message")
        data = json.dumps(event.get("data"), ensure_ascii=False, separators=(",", ":"))
        return f"id: {sequence}\nevent: {name}\ndata: {data}\n\n".encode()
