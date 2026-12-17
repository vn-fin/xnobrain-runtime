"""Conversations methods for the Hermes runtime adapter."""

import base64
import binascii
import math

from .hermes_support import (
    DEFAULT_CONVERSATION_TITLE,
    DEFAULT_CONVERSATION_TITLE_RE,
    AgentAPIError,
    Any,
    Mapping,
    Path,
    _new_conversation_id,
    asyncio,
    json,
    re,
    route_llm_model,
    sqlite3,
    time,
)

_MAX_MESSAGE_CURSOR_LENGTH = 2048
_MESSAGE_CURSOR_VERSION = 1
_MESSAGE_CURSOR_KEYS = frozenset({"v", "a", "s", "c", "t", "p", "k"})
_ALLOWED_ORDER_COLUMNS = frozenset({"timestamp", "created_at", "id", "rowid"})
_ALLOWED_TIE_COLUMNS = frozenset({"id", "rowid"})
_ROWID_ALIAS = "__xnobrain_rowid"


def _tool_describe_target(raw_args: Any) -> str:
    args = raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            args = json.loads(raw_args)
        except (TypeError, ValueError, json.JSONDecodeError):
            return ""
    if not isinstance(args, Mapping):
        return ""
    for key in ("name", "tool", "tool_name"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _enrich_tool_connectors(
    row_dict: dict[str, Any], profile_dir: Path, names: dict[str, str] | None = None
) -> dict[str, Any]:
    """Attach readable ``connector`` names to persisted ``mcp__xnb...`` tool records.

    ``names`` remembers each server for one read, so a long conversation does
    not load the profile's configuration again for every tool call.
    """
    tool_name = row_dict.get("tool_name")
    raw_calls = row_dict.get("tool_calls")
    needs_tool_name = isinstance(tool_name, str) and tool_name.lower().startswith("mcp__xnb")
    needs_calls = bool(raw_calls) and (
        ("mcp__xnb" in raw_calls.lower())
        if isinstance(raw_calls, str)
        else isinstance(raw_calls, list)
    )
    if not needs_tool_name and not needs_calls:
        return row_dict

    from .managed_mcp import connector_name

    known = {} if names is None else names

    def resolve(name: str) -> str:
        server = name.lower().split("__")[1]
        if server not in known:
            known[server] = connector_name(name, profile=profile_dir)
        return known[server]

    if needs_tool_name:
        connector = resolve(tool_name)
        if connector:
            row_dict["connector"] = connector

    if needs_calls:
        was_str = isinstance(raw_calls, str)
        calls: Any = raw_calls
        if was_str:
            try:
                calls = json.loads(raw_calls)
            except (TypeError, ValueError, json.JSONDecodeError):
                calls = None
        if isinstance(calls, list):
            changed = False
            enriched: list[Any] = []
            for item in calls:
                if not isinstance(item, Mapping):
                    enriched.append(item)
                    continue
                fn = item.get("function")
                name = str(
                    (fn.get("name") if isinstance(fn, Mapping) else None) or item.get("name") or ""
                ).strip()
                target = ""
                if name.lower().startswith("mcp__xnb"):
                    target = name
                elif name == "tool_describe":
                    raw_args = (
                        fn.get("arguments") if isinstance(fn, Mapping) else item.get("arguments")
                    )
                    candidate = _tool_describe_target(raw_args)
                    if candidate.lower().startswith("mcp__xnb"):
                        target = candidate
                connector = resolve(target) if target else ""
                if connector and not item.get("connector"):
                    copied = dict(item)
                    copied["connector"] = connector
                    enriched.append(copied)
                    changed = True
                else:
                    enriched.append(item)
            if changed:
                row_dict["tool_calls"] = (
                    json.dumps(enriched, separators=(",", ":")) if was_str else enriched
                )
    return row_dict


def _has_tool_calls(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, tuple)):
        return len(value) > 0
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped in {"[]", "null", "None"}:
            return False
        try:
            parsed = json.loads(stripped)
        except (TypeError, ValueError):
            return True
        if isinstance(parsed, list):
            return len(parsed) > 0
        return bool(parsed)
    return bool(value)


# Text the engine (agent.context_compressor) writes around a compaction summary.
_SUMMARY_STARTS = ("[CONTEXT COMPACTION", "[CONTEXT SUMMARY]:")
_SUMMARY_END = (
    "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
)
_MERGED_HEADER = "[PRIOR CONTEXT — for reference only; not a new message]"
_MERGED_DELIMITER = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
_ENCODED_LIST = "\x00json:"
_COPY_METADATA = ("display_kind", "display_metadata")


def _without_compaction_summary(content: str) -> str:
    """Drop the engine's summary from a message and keep the real text merged with it."""
    if content.startswith(_ENCODED_LIST):
        try:
            parts = json.loads(content[len(_ENCODED_LIST) :])
        except ValueError:
            return content
        if not isinstance(parts, list):
            return content
        kept = []
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part = {**part, "text": _without_compaction_summary(part["text"])}
                if not part["text"].strip():
                    continue
            kept.append(part)
        return _ENCODED_LIST + json.dumps(kept) if kept else ""
    before, delimiter, _ = content.partition(_MERGED_DELIMITER)
    before = before.strip()
    if delimiter or before.startswith(_MERGED_HEADER):
        return before.removeprefix(_MERGED_HEADER).strip()
    if before.startswith(_SUMMARY_STARTS):
        return content.partition(_SUMMARY_END)[2].strip()
    return content


def _compaction_display_plan(
    conn: sqlite3.Connection, session_id: str
) -> tuple[set[Any], dict[Any, dict[str, Any]]]:
    """Return the message ids to hide and the field patches for a readable history.

    Compaction archives the live rows (active=0, compacted=1) and inserts copies of
    some of them next to a summary. History shows every real message once, under its
    original id and text. Rows with active=0, compacted=0 were undone by the user.
    """
    hidden: set[Any] = set()
    patches: dict[Any, dict[str, Any]] = {}
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
    if not {"id", "role", "content", "timestamp"} <= columns:
        return hidden, patches
    active = "COALESCE(active, 1)" if "active" in columns else "1"
    compacted = "COALESCE(compacted, 0)" if "compacted" in columns else "0"
    # instr, not LIKE: LIKE stops at the NUL that starts encoded list content.
    marks = (*_SUMMARY_STARTS, _MERGED_HEADER.partition(" —")[0])
    touched = conn.execute(
        f"SELECT 1 FROM messages WHERE session_id = ? AND ({active} = 0"
        f"{' OR instr(content, ?) > 0' * len(marks)}) LIMIT 1",
        (session_id, *marks),
    ).fetchone()
    if touched is None:
        return hidden, patches

    optional = ("tool_call_id", "tool_calls", "tool_name", *_COPY_METADATA)
    selected = ["id", "role", "content", "timestamp", *(c for c in optional if c in columns)]
    rows = [
        dict(row)
        for row in conn.execute(
            f"SELECT {', '.join(selected)}, {active} AS active, {compacted} AS compacted "
            "FROM messages WHERE session_id = ? ORDER BY rowid",
            (session_id,),
        )
    ]
    # A compaction rewrites the live rows as a new generation. A repeated timestamp
    # shows that one began; within a generation, new messages only move forward in
    # time, so a row followed by an older one was written by the compaction itself.
    keys = [(row["role"], row["timestamp"], row.get("tool_call_id")) for row in rows]
    last_index = {key: index for index, key in enumerate(keys)}
    generation_of: list[int] = []
    generation = 0
    in_generation: set[Any] = set()
    for index, row in enumerate(rows):
        starts_live = index > 0 and rows[index - 1]["compacted"] and not row["compacted"]
        if starts_live or (row["timestamp"] is not None and keys[index] in in_generation):
            generation += 1
            in_generation = set()
        in_generation.add(keys[index])
        generation_of.append(generation)
    reinserted = [False] * len(rows)
    earliest_later = math.inf
    for index in range(len(rows) - 1, -1, -1):
        if index + 1 < len(rows) and generation_of[index] != generation_of[index + 1]:
            earliest_later = math.inf
        stamp = rows[index]["timestamp"]
        if isinstance(stamp, (int, float)):
            reinserted[index] = stamp > earliest_later
            earliest_later = min(earliest_later, stamp)

    def opens_generation(index: int) -> bool:
        """Tell a summary at the head of a generation from a message before it."""
        if index + 1 == len(rows) or last_index[keys[index]] != index:
            return False
        stamp, following = rows[index]["timestamp"], rows[index + 1]["timestamp"]
        if not isinstance(stamp, (int, float)) or not isinstance(following, (int, float)):
            return False
        # The engine stamps rows that have no time one microsecond apart.
        return following - stamp < 2e-6

    groups: list[list[dict[str, Any]]] = []
    archived_times: set[Any] = set()
    archived_by_time: dict[Any, list[dict[str, Any]]] = {}
    archived_by_text: dict[Any, list[dict[str, Any]]] = {}
    follows_archive = False
    for index, row in enumerate(rows):
        starts_generation = follows_archive and not row["compacted"]
        follows_archive = bool(row["compacted"])
        time_key = keys[index]
        content = row["content"]
        # Only a compaction writes summaries; the same text pasted by a user stays.
        if isinstance(content, str) and (
            reinserted[index]
            or starts_generation
            or time_key in archived_times
            or opens_generation(index)
        ):
            content = _without_compaction_summary(content)
            if (
                content != row["content"]
                and not content
                and row["role"] != "tool"
                and not _has_tool_calls(row.get("tool_calls"))
            ):
                hidden.add(row["id"])
                continue
        text_key = (
            row["role"],
            content,
            row.get("tool_call_id"),
            row.get("tool_calls"),
            row.get("tool_name"),
        )
        # Copies keep the original timestamp even when their text was rewritten. Chat
        # platforms only give whole seconds, which two real messages can share.
        # shortcut: a rewritten copy with a whole-second timestamp is shown again.
        if isinstance(row["timestamp"], float) and not row["timestamp"].is_integer():
            group_key: Any = time_key
        else:
            group_key = (*time_key, text_key)
        group = archived_by_time.get(group_key) if row["timestamp"] is not None else None
        if group is None and reinserted[index]:
            # Some copies are stamped with the compaction time instead.
            group = archived_by_text.get(text_key)
        if group is None:
            group = []
            groups.append(group)
            if content != row["content"]:
                patches[row["id"]] = {"content": content}
        else:
            hidden.add(row["id"])
        group.append(row)
        if row["compacted"]:
            archived_times.add(time_key)
            archived_by_time[group_key] = group
            archived_by_text[text_key] = group

    for group in groups:
        original, newest = group[0], group[-1]
        if not newest["active"] and not newest["compacted"]:
            hidden.update(row["id"] for row in group)
            continue
        for key in _COPY_METADATA:
            value = next((row[key] for row in reversed(group) if row.get(key)), None)
            if value and not original.get(key):
                patches.setdefault(original["id"], {})[key] = value
    return hidden, patches


def _question_links(conn: sqlite3.Connection, session_id: str, hidden: set[Any]) -> dict[Any, Any]:
    """Map each visible answer to the id of the visible question that started its turn.

    A turn ends at its answer, so an answer whose question row is missing or undone
    gets no link instead of the previous question.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
    if not {"id", "role", "content"} <= columns:
        return {}
    # User text can hold whole attachments, so only answers bring their content.
    selected = ["id", "role", "CASE WHEN role = 'assistant' THEN content END AS content"]
    optional = ("finish_reason", "tool_calls", "active", "compacted")
    selected += [column for column in optional if column in columns]
    links: dict[Any, Any] = {}
    question = None
    for raw_row in conn.execute(
        f"SELECT {', '.join(selected)} FROM messages WHERE session_id = ? ORDER BY rowid",
        (session_id,),
    ):
        row = dict(raw_row)
        if row["id"] in hidden:
            # Compaction copies do not start a turn; a question the user undid does.
            if row["role"] == "user" and row.get("active") == 0 and not row.get("compacted"):
                question = None
        elif row["role"] == "user":
            question = row["id"]
        elif _is_visible_message(row):
            if question is not None:
                links[row["id"]] = question
            question = None
    return links


def _is_visible_message(row: Mapping[str, Any]) -> bool:
    role = str(row.get("role") or "").strip().lower()
    if role == "user":
        return True
    if role != "assistant":
        return False
    finish_reason = str(row.get("finish_reason") or "").strip().lower()
    if finish_reason == "tool_calls":
        return False
    has_tools = _has_tool_calls(row.get("tool_calls"))
    content = str(row.get("content") or "").strip()
    if finish_reason == "stop":
        return bool(content) or not has_tools
    return (not has_tools) and bool(content)


def _is_turn_activity_row(row: Mapping[str, Any]) -> bool:
    role = str(row.get("role") or "").strip().lower()
    if role == "tool":
        return True
    return role == "assistant" and not _is_visible_message(row)


def _valid_primary_cursor_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, str)


def _valid_tie_cursor_value(value: Any, tie_col: str) -> bool:
    if isinstance(value, bool):
        return False
    if tie_col == "rowid":
        return isinstance(value, int)
    if isinstance(value, int):
        return True
    return isinstance(value, str) and bool(value)


def _encode_messages_cursor(
    *,
    agent_id: str,
    session_id: str,
    order_col: str,
    tie_col: str,
    primary_value: Any,
    tie_value: Any,
) -> str:
    payload = {
        "v": _MESSAGE_CURSOR_VERSION,
        "a": agent_id,
        "s": session_id,
        "c": order_col,
        "t": tie_col,
        "p": primary_value,
        "k": tie_value,
    }
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(encoded).decode("ascii")


def _decode_messages_cursor(
    cursor: str,
    *,
    agent_id: str,
    session_id: str,
    expected_order_col: str | None = None,
    expected_tie_col: str | None = None,
) -> tuple[str, str, Any, Any]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > _MAX_MESSAGE_CURSOR_LENGTH:
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    if any(ch.isspace() for ch in cursor):
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    try:
        raw_bytes = base64.urlsafe_b64decode(cursor.encode("ascii"))
        if base64.urlsafe_b64encode(raw_bytes).decode("ascii") != cursor:
            raise ValueError("non-canonical cursor encoding")
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        ) from exc
    if (
        not isinstance(payload, dict)
        or set(payload.keys()) != _MESSAGE_CURSOR_KEYS
        or payload.get("v") != _MESSAGE_CURSOR_VERSION
    ):
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    if payload.get("a") != agent_id or payload.get("s") != session_id:
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    order_col = payload.get("c")
    tie_col = payload.get("t")
    if order_col not in _ALLOWED_ORDER_COLUMNS or tie_col not in _ALLOWED_TIE_COLUMNS:
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    if expected_order_col is not None and order_col != expected_order_col:
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    if expected_tie_col is not None and tie_col != expected_tie_col:
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    primary_value = payload.get("p")
    tie_value = payload.get("k")
    if not _valid_primary_cursor_value(primary_value) or not _valid_tie_cursor_value(
        tie_value, tie_col
    ):
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    if order_col == tie_col and primary_value != tie_value:
        raise AgentAPIError(
            "invalid messages cursor",
            code="invalid_messages_cursor",
            status=422,
        )
    return order_col, tie_col, primary_value, tie_value


class ConversationsMixin:
    def list_conversations(
        self, raw_name: Any, body: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        name = self._agent_name(raw_name)
        profile_dir = self._require_profile(name)
        body = body or {}
        page = max(1, int(body.get("page") or 1))
        limit = max(1, min(int(body.get("limit") or 50), 1000))
        team_id = str(body.get("team_id") or "").strip() or None
        include_children = bool(body.get("include_children", False))
        rows = self._sessions(
            profile_dir,
            limit=limit + 1,
            offset=(page - 1) * limit,
            team_id=team_id,
            include_children=include_children,
        )
        return {
            "object": "xnobrain.agent_conversations",
            "agent": name,
            "conversations": rows[:limit],
            "pagination": {"page": page, "limit": limit, "has_more": len(rows) > limit},
        }

    def create_conversation(self, raw_name: Any, body: Mapping[str, Any]) -> dict[str, Any]:
        name = self._agent_name(raw_name)
        profile_dir = self._require_profile(name)
        if not isinstance(body, Mapping):
            raise AgentAPIError(
                "request body must be an object", code="invalid_conversation_request"
            )
        session_id = self._session_id(
            body.get("id")
            or body.get("session_id")
            or body.get("conversation_id")
            or _new_conversation_id()
        )
        title = self._conversation_title(body)
        model = self._conversation_model(profile_dir, body)
        team_id = str(body.get("team_id") or "").strip() or None
        model_config = (
            {"xnobrain_team_id": team_id, "xnobrain_context": {"team_id": team_id}}
            if team_id
            else None
        )
        default_title = title is None or title.casefold() == DEFAULT_CONVERSATION_TITLE.casefold()
        with self._conversation_lock:
            if self._session(profile_dir, session_id) is not None:
                raise AgentAPIError(
                    "conversation already exists",
                    code="conversation_exists",
                    status=409,
                )
            for _attempt in range(100):
                if default_title:
                    title = self._next_default_conversation_title(profile_dir)
                try:
                    self._create_session(
                        profile_dir,
                        session_id,
                        model=model,
                        title=title,
                        model_config=model_config,
                    )
                    break
                except AgentAPIError as exc:
                    # Another process can claim the next numbered title between
                    # our read and insert. Re-read and continue the sequence;
                    # the insert is atomic, so no empty session is left behind.
                    if default_title and exc.code == "conversation_name_exists":
                        continue
                    raise
            else:
                raise AgentAPIError(
                    "could not allocate a conversation name",
                    code="conversation_name_conflict",
                    status=409,
                )
        return self.get_conversation(name, session_id)

    def update_conversation(
        self,
        raw_name: Any,
        raw_session_id: Any,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        name = self._agent_name(raw_name)
        profile_dir = self._require_profile(name)
        if not isinstance(body, Mapping):
            raise AgentAPIError(
                "request body must be an object", code="invalid_conversation_request"
            )
        session_id = self._session_id(raw_session_id)
        if self._session(profile_dir, session_id) is None:
            raise AgentAPIError(
                f"Conversation not found: {session_id}",
                code="conversation_not_found",
                status=404,
            )
        title = self._conversation_title(body)
        if title is None:
            raise AgentAPIError("name is required", code="invalid_conversation_request")
        self._update_session_title(profile_dir, session_id, title)
        return self.get_conversation(name, session_id)

    def delete_conversation(self, raw_name: Any, raw_session_id: Any) -> dict[str, Any]:
        name = self._agent_name(raw_name)
        profile_dir = self._require_profile(name)
        session_id = self._session_id(raw_session_id)
        if self._session(profile_dir, session_id) is None:
            raise AgentAPIError(
                f"Conversation not found: {session_id}",
                code="conversation_not_found",
                status=404,
            )
        self._delete_session(profile_dir, session_id)
        return {
            "object": "xnobrain.agent_conversation_delete",
            "agent": name,
            "id": session_id,
            "deleted": True,
        }

    def get_conversation_summary(self, raw_name: Any, raw_session_id: Any) -> dict[str, Any]:
        name = self._agent_name(raw_name)
        profile_dir = self._require_profile(name)
        session_id = self._session_id(raw_session_id)
        session = self._session(profile_dir, session_id)
        if session is None:
            raise AgentAPIError(
                f"Conversation not found: {session_id}",
                code="conversation_not_found",
                status=404,
            )
        return {
            "object": "xnobrain.agent_conversation",
            "agent": name,
            "conversation": session,
        }

    def get_conversation(self, raw_name: Any, raw_session_id: Any) -> dict[str, Any]:
        summary = self.get_conversation_summary(raw_name, raw_session_id)
        name = summary["agent"]
        profile_dir = self._require_profile(name)
        session_id = summary["conversation"]["id"]
        return {
            **summary,
            "messages": self._messages(profile_dir, session_id),
        }

    def list_conversation_messages(
        self,
        raw_name: Any,
        raw_session_id: Any,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        name = self._agent_name(raw_name)
        profile_dir = self._require_profile(name)
        session_id = self._session_id(raw_session_id)
        if self._session(profile_dir, session_id) is None:
            raise AgentAPIError(
                f"Conversation not found: {session_id}",
                code="conversation_not_found",
                status=404,
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise AgentAPIError(
                "limit must be between 1 and 100",
                code="invalid_pagination_limit",
                status=422,
            )
        return self._messages_page(
            profile_dir,
            name,
            session_id,
            limit=limit,
            cursor=cursor,
        )

    async def compact_conversation(
        self,
        raw_name: Any,
        raw_session_id: Any,
        *,
        focus: str = "",
    ) -> dict[str, Any]:
        """Compact one persisted session in place without adding a chat message."""
        name = self._agent_name(raw_name)
        profile_dir = self._require_profile(name)
        session_id = self._session_id(raw_session_id)
        session = self._session(profile_dir, session_id)
        if session is None:
            raise AgentAPIError(
                f"Conversation not found: {session_id}",
                code="conversation_not_found",
                status=404,
            )

        compact_key = f"{name}:{session_id}"
        with self._registry_lock:
            if compact_key in self._compacting_sessions:
                raise AgentAPIError(
                    "conversation context is already being compacted",
                    code="conversation_compacting",
                    status=409,
                )
            if any(
                state.get("agent") == name and state.get("conversation_id") == session_id
                for state in self._active_runs.values()
            ):
                raise AgentAPIError(
                    "wait for the active response to finish before compacting context",
                    code="conversation_running",
                    status=409,
                )
            self._compacting_sessions.add(compact_key)

        try:
            result = await asyncio.to_thread(
                self._compact_conversation_sync,
                name,
                profile_dir,
                session_id,
                str(session.get("model") or ""),
                focus[:500],
            )
            self._persist_conversation_context(
                profile_dir,
                session_id,
                {
                    "used": result["after_tokens"],
                    "limit": result["context_limit"],
                    "threshold": result["context_threshold"],
                    "auto_compaction": result["auto_compaction"],
                    "model": result["model"],
                },
            )
            return result
        finally:
            with self._registry_lock:
                self._compacting_sessions.discard(compact_key)

    def _compact_conversation_sync(
        self,
        name: str,
        profile_dir: Path,
        session_id: str,
        selected_model: str,
        focus: str,
    ) -> dict[str, Any]:
        from agent.model_metadata import estimate_request_tokens_rough
        from gateway.config import PlatformConfig
        from gateway.platforms.api_server import APIServerAdapter, _api_request_profile
        from gateway.run import _profile_runtime_scope
        from gateway.session_context import clear_session_vars

        session_db = self._session_db(profile_dir)
        adapter = APIServerAdapter(PlatformConfig(enabled=True))
        adapter._session_db = session_db
        adapter._profile_scope = lambda _profile: _profile_runtime_scope(profile_dir)
        profile_token = _api_request_profile.set(name)
        session_tokens = adapter._bind_api_server_session(
            chat_id=session_id,
            session_key=session_id,
            session_id=session_id,
        )
        agent = None
        try:
            history = session_db.get_messages_as_conversation(session_id)
            if len(history) < 4:
                raise AgentAPIError(
                    "there is not enough conversation history to compact",
                    code="compact_not_enough_history",
                    status=422,
                )
            route = {"model": selected_model} if selected_model else None
            with _profile_runtime_scope(profile_dir):
                agent = adapter._create_agent(
                    session_id=session_id,
                    gateway_session_key=session_id,
                    route=route,
                )
                agent._end_session_on_close = False
                # Browser sessions retain one durable route and ID for life.
                agent.compression_in_place = True
                agent._print_fn = lambda *args, **kwargs: None
                compressor = getattr(agent, "context_compressor", None)
                if compressor is None or not compressor.has_content_to_compress(history):
                    raise AgentAPIError(
                        "there is not enough compressible context yet",
                        code="compact_nothing_to_do",
                        status=422,
                    )
                system_prompt = getattr(agent, "_cached_system_prompt", "") or ""
                tools = getattr(agent, "tools", None) or None
                before_tokens = estimate_request_tokens_rough(
                    history,
                    system_prompt=system_prompt,
                    tools=tools,
                )
                compressed, _ = agent._compress_context(
                    history,
                    system_prompt,
                    approx_tokens=before_tokens,
                    focus_topic=focus or None,
                    task_id=session_id,
                    force=True,
                )
                if getattr(agent, "_compression_skipped_due_to_lock", None):
                    raise AgentAPIError(
                        "conversation context is already being compacted",
                        code="conversation_compacting",
                        status=409,
                    )
                if bool(getattr(compressor, "_last_compress_aborted", False)):
                    raise AgentAPIError(
                        "the context summary could not be generated; no messages were changed",
                        code="compact_summary_failed",
                        status=502,
                    )
                if not bool(getattr(agent, "_last_compaction_in_place", False)):
                    raise AgentAPIError(
                        "context compaction made no changes",
                        code="compact_nothing_to_do",
                        status=422,
                    )
                after_tokens = estimate_request_tokens_rough(
                    compressed,
                    system_prompt=getattr(agent, "_cached_system_prompt", "") or system_prompt,
                    tools=getattr(agent, "tools", None) or tools,
                )
                return {
                    "conversation_id": session_id,
                    "before_tokens": max(0, int(before_tokens)),
                    "after_tokens": max(0, int(after_tokens)),
                    "messages_before": len(history),
                    "messages_after": len(compressed),
                    "focus": focus,
                    "in_place": True,
                    "model": str(getattr(agent, "model", "") or selected_model),
                    "context_limit": max(0, int(getattr(compressor, "context_length", 0) or 0)),
                    "context_threshold": max(
                        0, int(getattr(compressor, "threshold_tokens", 0) or 0)
                    ),
                    "auto_compaction": bool(getattr(agent, "compression_enabled", False)),
                }
        except AgentAPIError:
            raise
        except Exception as exc:
            raise AgentAPIError(
                "context compaction failed; no chat message was added",
                code="compact_failed",
                status=502,
            ) from exc
        finally:
            if agent is not None:
                try:
                    agent.close()
                except Exception:
                    pass
            clear_session_vars(session_tokens)
            _api_request_profile.reset(profile_token)
            close = getattr(session_db, "close", None)
            if callable(close):
                close()

    def _conversation_title(self, body: Mapping[str, Any]) -> str | None:
        if "name" in body:
            return self._nullable_text(body["name"], field="name", max_chars=256)
        if "title" in body:
            return self._nullable_text(body["title"], field="title", max_chars=256)
        return None

    def _title_from_first_message(self, message: Any) -> str:
        """Build a short, stable fallback title from the first message."""
        candidates = []
        for line in str(message or "").splitlines():
            text = re.sub(r"^\s*(?:[-*+#>]|[0-9]+[.)])\s*", "", line).strip()
            if not text or re.fullmatch(r"`[^`]+`", text):
                continue
            text = re.sub(r"`([^`]+)`", r"\1", text)
            text = re.sub(r"\s+", " ", text).strip(" \t\r\n\"'")
            if text:
                candidates.append(text)
        title = candidates[0] if candidates else "Conversation"
        if len(title) > 48:
            shortened = title[:45].rsplit(" ", 1)[0].rstrip(".,:;- ")
            title = (shortened or title[:45]).rstrip() + "…"
        return title[0].upper() + title[1:] if title else "Conversation"

    def _conversation_has_default_title(self, profile_dir: Path, session_id: str) -> bool:
        with self._conversation_lock:
            session = self._session(profile_dir, session_id)
            current = str((session or {}).get("title") or "").strip()
            return bool(DEFAULT_CONVERSATION_TITLE_RE.fullmatch(current))

    def _clean_generated_title(self, value: Any) -> str:
        title = re.sub(r"\s+", " ", str(value or "")).strip(" \t\r\n\"'`*_#")
        title = re.sub(r"^(?:title|conversation title)\s*:\s*", "", title, flags=re.I)
        title = title.strip(" \t\r\n\"'`*_#")
        title = title.rstrip(".!?:;, -")
        words = title.split()
        if len(words) > 7:
            title = " ".join(words[:7])
        if len(title) > 48:
            title = title[:48].rsplit(" ", 1)[0].rstrip(".,:;- ")
        return title

    async def _summarize_conversation_title(self, message: Any, model: str) -> str:
        try:
            generated = await asyncio.wait_for(
                self.llm_router.generate_conversation_title(str(message or ""), model),
                timeout=20,
            )
            return self._clean_generated_title(generated) or self._title_from_first_message(message)
        except Exception:
            return self._title_from_first_message(message)

    def _auto_title_conversation(
        self,
        profile_dir: Path,
        session_id: str,
        message: Any,
        *,
        suggested_title: str | None = None,
    ) -> str | None:
        """Rename a default session after its first successful chat turn."""
        with self._conversation_lock:
            session = self._session(profile_dir, session_id)
            current = str((session or {}).get("title") or "").strip()
            if not DEFAULT_CONVERSATION_TITLE_RE.fullmatch(current):
                return current or None
            base = self._clean_generated_title(suggested_title) or self._title_from_first_message(
                message
            )
            for index in range(1, 101):
                suffix = "" if index == 1 else f" {index}"
                candidate = base[: max(1, 256 - len(suffix))].rstrip() + suffix
                try:
                    self._update_session_title(profile_dir, session_id, candidate)
                    return candidate
                except AgentAPIError as exc:
                    if exc.code != "conversation_name_exists":
                        return None
            return None

    def _next_default_conversation_title(self, profile_dir: Path) -> str:
        db_path = profile_dir / "state.db"
        if not db_path.is_file():
            return DEFAULT_CONVERSATION_TITLE
        conn = self._open_readonly_db(db_path)
        try:
            titles = [
                str(row["title"] or "").strip()
                for row in conn.execute(
                    "SELECT title FROM sessions WHERE title IS NOT NULL"
                ).fetchall()
            ]
        except sqlite3.Error:
            titles = []
        finally:
            conn.close()

        highest = 0
        for title in titles:
            match = DEFAULT_CONVERSATION_TITLE_RE.fullmatch(title)
            if match is None:
                continue
            highest = max(highest, int(match.group(1) or 1))
        return (
            DEFAULT_CONVERSATION_TITLE
            if highest == 0
            else f"{DEFAULT_CONVERSATION_TITLE} {highest + 1}"
        )

    def _conversation_model(self, profile_dir: Path, body: Mapping[str, Any]) -> str:
        if body.get("model"):
            return route_llm_model(self._nonempty_string(body["model"], "model"))
        config = self._read_config(profile_dir)
        model = self._get_nested(config, ("model", "default"), None)
        if not model:
            model = self._get_nested(config, ("model", "model"), "")
        return str(model or "")

    def _session_db(self, profile_dir: Path):
        from hermes_state import SessionDB

        return SessionDB(db_path=profile_dir / "state.db")

    def _create_session(
        self,
        profile_dir: Path,
        session_id: str,
        *,
        model: str,
        title: str | None,
        model_config: Mapping[str, Any] | None = None,
    ) -> None:
        # SessionDB creates the row and assigns its title in two separate
        # transactions. A title conflict therefore used to leave an untitled
        # session behind while the API returned 409. Initialize the native
        # schema first, then insert the row and title together atomically.
        try:
            db = self._session_db(profile_dir)
            close = getattr(db, "close", None)
            if callable(close):
                close()
        except Exception:
            # The SQLite fallback also initializes the small compatible schema
            # used by tests and degraded local installations.
            pass
        self._create_session_sqlite(
            profile_dir,
            session_id,
            model=model,
            title=title,
            model_config=model_config,
        )

    def _create_session_sqlite(
        self,
        profile_dir: Path,
        session_id: str,
        *,
        model: str,
        title: str | None,
        model_config: Mapping[str, Any] | None = None,
    ) -> None:
        db_path = profile_dir / "state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=1.0)
        try:
            self._ensure_session_schema(conn)
            now = time.time()
            model_config_json = (
                json.dumps(dict(model_config), separators=(",", ":")) if model_config else None
            )
            conn.execute(
                "INSERT INTO sessions (id, source, model, model_config, title, started_at) VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, "api", model, model_config_json, title, now),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            if "title" in str(exc).lower():
                raise AgentAPIError(
                    "conversation name already exists",
                    code="conversation_name_exists",
                    status=409,
                ) from exc
            raise AgentAPIError(
                "conversation already exists",
                code="conversation_exists",
                status=409,
            ) from exc
        finally:
            conn.close()

    def _update_session_title(self, profile_dir: Path, session_id: str, title: str) -> None:
        try:
            db = self._session_db(profile_dir)
            db.set_session_title(session_id, title)
            return
        except Exception as exc:
            if "UNIQUE" in str(exc).upper() or "already" in str(exc).lower():
                raise AgentAPIError(
                    "conversation name already exists", code="conversation_name_exists", status=409
                ) from exc
            self._update_session_title_sqlite(profile_dir, session_id, title)

    def _update_session_title_sqlite(self, profile_dir: Path, session_id: str, title: str) -> None:
        conn = sqlite3.connect(profile_dir / "state.db", timeout=1.0)
        try:
            cursor = conn.execute("UPDATE sessions SET title = ? WHERE id = ?", (title, session_id))
            if cursor.rowcount == 0:
                raise AgentAPIError(
                    "conversation not found", code="conversation_not_found", status=404
                )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            raise AgentAPIError(
                "conversation name already exists", code="conversation_name_exists", status=409
            ) from exc
        finally:
            conn.close()

    def _delete_session(self, profile_dir: Path, session_id: str) -> None:
        try:
            db = self._session_db(profile_dir)
            db.delete_session(session_id)
            return
        except Exception:
            self._delete_session_sqlite(profile_dir, session_id)

    def _delete_session_sqlite(self, profile_dir: Path, session_id: str) -> None:
        conn = sqlite3.connect(profile_dir / "state.db", timeout=1.0)
        try:
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            cursor = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            if cursor.rowcount == 0:
                raise AgentAPIError(
                    "conversation not found", code="conversation_not_found", status=404
                )
            conn.commit()
        finally:
            conn.close()

    def _ensure_session_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                user_id TEXT,
                model TEXT,
                model_config TEXT,
                system_prompt TEXT,
                parent_session_id TEXT,
                started_at REAL NOT NULL,
                ended_at REAL,
                end_reason TEXT,
                message_count INTEGER DEFAULT 0,
                tool_call_count INTEGER DEFAULT 0,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                cache_read_tokens INTEGER DEFAULT 0,
                cache_write_tokens INTEGER DEFAULT 0,
                reasoning_tokens INTEGER DEFAULT 0,
                billing_provider TEXT,
                billing_base_url TEXT,
                billing_mode TEXT,
                estimated_cost_usd REAL,
                actual_cost_usd REAL,
                cost_status TEXT,
                cost_source TEXT,
                pricing_version TEXT,
                title TEXT,
                api_call_count INTEGER DEFAULT 0,
                FOREIGN KEY (parent_session_id) REFERENCES sessions(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                role TEXT NOT NULL,
                content TEXT,
                tool_call_id TEXT,
                tool_calls TEXT,
                tool_name TEXT,
                timestamp REAL NOT NULL,
                token_count INTEGER,
                finish_reason TEXT,
                reasoning TEXT,
                reasoning_content TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at DESC)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_title_unique ON sessions(title) WHERE title IS NOT NULL"
        )

    def _latest_session_ids(self, profile_dir: Path) -> dict[str, float]:
        return {
            item["id"]: self._session_sort_value(item)
            for item in self._sessions(profile_dir, limit=500)
            if item.get("id")
        }

    def _detect_changed_session(
        self, before: Mapping[str, float], after: Mapping[str, float]
    ) -> str | None:
        new_ids = [session_id for session_id in after if session_id not in before]
        if new_ids:
            return max(new_ids, key=lambda session_id: after[session_id])
        changed = [
            session_id
            for session_id, started_at in after.items()
            if before.get(session_id) != started_at
        ]
        if changed:
            return max(changed, key=lambda session_id: after[session_id])
        return max(after, key=lambda session_id: after[session_id]) if after else None

    def _sessions(
        self,
        profile_dir: Path,
        *,
        limit: int,
        offset: int = 0,
        team_id: str | None = None,
        include_children: bool = False,
    ) -> list[dict[str, Any]]:
        db_path = profile_dir / "state.db"
        if not db_path.is_file():
            return []
        conn = self._open_readonly_db(db_path)
        try:
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            activity_columns = [
                column
                for column in (
                    "last_active_at",
                    "updated_at",
                    "ended_at",
                    "started_at",
                    "created_at",
                )
                if column in columns
            ]
            where: list[str] = []
            params: list[Any] = []
            if not include_children and "parent_session_id" in columns:
                where.append("COALESCE(parent_session_id, '') = ''")
            if team_id is not None:
                if "model_config" not in columns:
                    return []
                where.append(
                    "(json_valid(model_config) AND ("
                    "json_extract(model_config, '$.xnobrain_team_id') = ? "
                    "OR json_extract(model_config, '$.xnobrain_context.team_id') = ?"
                    "))"
                )
                params.extend((team_id, team_id))
            sql = "SELECT * FROM sessions"
            if where:
                sql += " WHERE " + " AND ".join(where)
            if activity_columns:
                activity_values = [f"COALESCE({column}, 0)" for column in activity_columns]
                activity = (
                    activity_values[0]
                    if len(activity_values) == 1
                    else f"MAX({', '.join(activity_values)})"
                )
                sql += f" ORDER BY {activity} DESC, id DESC"
            else:
                sql += " ORDER BY id DESC"
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, max(0, offset)))
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [self._row_dict(row) for row in rows]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def _session(self, profile_dir: Path, session_id: str) -> dict[str, Any] | None:
        db_path = profile_dir / "state.db"
        if not db_path.is_file():
            return None
        conn = self._open_readonly_db(db_path)
        try:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return self._row_dict(row) if row else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def _messages(self, profile_dir: Path, session_id: str) -> list[dict[str, Any]]:
        db_path = profile_dir / "state.db"
        if not db_path.is_file():
            return []
        conn = self._open_readonly_db(db_path)
        try:
            # One snapshot: a compaction can commit between the plan and the rows.
            conn.execute("BEGIN")
            order_by = self._preferred_order_column(conn, "messages", descending=False)
            hidden, patches = _compaction_display_plan(conn, session_id)
            questions = _question_links(conn, session_id, hidden)
            sql = "SELECT * FROM messages WHERE session_id = ?"
            if order_by:
                sql += f" ORDER BY {order_by} ASC"
            rows = conn.execute(sql, (session_id,)).fetchall()
            from ..chat_images import display_message

            result: list[dict[str, Any]] = []
            names: dict[str, str] = {}
            for row in rows:
                row_dict = self._row_dict(row)
                if row_dict.get("id") in hidden:
                    continue
                row_dict.update(patches.get(row_dict.get("id"), {}))
                if row_dict.get("id") in questions:
                    row_dict["question_id"] = questions[row_dict["id"]]
                result.append(
                    _enrich_tool_connectors(display_message(row_dict), profile_dir, names)
                )
            return result
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def _message_order_spec(self, conn: sqlite3.Connection) -> tuple[str, str] | None:
        try:
            info = conn.execute("PRAGMA table_info(messages)").fetchall()
        except sqlite3.Error:
            return None
        if not info:
            return None
        columns = {row["name"]: row for row in info}
        if "session_id" not in columns:
            return None
        primary_col = next(
            (col for col in ("timestamp", "created_at", "id") if col in columns),
            "rowid",
        )
        id_col = columns.get("id")
        id_is_int_pk = bool(
            id_col is not None
            and int(id_col["pk"] or 0) == 1
            and str(id_col["type"] or "").strip().upper() == "INTEGER"
        )
        tie_col = "id" if id_is_int_pk else "rowid"
        return primary_col, tie_col

    def _messages_page(
        self,
        profile_dir: Path,
        agent_id: str,
        session_id: str,
        *,
        limit: int,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        db_path = profile_dir / "state.db"
        if not db_path.is_file():
            if cursor is not None:
                _decode_messages_cursor(cursor, agent_id=agent_id, session_id=session_id)
            return {"messages": [], "next_cursor": None}
        conn = self._open_readonly_db(db_path)
        try:
            # One snapshot: a compaction can commit between the plan and the rows.
            conn.execute("BEGIN")
            spec = self._message_order_spec(conn)
            if spec is None:
                if cursor is not None:
                    _decode_messages_cursor(cursor, agent_id=agent_id, session_id=session_id)
                return {"messages": [], "next_cursor": None}
            order_col, tie_col = spec
            scan_boundary: tuple[Any, Any] | None = None
            if cursor is not None:
                _, _, primary_val, tie_val = _decode_messages_cursor(
                    cursor,
                    agent_id=agent_id,
                    session_id=session_id,
                    expected_order_col=order_col,
                    expected_tie_col=tie_col,
                )
                scan_boundary = (primary_val, tie_val)

            select_prefix = (
                f"SELECT rowid AS {_ROWID_ALIAS}, * FROM messages"
                if tie_col == "rowid"
                else "SELECT * FROM messages"
            )
            order_clause = (
                f"{tie_col} DESC"
                if order_col == tie_col
                else f"{order_col} DESC, {tie_col} DESC"
            )
            batch_size = max(limit * 4, 64)

            collected_desc: list[tuple[tuple[Any, Any], dict[str, Any]]] = []
            visible_count = 0
            oldest_visible_role = ""
            attaching_activity = False
            has_older_visible = False
            done = False

            hidden, patches = _compaction_display_plan(conn, session_id)
            questions = _question_links(conn, session_id, hidden)
            while not done:
                where_parts = ["session_id = ?"]
                params: list[Any] = [session_id]
                if scan_boundary is not None:
                    b_primary, b_tie = scan_boundary
                    if order_col == tie_col:
                        where_parts.append(f"{tie_col} < ?")
                        params.append(b_tie)
                    elif b_primary is None:
                        where_parts.append(f"({order_col} IS NULL AND {tie_col} < ?)")
                        params.append(b_tie)
                    else:
                        where_parts.append(
                            f"({order_col} IS NULL OR {order_col} < ? "
                            f"OR ({order_col} = ? AND {tie_col} < ?))"
                        )
                        params.extend([b_primary, b_primary, b_tie])
                sql = (
                    f"{select_prefix} WHERE {' AND '.join(where_parts)} "
                    f"ORDER BY {order_clause} LIMIT ?"
                )
                params.append(batch_size)
                rows = conn.execute(sql, params).fetchall()
                if not rows:
                    break

                last_key: tuple[Any, Any] | None = None
                for raw_row in rows:
                    row_dict = self._row_dict(raw_row)
                    tie_value = (
                        row_dict.pop(_ROWID_ALIAS)
                        if tie_col == "rowid"
                        else row_dict.get(tie_col)
                    )
                    primary_value = tie_value if order_col == tie_col else row_dict.get(order_col)
                    row_key = (primary_value, tie_value)
                    last_key = row_key

                    if row_dict.get("id") in hidden:
                        continue
                    row_dict.update(patches.get(row_dict.get("id"), {}))
                    if row_dict.get("id") in questions:
                        row_dict["question_id"] = questions[row_dict["id"]]

                    is_visible = _is_visible_message(row_dict)
                    if visible_count < limit:
                        collected_desc.append((row_key, row_dict))
                        if is_visible:
                            visible_count += 1
                            oldest_visible_role = str(row_dict.get("role") or "").strip().lower()
                            if visible_count == limit:
                                attaching_activity = oldest_visible_role == "assistant"
                    else:
                        if is_visible:
                            has_older_visible = True
                            done = True
                            break
                        if attaching_activity:
                            if _is_turn_activity_row(row_dict):
                                collected_desc.append((row_key, row_dict))
                            else:
                                attaching_activity = False

                if done or len(rows) < batch_size or last_key is None or last_key == scan_boundary:
                    break
                scan_boundary = last_key

            if visible_count == 0:
                return {"messages": [], "next_cursor": None}

            from ..chat_images import display_message

            names: dict[str, str] = {}
            messages = [
                _enrich_tool_connectors(display_message(row_dict), profile_dir, names)
                for _, row_dict in reversed(collected_desc)
            ]
            next_cursor: str | None = None
            if has_older_visible and collected_desc:
                oldest_primary, oldest_tie = collected_desc[-1][0]
                next_cursor = _encode_messages_cursor(
                    agent_id=agent_id,
                    session_id=session_id,
                    order_col=order_col,
                    tie_col=tie_col,
                    primary_value=oldest_primary,
                    tie_value=oldest_tie,
                )
            return {"messages": messages, "next_cursor": next_cursor}
        except AgentAPIError:
            raise
        except sqlite3.Error:
            return {"messages": [], "next_cursor": None}
        finally:
            conn.close()

    def _persist_conversation_context(
        self,
        profile_dir: Path,
        session_id: str,
        context: Mapping[str, Any],
    ) -> None:
        """Persist the last real prompt occupancy without changing Hermes' schema."""
        if not int(context.get("used") or 0) and not int(context.get("limit") or 0):
            return
        conn = sqlite3.connect(profile_dir / "state.db", timeout=1.0)
        try:
            row = conn.execute(
                "SELECT model_config FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return
            try:
                model_config = json.loads(row[0]) if row[0] else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                model_config = {}
            if not isinstance(model_config, dict):
                model_config = {}
            existing_ctx = model_config.get("xnobrain_context")
            existing_team_id = model_config.get("xnobrain_team_id") or (
                existing_ctx.get("team_id") if isinstance(existing_ctx, dict) else None
            )
            stored_context: dict[str, Any] = {
                "used": max(0, int(context.get("used") or 0)),
                "limit": max(0, int(context.get("limit") or 0)),
                "model": str(context.get("model") or ""),
            }
            if existing_team_id:
                stored_context["team_id"] = str(existing_team_id)
                model_config["xnobrain_team_id"] = str(existing_team_id)
            if context.get("route"):
                stored_context["route"] = str(context["route"])
                stored_context["route_tier"] = str(context.get("route_tier") or "")
                stored_context["reasoning"] = str(context.get("reasoning") or "")
            threshold = max(0, int(context.get("threshold") or 0))
            if threshold:
                stored_context["threshold"] = threshold
                stored_context["auto_compaction"] = bool(context.get("auto_compaction"))
            model_config["xnobrain_context"] = stored_context
            conn.execute(
                "UPDATE sessions SET model_config = ? WHERE id = ?",
                (json.dumps(model_config, separators=(",", ":")), session_id),
            )
            conn.commit()
        except sqlite3.Error:
            # Context telemetry must never make a successful chat turn fail.
            pass
        finally:
            conn.close()

    def _open_readonly_db(self, path: Path) -> sqlite3.Connection:
        uri = f"file:{path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _preferred_order_column(
        self,
        conn: sqlite3.Connection,
        table: str,
        *,
        descending: bool = True,
    ) -> str | None:
        try:
            columns = {
                row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
        except sqlite3.Error:
            return None
        candidates = (
            ("started_at", "updated_at", "created_at", "timestamp", "id")
            if descending
            else ("timestamp", "created_at", "id")
        )
        for column in candidates:
            if column in columns:
                return column
        return None

    def _row_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in row.keys():
            value = row[key]
            if key.endswith("_config") and isinstance(value, str) and value:
                try:
                    decoded = json.loads(value)
                    result[key] = decoded
                    if key == "model_config" and isinstance(decoded, dict):
                        ctx = decoded.get("xnobrain_context")
                        team_id = decoded.get("xnobrain_team_id") or (
                            ctx.get("team_id") if isinstance(ctx, dict) else None
                        )
                        if team_id:
                            result["team_id"] = str(team_id)
                    continue
                except Exception:
                    pass
            result[key] = value
        return result
