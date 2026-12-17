"""Conversation preparation and embedded Hermes runner methods."""

import asyncio
import copy
import hashlib
import logging
import re
import sqlite3
import sys
import threading
import uuid
from contextlib import nullcontext
from typing import ClassVar

from pydantic import ValidationError

from xnobrain.integrations.conversation_tools import ConversationToolCallbacks
from xnobrain.models.conversations import ChatRequest
from xnobrain.runtime_limits import max_parallel_agents, session_timeout_seconds

from ..feature_flags import (
    FEATURE_AGENT_CHANNELS,
    FEATURE_AGENT_CUSTOM_PAGE,
    FEATURE_UI_CUSTOMIZATION,
)
from ..feature_flags import (
    enabled as feature_enabled,
)
from .hermes_support import (
    BRAIN_AGENT_ID,
    LLM_ROUTER_DEFAULT_MODEL,
    MAX_TEXT_CHARS,
    AgentAPIError,
    Any,
    LLMRouterAPIError,
    Mapping,
    Path,
    json,
    time,
)
from .kanban_workers import WORKER_CLI_ARGV
from .llm_router_support import brain_model, inherits_model

# Hermes prints a notice on stdout whenever it repairs a tool name. The router
# tool codec restores its own xno_ aliases through that hook, so these notices
# are expected, carry internal alias ids, and must not reach the answer.
_ALIAS_REPAIR_NOTICE = re.compile(
    r"^[^\n]*\U0001f527 Auto-repaired tool name: 'xno_[0-9a-f]{24}' -> '[^'\n]+'[ \t]*$\n?",
    re.MULTILINE,
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CLI_WARNING_LINE_RE = re.compile(
    r"^[ \t]*(?:"
    r"\u26a0\ufe0f?\s*[^\n]*"
    r"|(?:WARNING|Warning|DeprecationWarning|UserWarning|FutureWarning|RuntimeWarning)\s*:[^\n]*"
    r"|\[(?:mcp|hermes|cli)\]\s*(?:warning|notice)\s*:?[^\n]*"
    r"|[│┌└├]\s*(?:Warning|WARN)\b[^\n]*"
    r")[ \t]*$\n?",
    re.MULTILINE,
)
_CHANNEL_BOT_TURN_CONTEXT_HEADER = (
    "[Hướng dẫn bắt buộc của bot — áp dụng cho câu trả lời này, "
    "kể cả khi các câu trả lời trước chưa làm đúng]"
)
_CHANNEL_BOT_TURN_CONTEXT_MARKER = f"\n\n{_CHANNEL_BOT_TURN_CONTEXT_HEADER}"


def _strip_channel_bot_turn_context(messages: Any) -> Any:
    """Remove historical channel-bot user-message injections before replay."""
    if not isinstance(messages, list):
        return messages
    cleaned: list[Any] = []
    for message in messages:
        if not isinstance(message, Mapping):
            cleaned.append(message)
            continue
        api_content = message.get("api_content")
        if not isinstance(api_content, str) or _CHANNEL_BOT_TURN_CONTEXT_MARKER not in api_content:
            cleaned.append(message)
            continue
        prefix = api_content.split(_CHANNEL_BOT_TURN_CONTEXT_MARKER, 1)[0]
        updated = dict(message)
        if updated.get("content") == prefix:
            updated.pop("api_content", None)
        else:
            updated["api_content"] = prefix
        cleaned.append(updated)
    return cleaned


def _install_channel_bot_history_filter(session_db: Any) -> None:
    """Ensure every session-DB history reload drops historical bot notes."""
    if session_db is None:
        return
    cls = type(session_db)
    original = getattr(cls, "get_messages_as_conversation", None)
    if not callable(original) or getattr(original, "_xnobrain_channel_bot_filter", False):
        return

    def get_messages_as_conversation(self, *args: Any, **kwargs: Any) -> Any:
        return _strip_channel_bot_turn_context(original(self, *args, **kwargs))

    get_messages_as_conversation._xnobrain_channel_bot_filter = True
    cls.get_messages_as_conversation = get_messages_as_conversation


def strip_tool_alias_notices(text: str) -> str:
    return _ALIAS_REPAIR_NOTICE.sub("", text)


def sanitize_cli_output(text: str) -> tuple[str, bool]:
    """Strip ANSI codes, alias-repair notices, and raw CLI warning banners."""
    raw = str(text or "")
    cleaned = _ANSI_ESCAPE_RE.sub("", raw)
    cleaned = strip_tool_alias_notices(cleaned)
    after_warnings, n_warnings = _CLI_WARNING_LINE_RE.subn("", cleaned)
    had_warnings = n_warnings > 0
    return after_warnings.strip(), had_warnings


def final_answer(output: str, messages: list[Mapping[str, Any]]) -> str:
    """Drop the console notices and diffs the CLI prints before its answer.

    The recorded assistant message is used only when the captured output ends
    with it, so an answer that cannot be matched is returned as captured.
    """
    captured = strip_tool_alias_notices(output).strip()
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        answer = content.strip() if isinstance(content, str) else ""
        if answer and captured.replace("\r\n", "\n").endswith(answer.replace("\r\n", "\n")):
            return answer
        break
    return captured


def _latest_session_message_id(db_path: Path, session_id: str) -> int:
    """Return the highest persisted message id for ``session_id`` (0 if empty)."""
    if not db_path.is_file():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return 0
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def _stamp_turn_speaker_metadata(
    db_path: Path,
    session_id: str,
    after_id: int,
    agent_id: str,
    agent_name: str,
) -> None:
    """Record the responding agent on newly persisted assistant rows in a shared thread."""
    if not agent_id or not db_path.is_file():
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error:
        return
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "display_metadata" not in cols:
            return
        rows = conn.execute(
            "SELECT id, display_metadata FROM messages WHERE session_id = ? AND id > ? AND role = 'assistant'",
            (session_id, after_id),
        ).fetchall()
        if not rows:
            return
        for row_id, raw_meta in rows:
            meta: dict[str, Any] = {}
            if isinstance(raw_meta, str) and raw_meta.strip():
                try:
                    parsed = json.loads(raw_meta)
                    if isinstance(parsed, dict):
                        meta = parsed
                except ValueError:
                    pass
            meta["agent_id"] = agent_id
            meta["agent_name"] = agent_name or agent_id
            conn.execute(
                "UPDATE messages SET display_metadata = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), row_id),
            )
        conn.commit()
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning(
            "Failed to stamp speaker metadata for session %s (%s): %s",
            session_id,
            agent_id,
            exc,
        )
        return
    finally:
        conn.close()


def _annotate_shared_history(
    db_path: Path,
    session_id: str,
    history: list[dict[str, Any]],
    current_agent_id: str,
    host_agent_id: str = BRAIN_AGENT_ID,
) -> list[dict[str, Any]]:
    """Prefix assistant turns written by other agents so the active speaker sees who said what.

    Turns without a recorded speaker belong to the agent hosting the thread.
    That is Brain in a shared thread, and the agent itself in its own thread.
    """
    if not history or not db_path.is_file():
        return history
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return history
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
        where = "session_id = ? AND role = 'assistant'"
        if "compacted" in cols:
            where += " AND COALESCE(compacted, 0) = 0"
        has_display_metadata = "display_metadata" in cols
        select_cols = "content, display_metadata" if has_display_metadata else "content, NULL"
        rows = conn.execute(
            f"SELECT {select_cols} FROM messages WHERE {where} ORDER BY id ASC",
            (session_id,),
        ).fetchall()
    except sqlite3.Error:
        return history
    finally:
        conn.close()

    attributed: list[tuple[str, str, str]] = []
    for raw_content, raw_meta in rows:
        if not isinstance(raw_content, str) or not raw_content:
            continue
        speaker_id = ""
        speaker_name = ""
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                meta = json.loads(raw_meta)
            except ValueError:
                meta = None
            if isinstance(meta, dict):
                speaker_id = str(meta.get("agent_id") or "").strip()
                speaker_name = str(meta.get("agent_name") or speaker_id).strip()
        if not speaker_id:
            speaker_id = host_agent_id
            speaker_name = "Brain" if host_agent_id == BRAIN_AGENT_ID else host_agent_id
        elif not speaker_name:
            speaker_name = "Brain" if speaker_id == BRAIN_AGENT_ID else speaker_id
        attributed.append((raw_content, speaker_id, speaker_name))

    if not attributed:
        return history

    out: list[dict[str, Any]] = []
    q_idx = 0
    for msg in history:
        if (
            q_idx < len(attributed)
            and isinstance(msg, Mapping)
            and msg.get("role") == "assistant"
            and isinstance(msg.get("content"), str)
            and msg["content"]
        ):
            content = msg["content"]
            match_idx = -1
            for k in range(q_idx, len(attributed)):
                if attributed[k][0] == content:
                    match_idx = k
                    break
            if match_idx >= 0:
                _, speaker_id, speaker_name = attributed[match_idx]
                q_idx = match_idx + 1
                if speaker_id != current_agent_id:
                    copied = dict(msg)
                    if speaker_id == BRAIN_AGENT_ID:
                        copied["content"] = f"[Phản hồi từ Brain]\n{content}"
                    else:
                        copied["content"] = (
                            f'[Phản hồi từ agent "{speaker_name}" ({speaker_id})]\n{content}'
                        )
                    out.append(copied)
                    continue
        out.append(msg)
    return out


async def _run_goal_call(profile_dir: Path, callback):
    """Run one goal operation under the profile scope off the event loop."""
    from .conversation_credentials import conversation_profile_scope

    def run():
        with conversation_profile_scope(profile_dir):
            return callback()

    return await asyncio.to_thread(run)


def _bind_social_channel_tools(
    scope: Any,
    manager: Any,
    profile_dir: Path,
    prepared: Mapping[str, Any],
    conversation_id: str,
    run_id: str,
    approval_notify_callback: Any,
) -> None:
    """Bind channel tools only when this profile enables social tools.

    The per-agent switch defaults to off, so no run of this agent -- web or
    channel -- receives the ``xnobrain_channels`` toolset, the personal Zalo
    tools, or the Zalo Bot tools until its owner turns it on.
    """
    channels_service = getattr(manager, "channels_service", None)
    if channels_service is None:
        return
    from ..repositories.channels import social_tools_enabled

    # Brain starts with social tools on; every other agent starts off.
    if not social_tools_enabled(profile_dir, default=str(prepared["name"]) == BRAIN_AGENT_ID):
        return
    from .channel_tools import bind_run as bind_channel_run
    from .zalo_bot_tools import bind_run as bind_zalo_bot_run

    binding = (
        channels_service,
        profile_dir,
        str(prepared["name"]),
        conversation_id,
        run_id,
        approval_notify_callback,
    )
    scope.enter_context(bind_channel_run(*binding))
    scope.enter_context(bind_zalo_bot_run(*binding))


class ConversationRunnerMixin:
    _FEATURE_PROMPTS: ClassVar[dict[str, str]] = {
        "custom_page": (
            "The user explicitly requested an Agent custom page. Call custom_page_inspect "
            "for the approved schema and current app. Prepare a validated private draft "
            "with custom_page_prepare and return the preview link. Use stored queries and "
            "authorized data only. Do not activate, migrate destructively, schedule, or "
            "install executable UI. Explain unsupported requirements honestly."
        ),
        "todo": (
            "For this turn, begin by creating a concise todo list with the todo tool. "
            "Keep it updated as work progresses and verify every item before finishing."
        ),
        "delegate": (
            "For this turn, identify independent work that benefits from parallelism and "
            "delegate it to sub-agents with delegate_task. Synthesize their results into one answer."
        ),
        "learn": (
            "For this turn, distill the completed work into durable reusable knowledge. "
            "When appropriate, use the skill management tools to create or improve a focused skill."
        ),
        "agent_maker": (
            "Use the agent-maker workflow for the requested specialist: call agent_maker_inspect first to "
            "check the user's connected models (model_catalog.data). If the user has not specified a model "
            "yet, do not default to 'auto' — recommend which connected model fits each role/task best and "
            "ask the user to choose or confirm before calling agent_maker_prepare and agent_maker_build. "
            "Once confirmed, blueprint approval and activation are automatic, without certification or test cases."
        ),
        "optimize_skills": (
            "Use skill-optimizer for the selected agent. Review measured usage and clearly label missing or estimated evidence. "
            "Propose a baseline/candidate diff and evaluation plan, but do not evaluate, change, or enable skills without explicit approval."
        ),
    }

    def _mark_agent_active(self, name: str) -> None:
        with self._registry_lock:
            self._active_agent_counts[name] = self._active_agent_counts.get(name, 0) + 1

    def _mark_agent_idle(self, name: str) -> None:
        with self._registry_lock:
            remaining = self._active_agent_counts.get(name, 0) - 1
            if remaining > 0:
                self._active_agent_counts[name] = remaining
            else:
                self._active_agent_counts.pop(name, None)

    def active_agent_ids(self) -> set[str]:
        """Return profiles with at least one model execution in progress."""
        with self._registry_lock:
            return {name for name, count in self._active_agent_counts.items() if count > 0}

    async def chat(self, raw_name: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        from .run_admission import require_admitted
        from .team_room_isolation import TEAM_EXEC_SESSION_PREFIX

        require_admitted()
        from .accounting_context import accounting_binding, accounting_enabled, inference_accounting

        effective_body = dict(body)
        parent_run_id = str(effective_body.get("parent_run_id") or "")
        if not effective_body.get("conversation_id") and (
            effective_body.get("_team_execution") is True
            or parent_run_id.startswith(("tr_", "trun_", "wfsched_"))
        ):
            isolated_id = TEAM_EXEC_SESSION_PREFIX + uuid.uuid4().hex
            # One run calls the same agent more than once (coordinator and
            # synthesis), and session titles are unique per profile.
            title = (
                f"Team execution {parent_run_id} · {isolated_id[-8:]}"
                if parent_run_id
                else f"Team execution {isolated_id}"
            )
            self.create_conversation(raw_name, {"id": isolated_id, "title": title})
            effective_body["conversation_id"] = isolated_id

        prepared = self._prepare_chat_command(
            raw_name,
            effective_body,
            require_conversation=bool(effective_body.get("conversation_id")),
        )
        if prepared.get("image_paths"):
            raise AgentAPIError(
                "Use a conversation run to send image attachments",
                status=422,
                code="chat_images_unsupported",
            )
        name = prepared["name"]
        binding = accounting_binding(name) if accounting_enabled() else None
        scope = (
            inference_accounting(
                binding,
                conversation_id=str(prepared.get("conversation_id") or ""),
                run_id="run_" + uuid.uuid4().hex,
                parent_run_id=str(effective_body.get("parent_run_id") or ""),
            )
            if binding
            else nullcontext()
        )
        # Smart-route classification is inference too: keep it under the same
        # accepted user/agent/run context as the worker it selects a model for.
        with scope:
            await self._resolve_prepared_model_route(prepared)
            await self._resolve_prepared_smart_route(prepared)
            profile_dir = prepared["profile_dir"]
            before = self._latest_session_ids(profile_dir)

            started = time.time()
            self._mark_agent_active(name)
            from ..models.project_documents import DocumentAccessError, ProjectDocumentContext
            from ..services.workflow_delivery_gate import WorkflowInvocationGate
            from .project_document_access import (
                ENV_PROJECT_DOCUMENT_CONTEXT,
                current_project_document_context,
                serialize_worker_context,
            )
            from .project_document_tools import (
                ENV_PROJECT_DOCUMENT_IPC,
                create_worker_ipc_channel,
            )
            from .workflow_delivery_guard import (
                ENV_WORKFLOW_INVOCATION_IPC,
                ENV_WORKFLOW_INVOCATION_POLICY,
                WorkflowInvocationGuardError,
                create_worker_invocation_ipc_channel,
                current_invocation_gate,
                merge_invocation_report_into_gate,
            )
            from .workflow_mcp_tools import (
                ENV_WORKFLOW_MCP_IPC,
                ENV_WORKFLOW_MCP_SCOPE,
                WorkflowMCPToolError,
                WorkflowStepMCPScope,
                create_worker_mcp_ipc_channel,
            )

            raw_doc_ctx = effective_body.get("_project_document_context")
            doc_ctx = (
                raw_doc_ctx
                if isinstance(raw_doc_ctx, ProjectDocumentContext)
                else current_project_document_context()
            )
            raw_wf_gate = effective_body.get("_workflow_invocation_gate")
            wf_gate = (
                raw_wf_gate
                if isinstance(raw_wf_gate, WorkflowInvocationGate)
                else current_invocation_gate()
            )
            if wf_gate is not None and not wf_gate.policy_active:
                wf_gate = None

            worker_extra_env: dict[str, str] = {}
            ipc_channel = None
            ipc_report: dict[str, Any] | None = None
            ipc_error: DocumentAccessError | None = None
            if doc_ctx is not None:
                worker_session_id = str(prepared.get("conversation_id") or doc_ctx.session_id)
                worker_doc_ctx = doc_ctx.model_copy(update={"session_id": worker_session_id})
                ipc_channel = create_worker_ipc_channel(worker_doc_ctx)
                worker_extra_env[ENV_PROJECT_DOCUMENT_CONTEXT] = serialize_worker_context(
                    worker_doc_ctx
                )
                worker_extra_env[ENV_PROJECT_DOCUMENT_IPC] = ipc_channel.env_value()

            wf_ipc_channel = None
            wf_ipc_report: dict[str, Any] | None = None
            wf_ipc_error: WorkflowInvocationGuardError | None = None
            if wf_gate is not None:
                wf_session_id = str(prepared.get("conversation_id") or "")
                wf_ipc_channel = create_worker_invocation_ipc_channel(
                    wf_gate, session_id=wf_session_id
                )
                worker_extra_env[ENV_WORKFLOW_INVOCATION_POLICY] = wf_ipc_channel.policy_env_value()
                worker_extra_env[ENV_WORKFLOW_INVOCATION_IPC] = wf_ipc_channel.env_value()

            raw_wf_mcp_scope = effective_body.get("_workflow_mcp_scope")
            wf_mcp_scope = (
                raw_wf_mcp_scope if isinstance(raw_wf_mcp_scope, WorkflowStepMCPScope) else None
            )
            wf_mcp_ipc_channel = None
            wf_mcp_ipc_report: dict[str, Any] | None = None
            wf_mcp_ipc_error: WorkflowMCPToolError | None = None
            if wf_mcp_scope is not None:
                wf_mcp_session_id = str(
                    prepared.get("conversation_id") or wf_mcp_scope.session_id or ""
                )
                scoped_for_worker = wf_mcp_scope.model_copy(
                    update={"session_id": wf_mcp_session_id, "agent_id": name}
                )
                wf_mcp_ipc_channel = create_worker_mcp_ipc_channel(scoped_for_worker)
                worker_extra_env[ENV_WORKFLOW_MCP_SCOPE] = wf_mcp_ipc_channel.scope_env_value()
                worker_extra_env[ENV_WORKFLOW_MCP_IPC] = wf_mcp_ipc_channel.env_value()
            try:
                if binding or worker_extra_env:
                    # The child has its own memory, so the run grant travels on
                    # stdin with the message: never in argv, env, or a file.
                    grant = str(prepared.get("_mcp_grant") or "")
                    result = await self._run_profile_command(
                        name,
                        [
                            sys.executable,
                            *WORKER_CLI_ARGV,
                            # Keep the message flag (-z, or --query after
                            # `chat`); the worker reads its value from stdin.
                            *prepared["command"][1:-1],
                            *(["--xnobrain-grant-stdin"] if grant else []),
                            "--xnobrain-input-stdin",
                        ],
                        engine=str(prepared.get("engine") or "xnobrain"),
                        timeout_seconds=prepared["timeout_seconds"],
                        input_bytes=(f"{grant}\n" if grant else "").encode("ascii")
                        + prepared["message"].encode("utf-8"),
                        extra_env=worker_extra_env or None,
                    )
                else:
                    result = await self._run_profile_command(
                        name,
                        prepared["command"],
                        engine=str(prepared.get("engine") or "xnobrain"),
                        timeout_seconds=prepared["timeout_seconds"],
                    )
                if ipc_channel is not None:
                    try:
                        ipc_report = ipc_channel.read_and_validate()
                    except DocumentAccessError as error:
                        ipc_error = error
                if wf_ipc_channel is not None:
                    try:
                        wf_ipc_report = wf_ipc_channel.read_and_validate()
                    except WorkflowInvocationGuardError as error:
                        wf_ipc_error = error
                if wf_mcp_ipc_channel is not None:
                    try:
                        wf_mcp_ipc_report = wf_mcp_ipc_channel.read_and_validate()
                    except WorkflowMCPToolError as error:
                        wf_mcp_ipc_error = error
            finally:
                if ipc_channel is not None:
                    ipc_channel.cleanup()
                if wf_ipc_channel is not None:
                    wf_ipc_channel.cleanup()
                if wf_mcp_ipc_channel is not None:
                    wf_mcp_ipc_channel.cleanup()
                self._mark_agent_idle(name)
        if ipc_channel is not None:
            if ipc_report is not None and ipc_report.get("authorization_failure") is not None:
                failure = ipc_report["authorization_failure"]
                raise AgentAPIError(
                    str(failure.get("message") or "Project document verification failed"),
                    code=str(failure.get("code") or "document_access_verification_failed"),
                    status=503 if failure.get("retryable") else 403,
                )
            if ipc_error is not None:
                raise AgentAPIError(
                    ipc_error.message,
                    code=ipc_error.code.value,
                    status=503 if ipc_error.retryable else 403,
                )
        if wf_ipc_channel is not None:
            if wf_ipc_error is not None:
                raise AgentAPIError(
                    wf_ipc_error.message,
                    code=wf_ipc_error.code,
                    status=wf_ipc_error.status,
                )
            if wf_ipc_report is None:
                raise AgentAPIError(
                    "Workflow invocation guard IPC report is missing",
                    code="workflow_invocation_ipc_failed",
                    status=403,
                )
            merge_invocation_report_into_gate(wf_gate, wf_ipc_report)
        if wf_mcp_ipc_channel is not None:
            if wf_mcp_ipc_error is not None:
                raise AgentAPIError(
                    wf_mcp_ipc_error.message,
                    code=wf_mcp_ipc_error.code,
                    status=wf_mcp_ipc_error.status,
                )
            if wf_mcp_ipc_report is None:
                raise AgentAPIError(
                    "Workflow MCP IPC report is missing",
                    code="workflow_mcp_ipc_failed",
                    status=403,
                )
        provider_error = self._provider_error(result["stdout"])
        if result["exit_code"] != 0 or provider_error:
            raise AgentAPIError(
                "Agent provider request failed",
                code="provider_request_failed",
                status=502,
            )
        after = self._latest_session_ids(profile_dir)
        session_id = prepared.get("conversation_id") or self._detect_changed_session(before, after)
        session = self._session(profile_dir, session_id) if session_id else None
        sanitized_response, had_cli_warnings = sanitize_cli_output(result["stdout"])
        response_payload: dict[str, Any] = {
            "object": "xnobrain.agent_chat",
            "agent": name,
            "conversation_id": session_id,
            "session": session,
            "response": final_answer(
                sanitized_response,
                self._messages(profile_dir, session_id) if session_id else [],
            ),
            "had_cli_warnings": had_cli_warnings,
            "stderr": result["stderr"].strip(),
            "exit_code": result["exit_code"],
            "duration_seconds": round(time.time() - started, 3),
            "provider": prepared.get("provider") or "",
            "engine": prepared.get("engine") or "xnobrain",
            "workspace_path": str(self._workspace_dir(name)),
            "profile_path": str(profile_dir),
        }
        if ipc_report is not None:
            response_payload["document_references"] = list(
                ipc_report.get("accessed_references") or []
            )
        if wf_ipc_report is not None:
            response_payload["workflow_invocations"] = list(wf_ipc_report.get("invocations") or [])
            response_payload["blocked_invocations"] = list(
                wf_ipc_report.get("blocked_actions") or []
            )
        if wf_mcp_ipc_report is not None:
            response_payload["evidence_records"] = list(
                wf_mcp_ipc_report.get("evidence_records") or []
            )
            response_payload["mcp_denials"] = list(wf_mcp_ipc_report.get("denials") or [])
        return response_payload

    def chat_stream(self, raw_name: Any, body: Mapping[str, Any]):
        from .run_admission import require_admitted

        require_admitted()
        payload = dict(body)
        if "message" not in payload and "input" in payload:
            payload["message"] = payload.pop("input")
        prepared = self._prepare_chat_command(raw_name, payload, require_conversation=True)
        requested_run_id = str(payload.get("run_id") or "")
        if requested_run_id:
            if not re.fullmatch(r"run_[0-9a-f]{32}", requested_run_id):
                raise AgentAPIError("invalid run id", code="invalid_run")
            prepared["run_id"] = requested_run_id
        prepared["run_mode"] = str(payload.get("run_mode") or "interactive")
        return self._chat_stream_events(prepared)

    def _prepare_chat_command(
        self,
        raw_name: Any,
        body: Mapping[str, Any],
        *,
        require_conversation: bool,
    ) -> dict[str, Any]:
        session_agent_name = self._agent_name(raw_name)
        session_profile_dir = self._require_profile(session_agent_name)
        raw_target = str(body.get("target_agent_id") or "").strip()
        if raw_target and raw_target != session_agent_name:
            name = self._agent_name(raw_target)
            profile_dir = self._require_profile(name)
            target_agent_id = name
            target_agent_name = str(body.get("target_agent_name") or "").strip() or str(
                self._read_config(profile_dir).get("name") or name
            )
        else:
            name = session_agent_name
            profile_dir = session_profile_dir
            target_agent_id = ""
            target_agent_name = ""
        self._ensure_router_profile(profile_dir, body.get("model"))
        workspace_dir = self._ensure_agent_workspace(name, profile_dir)
        message = self._text_value(
            body.get("message")
            or ("Inspect the attached images." if body.get("image_paths") else ""),
            field="message",
            max_chars=MAX_TEXT_CHARS,
        )
        conversation_id = ""
        if body.get("conversation_id"):
            conversation_id = self._session_id(body["conversation_id"])
        if require_conversation and not conversation_id:
            raise AgentAPIError(
                "conversation is required",
                code="conversation_required",
            )
        if require_conversation and self._session(session_profile_dir, conversation_id) is None:
            raise AgentAPIError(
                f"Conversation not found: {conversation_id}",
                code="conversation_not_found",
                status=404,
            )
        if conversation_id and not target_agent_id:
            self._override_stored_runtime_help_guidance(
                session_profile_dir,
                conversation_id,
                workspace_dir,
            )

        provider = self._conversation_provider(profile_dir, body)
        model = self._conversation_model(profile_dir, body)
        # "default"/"auto" only mean "use the Brain model". The router does not
        # know those names, so every run must carry the concrete model.
        inherited_model = (
            brain_model(self.root_profile, required=False) if inherits_model(model) else ""
        )
        if inherited_model:
            model = inherited_model
        profile_config = self._read_config(profile_dir)
        selection_provider = (
            str(self._get_nested(profile_config, ("model", "selection_provider"), "") or "")
            .strip()
            .lower()
        )
        engine = "xnobrain"
        command = [self._hermes_binary()]
        if conversation_id:
            command.extend(["--resume", conversation_id])
        if body.get("model") or inherited_model:
            command.extend(["--model", model])
        room_isolated = body.get("_room_isolated") is True
        skills = [] if room_isolated else body.get("skills")
        if skills is None:
            disabled = self._disabled_skills(self._read_config(profile_dir))
            skills = (
                [
                    item["skill_id"]
                    for item in self.list_skills(name)["skills"]
                    if item["skill_id"] not in disabled
                ]
                if disabled
                else []
            )
        normalized_skills = self._normalize_skill_list(skills) if skills else []
        if normalized_skills:
            command.extend(["--skills", ",".join(normalized_skills)])
        toolsets = body.get("toolsets")
        normalized_toolsets = self._normalize_skill_list(toolsets) if toolsets else []
        deny_all_tools = bool(body.get("_deny_all_tools")) or (
            "toolsets" in body and toolsets is not None and not normalized_toolsets
        )
        if normalized_toolsets:
            command.extend(["--toolsets", ",".join(normalized_toolsets)])
        elif deny_all_tools:
            from ..services.workflow_delivery_gate import DENY_ALL_TOOLSET_SENTINEL

            command.extend(["--toolsets", DENY_ALL_TOOLSET_SENTINEL])
        if bool(body.get("yolo", False)):
            command.append("--yolo")
        if require_conversation:
            # Hermes' one-shot mode deliberately bypasses the CLI session
            # loader, even when --resume is present. The quiet query path
            # restores the selected session's SQLite transcript before the
            # turn and persists the new messages back to that same session.
            command.extend(["chat", "--quiet", "--query", message])
        else:
            command.extend(["-z", message])

        timeout_seconds = session_timeout_seconds(body.get("timeout_seconds"))
        feature = str(body.get("feature") or "").strip().lower()
        if feature and feature not in {*self._FEATURE_PROMPTS, "goal"}:
            raise AgentAPIError("invalid composer feature", code="invalid_feature")
        try:
            selection = ChatRequest(
                input=message,
                image_paths=body.get("image_paths") or None,
                feature=feature or None,
                capabilities=body.get("capabilities"),
            )
        except ValidationError as exc:
            raise AgentAPIError(
                "invalid composer capabilities", code="invalid_capabilities"
            ) from exc
        capabilities = selection.capabilities
        if capabilities is None:
            capabilities = [feature] if feature else []
        from ..chat_images import snapshot_images

        image_paths = (
            snapshot_images(workspace_dir or self._workspace_dir(name), selection.image_paths)
            if selection.image_paths
            else []
        )
        return {
            "name": name,
            "profile_dir": profile_dir,
            "session_agent_name": session_agent_name,
            "session_profile_dir": session_profile_dir,
            "target_agent_id": target_agent_id,
            "target_agent_name": target_agent_name,
            "workspace_dir": workspace_dir or self._workspace_dir(name),
            "conversation_id": conversation_id,
            "message": message,
            "image_paths": image_paths,
            "provider": provider,
            "selection_provider": selection_provider,
            "model": model,
            "requested_model": (
                self._nonempty_string(body["model"], "model") if body.get("model") else ""
            ),
            "engine": engine,
            "command": command,
            "timeout_seconds": timeout_seconds,
            "feature": feature,
            "capabilities": capabilities,
            "goal_resume": bool(body.get("goal_resume", False)),
            "requested_skills": normalized_skills,
            "toolsets": normalized_toolsets,
            "_room_isolated": room_isolated,
            "_room_toolsets": self._normalize_skill_list(toolsets) if toolsets else [],
            "_room_file_root": body.get("_room_file_root"),
            "_room_file_workspace": body.get("_room_file_workspace"),
            "_room_attachments_root": body.get("_room_attachments_root"),
            "_room_attachments_workspace": body.get("_room_attachments_workspace"),
            "_room_allowed_attachments": body.get("_room_allowed_attachments"),
            "_room_workspace_guard": body.get("_room_workspace_guard"),
            "_room_workspace_operation": body.get("_room_workspace_operation"),
            "_room_authorize": body.get("_room_authorize"),
            "work_context_id": str((body.get("ownership_context") or {}).get("id") or "personal"),
            "ownership_context": dict(body.get("ownership_context") or {}),
            "_mcp_grant": body.get("_mcp_grant"),
            "_custom_page_principal": body.get("_custom_page_principal"),
            "_agent_maker_principal": body.get("_agent_maker_principal"),
            "_brain_workspace_principal": body.get("_brain_workspace_principal"),
            "_channel_connect_principal": body.get("_channel_connect_principal"),
            "_channel_host_authority": body.get("_channel_host_authority"),
            "_channel_bot_prompt": body.get("_channel_bot_prompt"),
            "_target_agent_prompt": body.get("_target_agent_prompt"),
            "_ui_assistance": body.get("_ui_assistance"),
            "_reasoning_snapshot": body.get("_reasoning_snapshot"),
            "_project_document_context": body.get("_project_document_context"),
            "_project_document_client": body.get("_project_document_client"),
            "_project_document_content_transport": body.get("_project_document_content_transport"),
            "_project_document_cache": body.get("_project_document_cache"),
            "_workflow_invocation_gate": body.get("_workflow_invocation_gate"),
            "_workflow_mcp_scope": body.get("_workflow_mcp_scope"),
            "_workflow_mcp_transport": body.get("_workflow_mcp_transport"),
        }

    async def _resolve_prepared_model_route(self, prepared: dict[str, Any]) -> None:
        """Replace a legacy ``auto``/``default`` choice with the Brain model."""
        if inherits_model(prepared.get("model")):
            model = brain_model(self.root_profile)
            prepared["model"] = model
            command = prepared.get("command", [])
            if "--model" in command:
                command[command.index("--model") + 1] = model

    async def _resolve_prepared_smart_route(self, prepared: dict[str, Any]) -> None:
        route_name = str(prepared.get("model") or "").strip()
        # Blend names cannot contain '/', while routed provider model IDs do.
        # Avoid a settings lookup on every ordinary model request.
        if not route_name or route_name == LLM_ROUTER_DEFAULT_MODEL or "/" in route_name:
            return
        decision = await self.llm_router.resolve_blend_route(
            route_name,
            str(prepared.get("message") or ""),
            required_context_tokens=self._estimated_route_context(prepared),
        )
        if decision is None:
            return
        selected_model = str(decision["model"])
        prepared["model"] = selected_model
        prepared["requested_model"] = selected_model
        prepared["blend_route"] = route_name
        # Only Smart Route decisions have a tier. Ordinary blends must not
        # install the classifier or override the agent's configured reasoning.
        if decision.get("tier"):
            prepared["smart_route"] = route_name
            prepared["smart_route_tier"] = str(decision["tier"])
            prepared["route_reasoning"] = str(decision.get("reasoning") or "")
        candidates = decision.get("candidates") or []
        if candidates:
            prepared["model_fallbacks"] = [
                str(model) for model in candidates if str(model) != selected_model
            ]
        command = list(prepared.get("command") or [])
        if "--model" in command:
            index = command.index("--model")
            if index + 1 < len(command):
                command[index + 1] = selected_model
        elif command:
            command[1:1] = ["--model", selected_model]
        prepared["command"] = command

    def _estimated_route_context(self, prepared: Mapping[str, Any]) -> int:
        # Reserve output/tool space, then add the last measured prompt size
        # when this is an existing conversation. Unknown measurements remain
        # conservative without preventing models whose metadata is unavailable.
        estimated = 8_192 + max(1, len(str(prepared.get("message") or "")) // 4)
        session_id = str(prepared.get("conversation_id") or "")
        if not session_id:
            return estimated
        session = self._session(Path(prepared["profile_dir"]), session_id) or {}
        raw_config = session.get("model_config")
        try:
            config = json.loads(raw_config) if isinstance(raw_config, str) else raw_config
        except (TypeError, ValueError, json.JSONDecodeError):
            config = {}
        context = config.get("xnobrain_context") if isinstance(config, Mapping) else None
        if isinstance(context, Mapping):
            estimated += max(0, int(context.get("used") or 0))
        return estimated

    @staticmethod
    def _smart_route_step_input(messages: Any) -> str:
        """Build a bounded classifier input for the next model inference."""

        rows = messages if isinstance(messages, list) else []
        selected: list[str] = []
        remaining = 6_000
        for item in reversed(rows[-8:]):
            if not isinstance(item, Mapping) or remaining <= 0:
                continue
            role = str(item.get("role") or "message")
            name = str(item.get("name") or "").strip()
            content = item.get("content")
            if isinstance(content, str):
                text = content
            else:
                try:
                    text = json.dumps(content, ensure_ascii=False, default=str)
                except (TypeError, ValueError):
                    text = str(content or "")
            text = text.strip()
            if not text:
                continue
            label = f"{role} {name}".strip()
            piece = f"{label}: {text}"[-remaining:]
            selected.append(piece)
            remaining -= len(piece)
        selected.reverse()
        return (
            "Classify the difficulty of the agent's next inference step from "
            "this recent execution context:\n" + "\n".join(selected)
        )

    @staticmethod
    def _smart_route_context_tokens(messages: Any) -> int:
        try:
            serialized = json.dumps(messages, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            serialized = str(messages or "")
        return 8_192 + max(1, len(serialized) // 4)

    def _resolve_smart_route_from_worker(
        self,
        loop: asyncio.AbstractEventLoop,
        loop_thread_id: int,
        route_name: str,
        message: str,
        *,
        required_context_tokens: int,
    ) -> dict[str, Any] | None:
        """Resolve through the runtime loop from Hermes' executor thread."""

        if threading.get_ident() == loop_thread_id:
            # Test adapters can execute inline on the event-loop thread. Never
            # block that loop waiting on a coroutine scheduled onto itself.
            return None
        future = asyncio.run_coroutine_threadsafe(
            self.llm_router.resolve_smart_route(
                route_name,
                message,
                required_context_tokens=required_context_tokens,
            ),
            loop,
        )
        try:
            return future.result(timeout=65)
        except Exception:
            future.cancel()
            # Routing is an optimization after the initial turn decision. A
            # transient classifier failure must not fail an active agent run.
            return None

    def _resolve_smart_route_batch_from_worker(
        self,
        loop: asyncio.AbstractEventLoop,
        loop_thread_id: int,
        route_name: str,
        tasks: list[Mapping[str, Any]],
    ) -> list[dict[str, Any] | None]:
        """Classify delegated tasks concurrently, preserving their order."""

        if threading.get_ident() == loop_thread_id:
            return [None] * len(tasks)

        async def resolve_all() -> list[dict[str, Any] | None]:
            async def resolve_one(task: Mapping[str, Any]) -> dict[str, Any] | None:
                goal = str(task.get("goal") or "")
                context = str(task.get("context") or "")
                message = f"Delegated task: {goal}\nContext: {context}".strip()
                try:
                    return await self.llm_router.resolve_smart_route(
                        route_name,
                        message,
                        required_context_tokens=(8_192 + max(1, len(message) // 4)),
                    )
                except Exception:
                    return None

            return list(await asyncio.gather(*(resolve_one(task) for task in tasks)))

        future = asyncio.run_coroutine_threadsafe(resolve_all(), loop)
        try:
            return future.result(timeout=65)
        except Exception:
            future.cancel()
            return [None] * len(tasks)

    @staticmethod
    def _apply_smart_route_decision(
        agent: Any,
        decision: Mapping[str, Any],
        *,
        update_context: bool = True,
    ) -> None:
        model = str(decision.get("model") or "").strip()
        if model:
            agent.model = model
        reasoning = str(decision.get("reasoning") or "").strip().lower()
        if reasoning:
            from hermes_constants import parse_reasoning_effort

            parsed = parse_reasoning_effort(reasoning)
            if parsed is not None:
                agent.reasoning_config = parsed
        context_length = decision.get("context_length")
        compressor = getattr(agent, "context_compressor", None)
        update_model = getattr(compressor, "update_model", None)
        if (
            update_context
            and model
            and callable(update_model)
            and isinstance(context_length, (int, float))
            and context_length > 0
        ):
            update_model(
                model=model,
                context_length=int(context_length),
                base_url=str(getattr(agent, "base_url", "") or ""),
                api_key=getattr(agent, "api_key", ""),
                provider=str(getattr(agent, "provider", "") or ""),
                api_mode=str(getattr(agent, "api_mode", "") or ""),
            )

    @staticmethod
    def _install_provider_runtime_request_guard(agent: Any) -> None:
        """Strip client-only kwargs and custom-provider hints before routing.

        Hermes identifies the centralized endpoint as a named custom provider.
        The OpenAI SDK accepts client-side fields such as ``timeout`` while its
        custom-provider path can also attach ``custom_llm_provider``. XNORouter
        resolves the public model prefix itself and forwards request JSON, so
        neither field belongs in the upstream body.
        """
        from .code_tools import code_tool_schema, install_code_tools
        from .router_error_policy import install_router_error_policy
        from .run_tool_policy import install_profile_creation_guard

        install_code_tools()
        install_router_error_policy()
        install_profile_creation_guard()
        if getattr(agent, "_xnobrain_router_tool_codec", False):
            return
        original_build_api_kwargs = getattr(agent, "_build_api_kwargs", None)
        if not callable(original_build_api_kwargs):
            return

        wire_to_runtime: dict[str, str] = {}

        def wire_name(runtime_name: Any) -> str:
            normalized = str(runtime_name or "").strip()
            if not normalized:
                return normalized
            alias = "xno_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
            wire_to_runtime[alias] = normalized
            return alias

        def encode_tool(tool: Any) -> Any:
            if not isinstance(tool, dict):
                return tool
            encoded = copy.deepcopy(tool)
            function = encoded.get("function")
            target = function if isinstance(function, dict) else encoded
            runtime_name = str(target.get("name") or "").strip()
            if not runtime_name:
                return encoded
            if runtime_name == "execute_code":
                target.update(code_tool_schema(target))
            target["name"] = wire_name(runtime_name)
            description = str(target.get("description") or "").strip()
            identity = f'Runtime tool "{runtime_name}".'
            target["description"] = f"{identity} {description}".strip()
            return encoded

        def encode_message(message: Any) -> Any:
            if not isinstance(message, dict):
                return message
            encoded = copy.deepcopy(message)
            if encoded.get("role") == "tool" and encoded.get("name"):
                encoded["name"] = wire_name(encoded["name"])
            tool_calls = encoded.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function")
                    if isinstance(function, dict) and function.get("name"):
                        function["name"] = wire_name(function["name"])
            return encoded

        def build_provider_runtime_api_kwargs(
            api_messages: list[Any],
            tools_for_api: list[Any] | None = None,
        ) -> dict[str, Any]:
            try:
                kwargs = original_build_api_kwargs(api_messages, tools_for_api=tools_for_api)
            except TypeError as error:
                if "tools_for_api" not in str(error):
                    raise
                kwargs = original_build_api_kwargs(api_messages)
            messages = kwargs.get("messages")
            if isinstance(messages, list):
                kwargs["messages"] = [
                    encode_message(message)
                    for message in messages
                    if not (
                        isinstance(message, dict)
                        and message.get("role") == "assistant"
                        and not message.get("tool_calls")
                        and (message.get("content") is None or message.get("content") == "")
                    )
                ]
                from .image_tools import router_image_messages

                kwargs["messages"] = router_image_messages(
                    kwargs["messages"], kwargs.get("model", getattr(agent, "model", ""))
                )
            tools = kwargs.get("tools")
            if isinstance(tools, list):
                kwargs["tools"] = [encode_tool(tool) for tool in tools]
            responses_input = kwargs.get("input")
            if isinstance(responses_input, list):
                responses_input = copy.deepcopy(responses_input)
                for item in responses_input:
                    if (
                        isinstance(item, dict)
                        and item.get("type") == "function_call"
                        and item.get("name")
                    ):
                        item["name"] = wire_name(item["name"])
                kwargs["input"] = responses_input
            tool_choice = kwargs.get("tool_choice")
            if isinstance(tool_choice, dict):
                tool_choice = copy.deepcopy(tool_choice)
                function = tool_choice.get("function")
                if isinstance(function, dict) and function.get("name"):
                    function["name"] = wire_name(function["name"])
                elif tool_choice.get("type") == "function" and tool_choice.get("name"):
                    tool_choice["name"] = wire_name(tool_choice["name"])
                kwargs["tool_choice"] = tool_choice
            from .accounting_context import current_accounting

            accounting = current_accounting()
            if accounting:
                kwargs["extra_headers"] = {
                    **kwargs.get("extra_headers", {}),
                    **accounting["headers"],
                }
            kwargs.pop("custom_llm_provider", None)
            kwargs.pop("timeout", None)
            extra_body = kwargs.get("extra_body")
            if isinstance(extra_body, dict):
                extra_body.pop("custom_llm_provider", None)
                if not extra_body:
                    kwargs.pop("extra_body", None)
            return kwargs

        agent._build_api_kwargs = build_provider_runtime_api_kwargs

        original_repair_tool_call = getattr(agent, "_repair_tool_call", None)
        if callable(original_repair_tool_call):

            def repair_provider_runtime_tool_call(tool_name: str) -> str | None:
                runtime_name = wire_to_runtime.get(str(tool_name or ""))
                if runtime_name:
                    return runtime_name
                return original_repair_tool_call(tool_name)

            agent._repair_tool_call = repair_provider_runtime_tool_call

        original_tool_gen_started = getattr(agent, "_fire_tool_gen_started", None)
        if callable(original_tool_gen_started):

            def fire_provider_runtime_tool_gen_started(tool_name: str) -> None:
                original_tool_gen_started(wire_to_runtime.get(tool_name, tool_name))

            agent._fire_tool_gen_started = fire_provider_runtime_tool_gen_started

        agent._xnobrain_router_tool_codec = True

    def _install_provider_runtime_child_guards(self, agent: Any) -> None:
        """Apply the router wire codec to every delegated child agent."""
        if getattr(agent, "_xnobrain_router_child_guards", False):
            return
        current = getattr(agent, "_active_children", None)
        if not isinstance(current, list):
            return
        manager = self

        class ProviderRuntimeChildren(list):
            def append(self, child: Any) -> None:
                from .image_tools import install_image_tools

                if getattr(agent, "_xnobrain_image_root", None):
                    install_image_tools(
                        child,
                        agent._xnobrain_image_root,
                        getattr(agent, "_xnobrain_image_artifact_roots", ()),
                    )
                manager._install_provider_runtime_request_guard(child)
                progress = getattr(agent, "_xnobrain_retry_progress", None)
                if progress is not None:
                    from .router_error_policy import install_provider_retry_progress

                    install_provider_retry_progress(child, progress)
                manager._install_provider_runtime_child_guards(child)
                super().append(child)

        agent._active_children = ProviderRuntimeChildren(current)
        agent._xnobrain_router_child_guards = True

    @staticmethod
    def _install_model_fallbacks(agent: Any, prepared: Mapping[str, Any]) -> None:
        """Attach ordered blend alternates to Hermes' native failure chain."""
        models = list(
            dict.fromkeys(
                str(model) for model in (prepared.get("model_fallbacks") or []) if str(model)
            )
        )
        if not models:
            return
        common = {
            "provider": "xnobrain",
            "base_url": str(getattr(agent, "base_url", "") or ""),
            "api_key": str(getattr(agent, "api_key", "") or ""),
            "api_mode": str(getattr(agent, "api_mode", "chat_completions") or "chat_completions"),
        }
        chain = [{**common, "model": model} for model in models]
        agent._fallback_chain = chain
        agent._fallback_index = 0
        agent._fallback_model = chain[0]

    def _install_smart_route_step_routing(
        self,
        agent: Any,
        loop: asyncio.AbstractEventLoop,
        loop_thread_id: int,
        route_name: str,
        *,
        apply_reasoning: bool = True,
        reuse_initial_decision: bool = True,
    ) -> None:
        """Re-evaluate a Smart Route after each new tool/agent context step."""

        route_marker = (route_name, apply_reasoning, reuse_initial_decision)
        if getattr(agent, "_xnobrain_smart_step_route", None) == route_marker:
            return
        original_build_api_kwargs = getattr(agent, "_build_api_kwargs", None)
        if not callable(original_build_api_kwargs):
            return
        reuse_initial = reuse_initial_decision
        last_step_input = ""

        def build_smart_route_api_kwargs(
            api_messages: list[Any], *args: Any, **kwargs: Any
        ) -> dict[str, Any]:
            nonlocal reuse_initial, last_step_input
            step_input = self._smart_route_step_input(api_messages)
            if reuse_initial:
                # _resolve_prepared_smart_route already classified the first
                # inference. Avoid paying for it twice.
                reuse_initial = False
                last_step_input = step_input
            elif step_input != last_step_input:
                last_step_input = step_input
                decision = self._resolve_smart_route_from_worker(
                    loop,
                    loop_thread_id,
                    route_name,
                    step_input,
                    required_context_tokens=self._smart_route_context_tokens(api_messages),
                )
                if decision is not None:
                    if not apply_reasoning:
                        decision = {**decision, "reasoning": ""}
                    self._apply_smart_route_decision(agent, decision)
            # Preserve the native builder contract, including tools_for_api
            # (and an explicit empty tool list), through every routing layer.
            return original_build_api_kwargs(api_messages, *args, **kwargs)

        agent._build_api_kwargs = build_smart_route_api_kwargs
        agent._xnobrain_smart_step_route = route_marker

    def _install_smart_route_child_routing(
        self,
        agent: Any,
        loop: asyncio.AbstractEventLoop,
        loop_thread_id: int,
        route_name: str,
        *,
        delegation_model_pinned: bool = False,
        delegation_reasoning_pinned: bool = False,
    ) -> None:
        """Route every registered child and nested child at inference steps."""

        if getattr(agent, "_xnobrain_smart_children", False):
            return
        current = getattr(agent, "_active_children", None)
        if not isinstance(current, list):
            return
        manager = self

        class SmartRouteChildren(list):
            def append(self, child: Any) -> None:
                coordinator = getattr(agent, "_xnobrain_run_coordinator", None)
                if coordinator is not None:
                    coordinator.install_child(child)
                if not delegation_model_pinned:
                    manager._install_smart_route_step_routing(
                        child,
                        loop,
                        loop_thread_id,
                        route_name,
                        apply_reasoning=not delegation_reasoning_pinned,
                        reuse_initial_decision=(
                            int(getattr(agent, "_delegate_depth", 0) or 0) == 0
                        ),
                    )
                    manager._install_smart_route_child_routing(
                        child,
                        loop,
                        loop_thread_id,
                        route_name,
                        delegation_model_pinned=delegation_model_pinned,
                        delegation_reasoning_pinned=delegation_reasoning_pinned,
                    )
                super().append(child)

        agent._active_children = SmartRouteChildren(current)
        agent._xnobrain_smart_children = True

    async def _run_session_agent(self, prepared, **kwargs):
        from ..repositories.custom_page_locks import ExecutionLease

        pages = getattr(self, "custom_page_service", None)
        lease = (
            ExecutionLease(pages.repository.files.data_dir, str(prepared["name"]))
            if pages
            else None
        )
        try:
            return await self._run_session_agent_accounted(prepared, **kwargs)
        finally:
            if lease is not None:
                lease.close()

    async def _run_session_agent_accounted(self, prepared, **kwargs):
        from .accounting_context import accounting_binding, accounting_enabled, inference_accounting

        if not accounting_enabled():
            return await self._run_session_agent_scoped(prepared, **kwargs)
        ownership = prepared.get("ownership_context") or {}
        context_id = str(ownership.get("organization_id") or "personal")
        binding = accounting_binding(
            str(prepared["name"]), context_id, str(prepared.get("conversation_id") or "")
        )
        with inference_accounting(
            binding,
            str(prepared["conversation_id"]),
            str(kwargs.get("run_id") or ""),
            str(prepared.get("parent_run_id") or ""),
        ):
            return await self._run_session_agent_scoped(prepared, **kwargs)

    async def _run_session_agent_scoped(
        self,
        prepared: Mapping[str, Any],
        *,
        run_id: str,
        stream_delta_callback,
        tool_progress_callback,
        approval_notify_callback,
        agent_ref: list[Any],
        max_iterations: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Run one turn through Hermes' native session and approval machinery."""
        from gateway.config import PlatformConfig
        from gateway.platforms.api_server import (
            APIServerAdapter,
            _api_request_profile,
        )
        from tools.approval import register_gateway_notify, unregister_gateway_notify

        from .conversation_credentials import conversation_model_route, conversation_profile_scope
        from .team_room_isolation import constrain_tools, isolated_constructor, scoped_tool_dispatch

        room_isolated = prepared.get("_room_isolated") is True
        room_toolsets = prepared.get("_room_toolsets") or []

        profile_dir = Path(prepared["profile_dir"])
        name = str(prepared["name"])
        connect_principal = prepared.get("_channel_connect_principal") or prepared.get(
            "_agent_maker_principal"
        )
        connect_host = prepared.get("_channel_host_authority")
        organization_connect = bool(
            not room_isolated
            and feature_enabled(FEATURE_AGENT_CHANNELS)
            and getattr(connect_principal, "organization_id", "")
            and getattr(connect_principal, "channel_manage_agent_id", "") == name
        )
        integration_connect = organization_connect or (
            name == BRAIN_AGENT_ID
            and bool(connect_principal or connect_host)
            and not getattr(connect_principal or connect_host, "organization_id", "")
        )
        from .channel_bot_tools import allowed_for_run as channel_bots_allowed

        channel_bots = channel_bots_allowed(
            connect_principal, name=name, organization_connect=organization_connect
        )
        workspace_dir = Path(prepared["workspace_dir"]).resolve()
        conversation_id = str(prepared["conversation_id"])
        manager = self
        runtime_loop = asyncio.get_running_loop()
        runtime_loop_thread_id = threading.get_ident()
        smart_route_name = str(prepared.get("smart_route") or "").strip()
        active_smart_decision: dict[str, Any] = {
            "model": str(prepared.get("model") or ""),
            "reasoning": str(prepared.get("route_reasoning") or ""),
            "tier": str(prepared.get("smart_route_tier") or ""),
        }
        channel_bot_prompt = str(prepared.get("_channel_bot_prompt") or "").strip()
        channel_bot_turn_notes = (
            f"{_CHANNEL_BOT_TURN_CONTEXT_HEADER}\n\n{channel_bot_prompt}"
            if channel_bot_prompt
            else ""
        )
        configured_reasoning = (
            str(
                self._get_nested(
                    self._read_config(profile_dir),
                    ("agent", "reasoning_effort"),
                    "medium",
                )
                or "medium"
            )
            .strip()
            .lower()
        )
        if prepared.get("_reasoning_snapshot") is not None:
            configured_reasoning = prepared["_reasoning_snapshot"]["effective_preference"]
        if configured_reasoning == "auto" and not smart_route_name:
            try:
                metadata = await self.llm_router.reasoning_for_model(active_smart_decision["model"])
            except LLMRouterAPIError:
                metadata = {}
            active_smart_decision["reasoning"] = str(metadata.get("default_reasoning") or "")

        class RunScopedAPIServerAdapter(APIServerAdapter):
            @staticmethod
            def _bind_api_server_session(
                *,
                chat_id: str = "",
                session_key: str = "",
                session_id: str = "",
            ) -> list:
                # Keep the conversation ID as the stable memory scope passed to
                # _create_agent(), while matching /v1/runs' isolated approval
                # namespace in the executor thread.
                return APIServerAdapter._bind_api_server_session(
                    chat_id=chat_id,
                    session_key=run_id,
                    session_id=session_id,
                )

            def _create_agent(self, *args: Any, **kwargs: Any) -> Any:
                if room_isolated:
                    with isolated_constructor(room_toolsets):
                        agent = super()._create_agent(*args, **kwargs)
                else:
                    agent = super()._create_agent(*args, **kwargs)
                # Stage per-run channel bot instructions on the current user
                # message; Hermes consumes and clears this one-shot note.
                agent._gateway_turn_context_notes = channel_bot_turn_notes
                _install_channel_bot_history_filter(getattr(agent, "_session_db", None))
                if max_iterations is not None:
                    agent.max_iterations = max(1, int(max_iterations))
                    try:
                        from agent.iteration_budget import IterationBudget

                        agent.iteration_budget = IterationBudget(agent.max_iterations)
                    except ImportError:
                        pass
                from .accounting_context import current_accounting

                accounting = current_accounting()
                if accounting:
                    for client in (
                        getattr(agent, "client", None),
                        getattr(agent, "async_client", None),
                    ):
                        if client is not None and hasattr(client, "_custom_headers"):
                            client._custom_headers = {
                                **(client._custom_headers or {}),
                                **accounting["headers"],
                            }
                manager._install_provider_runtime_request_guard(agent)
                from .router_error_policy import install_provider_retry_progress

                install_provider_retry_progress(agent, tool_progress_callback)
                manager._install_provider_runtime_child_guards(agent)
                coordinator = prepared.get("execution_coordinator")
                if coordinator is not None:
                    coordinator.install(agent)
                if not room_isolated:
                    manager._install_model_fallbacks(agent, prepared)
                reasoning_snapshot = prepared.get("_reasoning_snapshot")
                if (
                    reasoning_snapshot is not None
                    and reasoning_snapshot.get("source") == "conversation"
                ):
                    from .conversation_reasoning import install_reasoning_guard

                    preference = reasoning_snapshot["effective_preference"]

                    def emit_reasoning(effective):
                        active_smart_decision.update(reasoning=effective)
                        tool_progress_callback(
                            "reasoning.resolved",
                            "",
                            "",
                            None,
                            effective_effort=effective,
                            model=str(agent.model),
                        )

                    install_reasoning_guard(
                        agent,
                        manager.llm_router,
                        runtime_loop,
                        preference,
                        emit_reasoning,
                    )
                if smart_route_name:
                    manager._install_smart_route_step_routing(
                        agent,
                        runtime_loop,
                        runtime_loop_thread_id,
                        smart_route_name,
                        apply_reasoning=configured_reasoning == "auto"
                        or reasoning_snapshot is None,
                    )
                if room_isolated:
                    workspace_operation = prepared.get("_room_workspace_operation")

                    def room_workspace_call(name, arguments):
                        return asyncio.run_coroutine_threadsafe(
                            workspace_operation(name, arguments), runtime_loop
                        ).result()

                    dispatch_room_tool = constrain_tools(
                        agent,
                        room_toolsets,
                        prepared.get("_room_file_workspace") or workspace_dir,
                        prepared.get("_room_file_root"),
                        remote=room_workspace_call if workspace_operation is not None else None,
                        guard=prepared.get("_room_workspace_guard"),
                        attachments_root=prepared.get("_room_attachments_root"),
                        attachments_workspace=prepared.get("_room_attachments_workspace"),
                        allowed_attachment_paths=prepared.get("_room_allowed_attachments"),
                    )
                    native_run = agent.run_conversation

                    def run_room(*run_args, **run_kwargs):
                        authorize = prepared.get("_room_authorize")
                        if authorize:
                            from concurrent.futures import CancelledError

                            from ..services.base import ServiceError

                            try:
                                asyncio.run_coroutine_threadsafe(authorize(), runtime_loop).result()
                            except CancelledError as error:
                                raise ServiceError(
                                    "Room execution authorization ended",
                                    status=403,
                                    code="room_agent_not_runnable",
                                ) from error
                        prepared["_room_on_started"]()
                        with scoped_tool_dispatch(conversation_id, dispatch_room_tool):
                            return native_run(*run_args, **run_kwargs)

                    agent.run_conversation = run_room
                    from .project_document_tools import install_tools as install_project_doc_tools

                    install_project_doc_tools(agent, conversation_id)

                    from .run_tool_policy import keep_run_tool_surface

                    keep_run_tool_surface(agent)
                    return agent
                # Hermes' API-server surface normally dispatches top-level
                # delegations in the background and relies on GatewayRunner to
                # feed the completed result back into the parent conversation.
                # XNOBrain owns the shorter-lived adapter directly and has no
                # GatewayRunner completion consumer, so detached results would
                # remain pending after this session DB closes. Keep the batch
                # fan-out parallel, but join it inside this originating turn so
                # the parent can synthesize the workers' results reliably.
                from tools.delegate_tool import (
                    _get_max_concurrent_children,
                    _load_config,
                    _strip_model_hidden_task_fields,
                    delegate_task,
                )

                delegation_config = _load_config()
                delegation_model_pinned = any(
                    str(delegation_config.get(key) or "").strip()
                    for key in (
                        "model",
                        "provider",
                        "base_url",
                        "api_mode",
                        "acp_command",
                    )
                )
                delegation_reasoning_pinned = (
                    "reasoning_effort" in delegation_config
                    and delegation_config.get("reasoning_effort") is not None
                )

                if coordinator is not None:
                    current_children = getattr(agent, "_active_children", None)
                    if isinstance(current_children, list):

                        class CoordinatedChildren(list):
                            def append(self, child: Any) -> None:
                                coordinator.install_child(child)
                                super().append(child)

                        agent._active_children = CoordinatedChildren(current_children)
                if smart_route_name:
                    manager._install_smart_route_child_routing(
                        agent,
                        runtime_loop,
                        runtime_loop_thread_id,
                        smart_route_name,
                        delegation_model_pinned=delegation_model_pinned,
                        delegation_reasoning_pinned=delegation_reasoning_pinned,
                    )

                def dispatch_delegate_sync(function_args: Mapping[str, Any]) -> str:
                    if coordinator is not None:
                        depth = int(getattr(agent, "_delegate_depth", 0) or 0)
                        if depth >= coordinator.depth_limit:
                            return json.dumps(
                                {
                                    "error": (
                                        "Shared delegation depth limit reached "
                                        f"({coordinator.depth_limit})."
                                    )
                                }
                            )
                    tasks = _strip_model_hidden_task_fields(function_args.get("tasks"))
                    slots = max_parallel_agents(_get_max_concurrent_children())
                    max_batch_tasks = 20
                    if not isinstance(tasks, list):
                        if not smart_route_name:
                            return delegate_task(
                                goal=function_args.get("goal"),
                                context=function_args.get("context"),
                                tasks=tasks,
                                max_iterations=function_args.get("max_iterations"),
                                role=function_args.get("role"),
                                output_schema=function_args.get("output_schema"),
                                background=False,
                                parent_agent=agent,
                            )
                        goal = str(function_args.get("goal") or "").strip()
                        if not goal:
                            return delegate_task(
                                goal=function_args.get("goal"),
                                context=function_args.get("context"),
                                tasks=tasks,
                                max_iterations=function_args.get("max_iterations"),
                                role=function_args.get("role"),
                                output_schema=function_args.get("output_schema"),
                                background=False,
                                parent_agent=agent,
                            )
                        tasks = [
                            {
                                "goal": goal,
                                "context": function_args.get("context"),
                                "role": function_args.get("role"),
                            }
                        ]
                    if not smart_route_name and len(tasks) <= slots:
                        return delegate_task(
                            tasks=tasks,
                            max_iterations=function_args.get("max_iterations"),
                            role=function_args.get("role"),
                            output_schema=function_args.get("output_schema"),
                            background=False,
                            parent_agent=agent,
                        )
                    if not tasks:
                        return delegate_task(
                            tasks=tasks,
                            max_iterations=function_args.get("max_iterations"),
                            role=function_args.get("role"),
                            output_schema=function_args.get("output_schema"),
                            background=False,
                            parent_agent=agent,
                        )
                    if len(tasks) > max_batch_tasks:
                        return json.dumps(
                            {
                                "error": (
                                    f"Too many tasks: {len(tasks)} provided; "
                                    f"this runtime accepts at most {max_batch_tasks}."
                                ),
                            }
                        )

                    decisions = (
                        manager._resolve_smart_route_batch_from_worker(
                            runtime_loop,
                            runtime_loop_thread_id,
                            smart_route_name,
                            tasks,
                        )
                        if smart_route_name and not delegation_model_pinned
                        else [None] * len(tasks)
                    )
                    grouped: dict[tuple[str, str], list[tuple[int, Any]]] = {}
                    decision_by_group: dict[tuple[str, str], Mapping[str, Any] | None] = {}
                    for task_index, task in enumerate(tasks):
                        decision = decisions[task_index] if task_index < len(decisions) else None
                        key = (
                            str((decision or {}).get("model") or agent.model),
                            str((decision or {}).get("reasoning") or ""),
                        )
                        grouped.setdefault(key, []).append((task_index, task))
                        decision_by_group[key] = decision
                    batches: list[tuple[Mapping[str, Any] | None, list[tuple[int, Any]]]] = []
                    for key, entries in grouped.items():
                        for offset in range(0, len(entries), slots):
                            batches.append(
                                (decision_by_group[key], entries[offset : offset + slots])
                            )

                    original_model = agent.model
                    original_reasoning = getattr(agent, "reasoning_config", None)

                    def run_batch(
                        decision: Mapping[str, Any] | None,
                        entries: list[tuple[int, Any]],
                    ) -> str:
                        if decision is not None:
                            manager._apply_smart_route_decision(
                                agent,
                                decision,
                                update_context=False,
                            )
                        try:
                            return delegate_task(
                                tasks=[task for _, task in entries],
                                max_iterations=function_args.get("max_iterations"),
                                role=function_args.get("role"),
                                output_schema=function_args.get("output_schema"),
                                background=False,
                                parent_agent=agent,
                            )
                        finally:
                            agent.model = original_model
                            agent.reasoning_config = original_reasoning

                    if len(batches) == 1 and [index for index, _ in batches[0][1]] == list(
                        range(len(tasks))
                    ):
                        return run_batch(*batches[0])

                    # Hermes treats max_concurrent_children as both a slot
                    # count and a batch-size limit. XNOBrain queues overflow,
                    # and Smart Route additionally groups workers by their own
                    # model/reasoning decision. A mixed-difficulty batch may
                    # therefore execute in a few cost-homogeneous waves.
                    original_callback = getattr(agent, "tool_progress_callback", None)
                    started = time.monotonic()
                    combined_results: list[dict[str, Any]] = []
                    live_transcripts: list[str] = []
                    for task_index, task in enumerate(tasks):
                        if callable(original_callback):
                            original_callback(
                                "subagent.queued",
                                None,
                                str(task.get("goal") or "") if isinstance(task, Mapping) else "",
                                None,
                                task_index=task_index,
                                task_count=len(tasks),
                                concurrency=slots,
                                queue_position=max(0, task_index - slots + 1),
                            )

                    for decision, entries in batches:
                        index_map = [index for index, _ in entries]

                        def relay_chunk_progress(
                            event_type: str,
                            tool_name: str | None = None,
                            preview: str | None = None,
                            event_args: Any = None,
                            *,
                            index_map=index_map,
                            **event_kwargs: Any,
                        ) -> None:
                            if not callable(original_callback):
                                return
                            local_index = event_kwargs.get("task_index")
                            if isinstance(local_index, int) and 0 <= local_index < len(index_map):
                                event_kwargs["task_index"] = index_map[local_index]
                            event_kwargs["task_count"] = len(tasks)
                            event_kwargs["concurrency"] = slots
                            original_callback(
                                event_type,
                                tool_name,
                                preview,
                                event_args,
                                **event_kwargs,
                            )

                        agent.tool_progress_callback = relay_chunk_progress
                        try:
                            raw_result = run_batch(decision, entries)
                        finally:
                            agent.tool_progress_callback = original_callback

                        try:
                            decoded = json.loads(raw_result)
                        except (TypeError, ValueError, json.JSONDecodeError):
                            decoded = {}
                        chunk_results = (
                            decoded.get("results") if isinstance(decoded, Mapping) else None
                        )
                        if isinstance(chunk_results, list):
                            for local_index, item in enumerate(chunk_results):
                                entry = (
                                    dict(item)
                                    if isinstance(item, Mapping)
                                    else {
                                        "status": "error",
                                        "error": str(item),
                                    }
                                )
                                reported = int(entry.get("task_index", local_index))
                                entry["task_index"] = (
                                    index_map[reported]
                                    if 0 <= reported < len(index_map)
                                    else index_map[local_index]
                                )
                                combined_results.append(entry)
                        else:
                            error = (
                                str(decoded.get("error") or raw_result)
                                if isinstance(decoded, Mapping)
                                else str(raw_result)
                            )
                            for task_index in index_map:
                                combined_results.append(
                                    {
                                        "task_index": task_index,
                                        "status": "error",
                                        "summary": None,
                                        "error": error,
                                        "api_calls": 0,
                                        "duration_seconds": 0,
                                    }
                                )
                        paths = (
                            decoded.get("live_transcripts")
                            if isinstance(decoded, Mapping)
                            else None
                        )
                        if isinstance(paths, list):
                            live_transcripts.extend(str(path) for path in paths if path)

                    payload: dict[str, Any] = {
                        "results": sorted(
                            combined_results, key=lambda item: int(item.get("task_index", 0))
                        ),
                        "total_duration_seconds": round(time.monotonic() - started, 2),
                        "concurrency": slots,
                    }
                    if live_transcripts:
                        payload["live_transcripts"] = live_transcripts
                    return json.dumps(payload, ensure_ascii=False, default=str)

                agent._dispatch_delegate_task = dispatch_delegate_sync
                # Tell the model that task count and concurrent slot count are
                # separate on this host, otherwise Hermes' stock schema causes
                # it to split a five-task request into multiple tool calls.
                for tool in getattr(agent, "tools", []) or []:
                    function = tool.get("function") if isinstance(tool, dict) else None
                    if not isinstance(function, dict) or function.get("name") != "delegate_task":
                        continue
                    parameters = function.get("parameters")
                    properties = (
                        parameters.get("properties") if isinstance(parameters, dict) else None
                    )
                    tasks_schema = properties.get("tasks") if isinstance(properties, dict) else None
                    if isinstance(tasks_schema, dict):
                        item_schema = tasks_schema.get("items")
                        item_properties = (
                            item_schema.get("properties") if isinstance(item_schema, dict) else None
                        )
                        if isinstance(item_properties, dict):
                            item_properties["todo_id"] = {
                                "type": "string",
                                "description": (
                                    "Existing todo ID assigned to this child, when applicable."
                                ),
                            }
                            item_properties["expected_revision"] = {
                                "type": "integer",
                                "minimum": 0,
                                "description": (
                                    "Todo-list revision observed when the child was assigned."
                                ),
                            }
                        tasks_schema["description"] = (
                            "Batch mode: provide up to 20 independent tasks in one call. "
                            f"The runtime runs at most {max_parallel_agents(_get_max_concurrent_children())} workers "
                            "at once and automatically queues the remainder. Do not split a larger "
                            "batch merely to match the concurrency limit."
                        )
                if reasoning_snapshot is not None and configured_reasoning != "auto":
                    from hermes_constants import parse_reasoning_effort

                    agent.reasoning_config = parse_reasoning_effort(configured_reasoning)
                route_reasoning = str(active_smart_decision.get("reasoning") or "")
                if route_reasoning and (
                    reasoning_snapshot is None or configured_reasoning == "auto"
                ):
                    manager._apply_smart_route_decision(
                        agent,
                        {
                            "model": str(active_smart_decision.get("model") or ""),
                            "reasoning": route_reasoning,
                        },
                    )
                manager._apply_runtime_help_guidance_override(
                    agent,
                    profile_dir,
                    workspace_dir,
                )
                # Hermes exposes structured model thinking through its
                # reasoning callback. The stock API-server adapter does not
                # register one and instead reports assistant content through
                # tool_progress as `reasoning.available`, which duplicates the
                # visible answer. Bridge the real callback into our SSE stream.
                agent.reasoning_callback = lambda text: tool_progress_callback(
                    "reasoning.delta",
                    "_thinking",
                    str(text or ""),
                    None,
                )
                run_conversation = agent.run_conversation

                def run_with_memory_approval(*run_args: Any, **run_kwargs: Any) -> Any:
                    from agent.runtime_cwd import clear_session_cwd, set_session_cwd
                    from tools import terminal_tool
                    from tools.approval import _await_gateway_decision

                    previous_callback = terminal_tool._get_approval_callback()

                    def approve_memory(
                        command: str,
                        description: str,
                        **_approval_kwargs: Any,
                    ) -> str:
                        decision = _await_gateway_decision(
                            run_id,
                            approval_notify_callback,
                            {
                                "command": command,
                                "description": description,
                                "pattern_key": "memory.write_approval",
                                "pattern_keys": ["memory.write_approval"],
                                "subsystem": "memory",
                                "allow_permanent": True,
                                "allow_session": False,
                            },
                            surface="api_server",
                        )
                        choice = str(decision.get("choice") or "deny")
                        return "once" if choice == "always" else choice

                    terminal_tool.set_approval_callback(approve_memory)
                    task_id = str(run_kwargs.get("task_id") or "")
                    if workspace_dir is not None:
                        set_session_cwd(str(workspace_dir))
                        terminal_tool.register_task_env_overrides(
                            task_id,
                            {"cwd": str(workspace_dir)},
                        )
                    try:
                        return run_conversation(*run_args, **run_kwargs)
                    finally:
                        if workspace_dir is not None:
                            terminal_tool.clear_task_env_overrides(task_id)
                            clear_session_cwd()
                        terminal_tool.set_approval_callback(previous_callback)

                agent.run_conversation = run_with_memory_approval
                from .image_tools import install_image_tools

                artifact_roots = [profile_dir / "cache"]
                if name == BRAIN_AGENT_ID:
                    # Brain already owns the root profile's tool artifacts.
                    artifact_roots.append(profile_dir)
                install_image_tools(agent, prepared["workspace_dir"], artifact_roots)
                from .agent_maker_tools import install_tools as install_maker_tools

                install_maker_tools(agent, conversation_id)
                if name == BRAIN_AGENT_ID:
                    from .brain_workspace_tools import (
                        install_tools as install_brain_workspace_tools,
                    )

                    install_brain_workspace_tools(agent, conversation_id, profile_dir)
                from .team_chat_tools import install_tools as install_team_chat_tools

                install_team_chat_tools(agent, conversation_id, profile_dir)
                from .workflow_tools import install_tools as install_workflow_tools

                install_workflow_tools(agent, conversation_id)
                from .department_tools import install_tools as install_department_tools

                install_department_tools(agent, conversation_id)
                if integration_connect:
                    from .integration_connect_tools import install_tools as install_connect_tools

                    install_connect_tools(agent, conversation_id, profile_dir)
                    from .integration_status_tools import install_tools as install_status_tools

                    install_status_tools(agent, conversation_id, profile_dir)
                if channel_bots:
                    from .channel_bot_tools import install_tools as install_channel_bot_tools

                    install_channel_bot_tools(agent, conversation_id, profile_dir)
                from .channel_tools import install_tools as install_channel_tools

                install_channel_tools(agent, conversation_id, profile_dir)
                from .zalo_bot_tools import install_tools as install_zalo_bot_tools

                install_zalo_bot_tools(agent, conversation_id, profile_dir)
                from .managed_mcp import install_tools as install_catalog_mcp_tools

                install_catalog_mcp_tools(agent, profile_dir)
                if feature_enabled(FEATURE_AGENT_CUSTOM_PAGE):
                    from .custom_page_tools import install_tools

                    install_tools(agent, conversation_id)
                if feature_enabled(FEATURE_UI_CUSTOMIZATION):
                    from .ui_composition_tools import (
                        install_tools as install_layout_tools,
                    )

                    install_layout_tools(agent, conversation_id)
                from .project_document_tools import install_tools as install_project_doc_tools

                install_project_doc_tools(agent, conversation_id)
                from .workflow_mcp_tools import install_tools as install_workflow_mcp_tools

                install_workflow_mcp_tools(agent, conversation_id)
                from .workflow_delivery_guard import (
                    current_invocation_gate,
                    enforce_agent_tool_policy,
                    install_handle_function_call_guard,
                )

                active_wf_gate = prepared.get(
                    "_workflow_invocation_gate"
                ) or current_invocation_gate(session_id=conversation_id)
                if active_wf_gate is not None and getattr(active_wf_gate, "policy_active", False):
                    install_handle_function_call_guard()
                    enforce_agent_tool_policy(agent, active_wf_gate)

                from .run_tool_policy import (
                    assemble_run_tool_surface,
                    keep_run_tool_surface,
                )

                assemble_run_tool_surface(agent, profile_dir)
                keep_run_tool_surface(agent)
                # Hermes adds its board-worker protocol whenever the kanban tools
                # are present. A chat has no assigned card, so it only made the
                # model spend its first call on kanban_show without a task.
                agent._kanban_worker_guidance = ""
                return agent

        session_profile_dir = Path(prepared.get("session_profile_dir") or profile_dir)
        session_agent_name = str(prepared.get("session_agent_name") or prepared["name"])
        target_agent_id = str(prepared.get("target_agent_id") or "").strip()
        target_agent_name = str(prepared.get("target_agent_name") or target_agent_id).strip()
        adapter = RunScopedAPIServerAdapter(PlatformConfig(enabled=True))
        room_db = None
        if room_isolated:
            from tempfile import TemporaryDirectory

            from hermes_state import SessionDB

            room_db = TemporaryDirectory(prefix="xnobrain-team-room-")
            session_db = SessionDB(Path(room_db.name) / "state.db")
        else:
            session_db = self._session_db(session_profile_dir)
        adapter._session_db = session_db
        # XNOBrain may also expose legacy agent directories. Pin the native
        # adapter to the already validated profile path instead of resolving
        # the profile name a second time.
        from contextlib import contextmanager

        from .accounting_context import current_accounting, inference_accounting
        from .control_mcp import personal_brain_mcp

        accounting = current_accounting()
        personal_brain = personal_brain_mcp(prepared)

        @contextmanager
        def scoped_profile(_profile):
            from ..repositories.custom_page_locks import ExecutionLease

            pages = getattr(manager, "custom_page_service", None)
            lease = (
                ExecutionLease(pages.repository.files.data_dir, str(prepared["name"]))
                if pages
                else None
            )
            try:
                if not profile_dir.is_dir() or profile_dir.is_symlink():
                    raise AgentAPIError(
                        "agent profile is unavailable", status=404, code="agent_not_found"
                    )
                if pages and prepared.get("_custom_page_principal"):
                    record = pages.platform.repository.get_conversation_run(
                        session_agent_name, conversation_id, run_id
                    )
                    if record["status"] not in {"queued", "running"} or (
                        record.get("cancellation") or {}
                    ).get("requested"):
                        raise AgentAPIError(
                            "run no longer active", status=409, code="custom_page_run_inactive"
                        )
                    if record.get("custom_page_datasets") is not None:
                        page = pages.read(str(prepared["name"]), prepared["_custom_page_principal"])
                        if (
                            page["status"] != "active"
                            or page["active"] != record["custom_page_revision"]
                        ):
                            raise AgentAPIError(
                                "page no longer active",
                                status=409,
                                code="custom_page_revision_conflict",
                            )
                if accounting:
                    headers = accounting["headers"]
                    with (
                        inference_accounting(
                            accounting["binding"],
                            headers.get("X-GoRouter-Conversation-Id", ""),
                            headers.get("X-GoRouter-Run-Id", ""),
                            headers.get("X-GoRouter-Parent-Run-Id", ""),
                        ),
                        conversation_profile_scope(profile_dir, personal_brain=personal_brain),
                    ):
                        yield
                else:
                    with conversation_profile_scope(profile_dir, personal_brain=personal_brain):
                        yield
            finally:
                if lease is not None:
                    lease.close()

        adapter._profile_scope = scoped_profile
        from contextlib import ExitStack

        page_scope = ExitStack()
        from .control_grants import bind_run as bind_control_mcp_grant

        page_scope.enter_context(bind_control_mcp_grant(profile_dir, prepared.get("_mcp_grant")))
        _bind_social_channel_tools(
            page_scope,
            manager,
            profile_dir,
            prepared,
            conversation_id,
            run_id,
            approval_notify_callback,
        )
        if (
            feature_enabled(FEATURE_AGENT_CUSTOM_PAGE)
            and getattr(manager, "custom_page_service", None)
            and prepared.get("_custom_page_principal")
        ):
            from .custom_page_tools import bind_run

            page_scope.enter_context(
                bind_run(
                    manager.custom_page_service,
                    str(prepared["name"]),
                    conversation_id,
                    run_id,
                    prepared["_custom_page_principal"],
                )
            )
        if feature_enabled(FEATURE_UI_CUSTOMIZATION) and prepared.get("_ui_assistance"):
            from .ui_composition_tools import bind_run as bind_layout_run

            page_scope.enter_context(
                bind_layout_run(
                    manager.ui_composition_service,
                    str(prepared["name"]),
                    conversation_id,
                    run_id,
                    prepared["_ui_assistance"],
                )
            )
        if prepared.get("_agent_maker_principal") and getattr(manager, "agent_maker_service", None):
            from .agent_maker_tools import bind_run as bind_maker_run

            page_scope.enter_context(
                bind_maker_run(
                    manager.agent_maker_service,
                    str(prepared["name"]),
                    conversation_id,
                    run_id,
                    prepared["_agent_maker_principal"],
                )
            )
        workflow_guidance = None
        department_guidance = None
        session = (
            {} if room_isolated else (self._session(session_profile_dir, conversation_id) or {})
        )
        from .run_admission import current_admission

        active_admission = current_admission()
        brain_workspace_principal = prepared.get("_brain_workspace_principal") or prepared.get(
            "_agent_maker_principal"
        )
        brain_workspace_bound = False
        if (
            not room_isolated
            and str(prepared["name"]) == BRAIN_AGENT_ID
            and brain_workspace_principal
            and getattr(manager, "brain_workspace_service", None)
        ):
            from .brain_workspace_tools import bind_run as bind_brain_workspace_run

            brain_workspace_bound = bool(
                page_scope.enter_context(
                    bind_brain_workspace_run(
                        manager.brain_workspace_service,
                        str(prepared["name"]),
                        conversation_id,
                        run_id,
                        brain_workspace_principal,
                        tool_progress_callback=tool_progress_callback,
                        admission=active_admission,
                    )
                )
            )
        session_team_id = str(session.get("team_id") or "").strip()
        team_chat_bound = False
        if not room_isolated and session_team_id and getattr(manager, "team_chat_service", None):
            from .team_chat_tools import bind_run as bind_team_chat_run

            team_chat_bound = bool(
                page_scope.enter_context(
                    bind_team_chat_run(
                        manager.team_chat_service,
                        str(prepared["name"]),
                        conversation_id,
                        run_id,
                        session_team_id,
                        tool_progress_callback=tool_progress_callback,
                        admission=active_admission,
                    )
                )
            )
        if (
            not room_isolated
            and prepared.get("_team_execution") is not True
            and str(prepared["name"]) == BRAIN_AGENT_ID
            and getattr(manager, "workflow_platform", None)
        ):
            from .workflow_tools import bind_run as bind_workflow_run
            from .workflow_tools import discovery_prompt

            page_scope.enter_context(
                bind_workflow_run(
                    manager.workflow_platform,
                    str(prepared["name"]),
                    conversation_id,
                    organization=getattr(
                        prepared.get("_agent_maker_principal"), "workflow_catalog_org", ""
                    ),
                )
            )
            workflow_guidance = await asyncio.to_thread(
                discovery_prompt, conversation_id, str(prepared["message"])
            )
        if (
            not room_isolated
            and prepared.get("_team_execution") is not True
            and str(prepared["name"]) == BRAIN_AGENT_ID
        ):
            from .department_tools import DEPARTMENT_TOOLS_GUIDANCE
            from .department_tools import bind_run as bind_department_run

            if page_scope.enter_context(
                bind_department_run(
                    str(prepared["name"]),
                    conversation_id,
                    organization=getattr(
                        prepared.get("_agent_maker_principal"), "workflow_catalog_org", ""
                    ),
                )
            ):
                department_guidance = DEPARTMENT_TOOLS_GUIDANCE
        if integration_connect and getattr(manager, "extensions", None):
            from .integration_connect_tools import bind_run as bind_connect_run

            page_scope.enter_context(
                bind_connect_run(
                    manager.extensions,
                    conversation_id,
                    connect_principal,
                    channels_service=getattr(manager, "channels_service", None),
                    host_authority=connect_host,
                    mcp_grant=prepared.get("_mcp_grant") or "",
                    mcp_service=getattr(manager, "mcp", None),
                )
            )
        if channel_bots and getattr(manager, "channel_bots_service", None):
            from .channel_bot_tools import bind_run as bind_channel_bots_run

            page_scope.enter_context(
                bind_channel_bots_run(
                    manager.channel_bots_service,
                    conversation_id,
                    connect_principal,
                )
            )
        from ..models.project_documents import ProjectDocumentContext
        from .project_document_access import (
            current_project_document_client,
            current_project_document_content_transport,
            current_project_document_context,
        )
        from .project_document_tools import bind_run as bind_project_doc_run

        raw_doc_ctx = prepared.get("_project_document_context")
        verified_doc_ctx = (
            raw_doc_ctx
            if isinstance(raw_doc_ctx, ProjectDocumentContext)
            else current_project_document_context()
        )
        if verified_doc_ctx is not None:
            session_doc_ctx = verified_doc_ctx.model_copy(update={"session_id": conversation_id})
            page_scope.enter_context(
                bind_project_doc_run(
                    session_doc_ctx,
                    client=(
                        prepared.get("_project_document_client")
                        or current_project_document_client()
                    ),
                    content_transport=(
                        prepared.get("_project_document_content_transport")
                        or current_project_document_content_transport()
                    ),
                    cache=prepared.get("_project_document_cache"),
                )
            )
        from ..services.workflow_delivery_gate import WorkflowInvocationGate
        from .workflow_delivery_guard import (
            bind_invocation_gate,
            current_invocation_gate,
            install_handle_function_call_guard,
        )
        from .workflow_mcp_tools import (
            WorkflowStepMCPScope,
            current_workflow_mcp_scope,
        )
        from .workflow_mcp_tools import bind_run as bind_workflow_mcp_run

        raw_wf_mcp_scope = prepared.get("_workflow_mcp_scope")
        stream_wf_mcp_scope = (
            raw_wf_mcp_scope
            if isinstance(raw_wf_mcp_scope, WorkflowStepMCPScope)
            else current_workflow_mcp_scope(session_id=conversation_id)
        )
        if stream_wf_mcp_scope is not None:
            page_scope.enter_context(
                bind_workflow_mcp_run(
                    stream_wf_mcp_scope,
                    session_id=conversation_id,
                    transport=prepared.get("_workflow_mcp_transport"),
                )
            )

        raw_stream_gate = prepared.get("_workflow_invocation_gate")
        stream_wf_gate = (
            raw_stream_gate
            if isinstance(raw_stream_gate, WorkflowInvocationGate)
            else current_invocation_gate(session_id=conversation_id)
        )
        if stream_wf_gate is not None and stream_wf_gate.policy_active:
            install_handle_function_call_guard()
            page_scope.enter_context(
                bind_invocation_gate(stream_wf_gate, session_id=conversation_id)
            )
        profile_token = _api_request_profile.set(str(prepared["name"]))
        register_gateway_notify(run_id, approval_notify_callback)
        try:
            # A model chosen for this chat wins; "default"/"auto" fall through to
            # prepared["model"], which already holds the concrete Brain model.
            selected_model = next(
                (
                    str(choice).strip()
                    for choice in (prepared.get("requested_model"), session.get("model"))
                    if not inherits_model(choice)
                ),
                str(prepared.get("model") or "").strip(),
            )
            from hermes_cli.goals import GoalManager

            from .conversation_goals import _goal_payload, ensure_composer_goal

            goal_profile_dir = session_profile_dir if not room_isolated else profile_dir

            def read_goal():
                return _run_goal_call(goal_profile_dir, lambda: GoalManager(conversation_id).state)

            def judge_goal(response: str, user_initiated: bool):
                return _run_goal_call(
                    goal_profile_dir,
                    lambda: GoalManager(conversation_id).evaluate_after_turn(
                        response,
                        user_initiated=user_initiated,
                    ),
                )

            def emit_goal(state: Any, decision: Mapping[str, Any] | None = None) -> None:
                tool_progress_callback(
                    "goal.updated",
                    "goal",
                    str((decision or {}).get("reason") or ""),
                    None,
                    goal=_goal_payload(state),
                )

            capabilities = prepared.get("capabilities")
            if capabilities is None:
                capabilities = [str(prepared.get("feature") or "")]
            if "goal" in capabilities:
                await _run_goal_call(
                    goal_profile_dir,
                    lambda: ensure_composer_goal(
                        GoalManager(conversation_id),
                        str(prepared["message"]),
                        self._goal_max_turns(goal_profile_dir),
                    ),
                )
            initial_goal = None if room_isolated else await read_goal()
            if initial_goal is not None:
                emit_goal(initial_goal)

            prompt = str(prepared["message"])
            feature_prompt = (
                "\n\n".join(
                    self._FEATURE_PROMPTS[value]
                    for value in capabilities
                    if value in self._FEATURE_PROMPTS
                )
                or None
            )
            if channel_bot_prompt:
                feature_prompt = "\n\n".join(filter(None, (channel_bot_prompt, feature_prompt)))
            target_agent_prompt = str(prepared.get("_target_agent_prompt") or "").strip()
            if target_agent_prompt:
                feature_prompt = "\n\n".join(filter(None, (target_agent_prompt, feature_prompt)))
            image_guidance = (
                "For scanned PDFs, render pages and inspect the resulting images with vision_analyze. "
                "Rendering a page or failing to extract text does not mean it has been visually inspected. "
                "Track pages rendered, visually inspected, and failed/unverified separately. "
                "Retry existing page images after an inspection failure; report unverified page numbers. "
                "A loaded image is only inspected after you actually examine its pixels."
            )
            connect_guidance = None
            if integration_connect:
                from .integration_connect_tools import (
                    CONNECT_GUIDANCE,
                    ORGANIZATION_CONNECT_GUIDANCE,
                )

                connect_guidance = (
                    ORGANIZATION_CONNECT_GUIDANCE if organization_connect else CONNECT_GUIDANCE
                )
            if channel_bots:
                from .channel_bot_tools import CHANNEL_BOTS_GUIDANCE

                connect_guidance = "\n\n".join(
                    filter(None, (connect_guidance, CHANNEL_BOTS_GUIDANCE))
                )
            brain_workspace_guidance = None
            if brain_workspace_bound:
                from .brain_workspace_tools import (
                    BRAIN_WORKSPACE_GUIDANCE as brain_workspace_guidance,
                )
            team_chat_guidance = None
            if team_chat_bound and getattr(manager, "team_chat_service", None):
                team_chat_guidance = manager.team_chat_service.build_guidance(
                    session_team_id,
                    str(prepared["name"]),
                )
            target_agent_id = str(prepared.get("target_agent_id") or "").strip()
            target_agent_name = str(prepared.get("target_agent_name") or target_agent_id).strip()
            current_speaker_id = target_agent_id or str(prepared["name"])
            if not room_isolated:
                shared_thread_agent_guidance = None
                if target_agent_id:
                    shared_thread_agent_guidance = (
                        f'You are currently responding as the specialist agent "{target_agent_name}" '
                        f"(profile ID: `{target_agent_id}`) inside a shared conversation thread hosted by Brain. "
                        f'Follow your own SOUL.md persona, identity, name ("{target_agent_name}"), tone, and instructions strictly. '
                        f'When asked who you are or what your name is, answer as "{target_agent_name}", never as Brain. '
                        "Prior assistant messages prefixed with `[Phản hồi từ Brain]` or `[Phản hồi từ agent ...]` "
                        "were spoken by other participants in this shared thread, not by you."
                    )
                feature_prompt = "\n\n".join(
                    filter(
                        None,
                        (
                            feature_prompt,
                            shared_thread_agent_guidance,
                            image_guidance,
                            connect_guidance,
                            brain_workspace_guidance,
                            team_chat_guidance,
                            workflow_guidance,
                            department_guidance,
                        ),
                    )
                )
            aggregate_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
            result: dict[str, Any] = {}
            first_turn = True
            skill_tool_start, skill_tool_complete = manager._skill_usage_callbacks(
                prepared,
                run_id=run_id,
            )
            tool_callbacks = ConversationToolCallbacks(
                tool_progress_callback, skill_tool_start, skill_tool_complete
            )
            before_msg_id = (
                _latest_session_message_id(session_profile_dir / "state.db", conversation_id)
                if (not room_isolated and target_agent_id)
                else 0
            )
            while prompt:
                history = (
                    []
                    if room_isolated
                    else _strip_channel_bot_turn_context(
                        await adapter._conversation_history_for_session(conversation_id)
                    )
                )
                if not room_isolated and history:
                    history = _annotate_shared_history(
                        session_profile_dir / "state.db",
                        conversation_id,
                        list(history),
                        current_speaker_id,
                        str(prepared["name"]),
                    )
                if smart_route_name and not first_turn:
                    try:
                        decision = await self.llm_router.resolve_smart_route(
                            smart_route_name,
                            prompt,
                            required_context_tokens=self._smart_route_context_tokens(
                                [*history, {"role": "user", "content": prompt}]
                            ),
                        )
                    except LLMRouterAPIError:
                        decision = None
                    if decision is not None:
                        active_smart_decision.update(decision)
                        selected_model = str(decision.get("model") or selected_model)
                from ..chat_images import image_message

                user_message = image_message(
                    Path(prepared["workspace_dir"]),
                    prompt,
                    prepared.get("image_paths", []) if first_turn else [],
                )
                result, turn_usage = await adapter._run_agent(
                    user_message=user_message,
                    conversation_history=history,
                    ephemeral_system_prompt=feature_prompt if first_turn else None,
                    session_id=conversation_id,
                    stream_delta_callback=stream_delta_callback,
                    tool_progress_callback=tool_callbacks.progress,
                    tool_start_callback=tool_callbacks.start,
                    tool_complete_callback=tool_callbacks.complete,
                    agent_ref=agent_ref,
                    gateway_session_key=conversation_id,
                    route=conversation_model_route(selected_model, self.llm_router.base_url)
                    or None,
                )
                for key in aggregate_usage:
                    aggregate_usage[key] += int(turn_usage.get(key) or 0)
                if bool(result.get("interrupted")) or bool(result.get("failed")):
                    break
                current_goal = None if room_isolated else await read_goal()
                if current_goal is None or str(current_goal.status) != "active":
                    if current_goal is not None:
                        emit_goal(current_goal)
                    break
                output = str(result.get("final_response") or "")
                decision = await judge_goal(output, first_turn)
                current_goal = await read_goal()
                emit_goal(current_goal, decision)
                if not bool(decision.get("should_continue")):
                    break
                prompt = str(decision.get("continuation_prompt") or "")
                first_turn = False
                feature_prompt = None
            usage = aggregate_usage
            agent = agent_ref[0]
            compressor = getattr(agent, "context_compressor", None) if agent is not None else None
            context_used = int(getattr(compressor, "last_prompt_tokens", 0) or 0)
            context_limit = int(getattr(compressor, "context_length", 0) or 0)
            context_threshold = int(getattr(compressor, "threshold_tokens", 0) or 0)
            auto_compaction = (
                bool(getattr(agent, "compression_enabled", False)) if agent is not None else False
            )
            actual_model = str(
                (result.get("model") if isinstance(result, Mapping) else "")
                or getattr(agent, "model", "")
                or prepared.get("model")
                or ""
            ).strip()
            # An auto/blend route can choose models with different windows.
            # Do not report Hermes' generic fallback as a model-specific limit.
            if actual_model.lower() in {"", "auto", LLM_ROUTER_DEFAULT_MODEL.lower()}:
                context_limit = 0
                context_threshold = 0
            context = {
                "used": max(0, context_used),
                "limit": max(0, context_limit),
                "threshold": max(0, context_threshold),
                "auto_compaction": auto_compaction,
                "model": actual_model,
                "route": str(prepared.get("blend_route") or prepared.get("smart_route") or ""),
                "route_tier": str(active_smart_decision.get("tier") or ""),
                "reasoning": str(active_smart_decision.get("reasoning") or ""),
            }
            usage.update(
                {
                    "context_used": context["used"],
                    "context_limit": context["limit"],
                }
            )
            self._persist_conversation_context(session_profile_dir, conversation_id, context)
            return result, usage
        finally:
            try:
                unregister_gateway_notify(run_id)
            finally:
                _api_request_profile.reset(profile_token)
                page_scope.close()
                close = getattr(session_db, "close", None)
                if callable(close):
                    close()
                if not room_isolated and target_agent_id:
                    _stamp_turn_speaker_metadata(
                        session_profile_dir / "state.db",
                        conversation_id,
                        before_msg_id,
                        target_agent_id,
                        target_agent_name,
                    )
                if room_db is not None:
                    room_db.cleanup()
