"""Organization channel bots built on the existing agent and channel services."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx

from ..integrations import control_channel_credentials, zalo_channels
from ..integrations.channel_bot_workspace import BOT_FILE, blocked_bot_profile
from ..integrations.channel_platforms import get_platform
from ..repositories.channels import DEFAULT_GROUP_DAILY_LIMIT, MAX_GROUP_DAILY_LIMIT
from ..trusted_context import TrustedRequestContext
from .base import ServiceError, iso
from .constants import SAFE_TOOLSETS

try:  # pragma: no cover - exercised only when the system tz database is absent
    from zoneinfo import ZoneInfo

    _ACTIVITY_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:  # pragma: no cover - fixed-offset fallback
    _ACTIVITY_TIMEZONE = timezone.utc

_LOGGER = logging.getLogger(__name__)
V2_CHANNELS = {
    "Telegram": "telegram",
    "Zalo": "zalo_bot",
    "ZaloCN": "zalo",
    "Slack": "slack",
}
SUPPORTED_CHANNELS = frozenset(V2_CHANNELS.values())
_V2_BY_INTERNAL = {internal: name for name, internal in V2_CHANNELS.items()}
BOT_STATUSES = frozenset({"draft", "active", "paused"})
_DEFAULT_TONE = "Thân thiện, chuyên nghiệp"
_MAX_PROMPT_CHARS = 19_000
_MAX_ACTIVITY_ITEMS = 200
_MAX_NAME_ATTEMPTS = 20
_MAX_ACTIVITY_TEXT = 280
_ACTIVITY_PAGE = 50
_TELEGRAM_GET_ME = "https://api.telegram.org/bot{}/getMe"
_TELEGRAM_LEAVE_CHAT = "https://api.telegram.org/bot{}/leaveChat"
_ZALO_BOT_GET_ME = "https://bot-api.zaloplatforms.com/bot{}/getMe"
_SLACK_AUTH_TEST = "https://slack.com/api/auth.test"
_SLACK_CONVERSATIONS_LEAVE = "https://slack.com/api/conversations.leave"
# Only these platform APIs expose a bot-initiated leave-group call today. The
# Zalo Bot API and the personal Zalo bridge have no such endpoint.
_LEAVE_SUPPORTED_CHANNELS = frozenset({"telegram", "slack"})
_HTTP_TIMEOUT_SECONDS = 5.0
# A personal Zalo login runs through the channel bridge; the dashboard session
# only tracks the QR shown on screen.
_ZALO_QR_TTL_SECONDS = 120.0
_ZALO_QR_START_SECONDS = 20.0
_ZALO_QR_POLL_SECONDS = 0.5
_LIMIT_NOTICE_MARKERS = ("lượt hỏi hôm nay", "quay lại vào ngày mai", "bot turns for today")
# A channel bot answers people outside the organization, so it never gets
# shell, code execution or desktop control, whatever the agent itself allows.
_CHANNEL_BOT_BLOCKED_TOOLSETS = frozenset({"terminal", "code_execution", "computer_use"})
_TOOL_LABELS = {
    "browser": "Trình duyệt web",
    "file": "Đọc/ghi tệp",
    "vision": "Xem ảnh",
    "session_search": "Tìm trong hội thoại cũ",
    "skills": "Kỹ năng",
    "terminal": "Dòng lệnh",
    "code_execution": "Chạy mã",
    "image_gen": "Tạo ảnh",
    "todo": "Danh sách việc",
    "tts": "Đọc thành tiếng",
    "video": "Xem video",
    "video_gen": "Tạo video",
    "computer_use": "Điều khiển máy",
    "context_engine": "Bộ nhớ ngữ cảnh",
    "web": "Tìm trên web",
    "x_search": "Tìm trên X",
}


def _complete_png(encoded: str) -> bool:
    try:
        return base64.b64decode(encoded, validate=True).endswith(b"IEND\xaeB`\x82")
    except (ValueError, TypeError):
        return False


def _v2_channel(internal: object) -> str:
    return _V2_BY_INTERNAL.get(str(internal or ""), "")


def _internal_channel(value: object) -> str | None:
    return V2_CHANNELS.get(str(value or "").strip())


def _day_key(moment: float | None = None) -> str:
    current = time.time() if moment is None else float(moment)
    return datetime.fromtimestamp(current, tz=timezone.utc).astimezone(
        _ACTIVITY_TIMEZONE
    ).date().isoformat()


def _text(value: Any, limit: int = 200) -> str:
    return " ".join(str(value or "").split())[:limit]


def _list(value: Any, limit: int = 100) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    result: list[str] = []
    for entry in value:
        item = _text(entry)
        if item and item not in result:
            result.append(item)
        if len(result) >= limit:
            break
    return result


def _context(value: Any) -> dict[str, list[dict[str, str]]]:
    context = {"members": [], "products": [], "files": []}
    if not isinstance(value, Mapping):
        return context
    for key in context:
        items = value.get(key)
        if not isinstance(items, list):
            continue
        for entry in items[:50]:
            if not isinstance(entry, Mapping):
                continue
            name = _text(entry.get("name"))
            note = _text(entry.get("note"), 1000)
            if name or note:
                context[key].append({"name": name, "note": note})
    return context


def default_config() -> dict[str, Any]:
    return {
        "prompt": "",
        "tone": _DEFAULT_TONE,
        "language": "Tiếng Việt",
        "rules": [],
        "filters": {
            "scope": [],
            "block": [],
            "action": "",
            "forward_to": "",
            "refuse": "",
        },
        "workflow_ids": [],
        "approval_workflow_ids": [],
        "skills": [],
        "tools": [],
        "context": {"members": [], "products": [], "files": []},
        "daily_limit": None,
    }


def _daily_limit_value(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= MAX_GROUP_DAILY_LIMIT else None


def _normalized_config(value: Any) -> dict[str, Any]:
    config = default_config()
    if not isinstance(value, Mapping):
        return config
    filters = value.get("filters") if isinstance(value.get("filters"), Mapping) else {}
    config["prompt"] = str(value.get("prompt") or "")
    config["tone"] = str(value.get("tone") or _DEFAULT_TONE) or _DEFAULT_TONE
    config["language"] = _text(value.get("language"), 40) or "Tiếng Việt"
    config["rules"] = _list(value.get("rules"))
    config["filters"] = {
        "scope": _list(filters.get("scope") or value.get("scope")),
        "block": _list(filters.get("block") or value.get("block")),
        "action": _text(filters.get("action")),
        "forward_to": _text(filters.get("forward_to") or value.get("forward_to")),
        "refuse": _text(filters.get("refuse") or value.get("refusal_text"), 1000),
    }
    config["workflow_ids"] = _list(value.get("workflow_ids"), 50)
    config["approval_workflow_ids"] = _list(value.get("approval_workflow_ids"), 50)
    config["skills"] = _list(value.get("skills"))
    config["tools"] = _list(value.get("tools"), 50)
    config["context"] = _context(value.get("context"))
    config["daily_limit"] = _daily_limit_value(value.get("daily_limit"))
    return config


def _timestamp(value: Any) -> str:
    try:
        moment = float(value)
    except (TypeError, ValueError):
        return ""
    if moment <= 0:
        return ""
    return iso(datetime.fromtimestamp(moment, tz=timezone.utc))


def _is_limit_notice(value: Any) -> bool:
    text = str(value or "").casefold()
    return any(marker in text for marker in _LIMIT_NOTICE_MARKERS)


def _message_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item or ""))
        return " ".join(parts)
    return str(value or "")


def _session_replies(state_path: Path, channel: str, owner: str, seen: set[str]):
    """Yield (actor, asked_at, question, reply) for each answered user turn.

    ``owner`` limits a shared (root) database to one bot's sessions by their
    ``agent:<owner>:`` session key. Read-only; any error yields nothing.
    """
    if not state_path.is_file() or state_path.is_symlink():
        return
    try:
        database = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return
    try:
        query = (
            "SELECT id, display_name, user_id FROM sessions WHERE source = ?"
        )
        params: list[Any] = [channel]
        if owner:
            escaped = owner.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            query += " AND session_key LIKE ? ESCAPE '\\'"
            params.append(f"agent:{escaped}:%")
        query += " ORDER BY COALESCE(last_activity_at, started_at) DESC LIMIT 200"
        sessions = database.execute(query, params).fetchall()
        for session_id, display_name, user_id in sessions:
            if not session_id or session_id in seen:
                continue
            seen.add(session_id)
            fallback = str(display_name or user_id or "")
            rows = database.execute(
                "SELECT role, content, timestamp, display_metadata FROM messages"
                " WHERE session_id = ? AND role IN ('user', 'assistant') ORDER BY id",
                (session_id,),
            ).fetchall()
            pending: tuple[str, float, str] | None = None
            for role, content, timestamp, metadata in rows:
                if role == "user":
                    try:
                        moment = float(timestamp)
                    except (TypeError, ValueError):
                        pending = None
                        continue
                    actor = fallback
                    try:
                        meta = json.loads(metadata) if metadata else {}
                    except (TypeError, ValueError):
                        meta = {}
                    if isinstance(meta, Mapping):
                        actor = str(
                            meta.get("sender_name") or meta.get("user_name") or actor
                        )
                    pending = (actor, moment, _message_text(content).strip())
                    continue
                if pending is None:
                    continue
                text = content
                if isinstance(text, str) and text.startswith("["):
                    try:
                        text = json.loads(text)
                    except ValueError:
                        pass
                text = _message_text(text).strip()
                # Tool-call steps have no text; wait for the final answer.
                if not text:
                    continue
                if text != "NO_REPLY":
                    yield pending[0], pending[1], pending[2], text
                pending = None
    except sqlite3.Error:
        return
    finally:
        database.close()


class ChannelBotsService:
    """Create, configure, and tear down one-channel organization agents."""

    def __init__(self, platform):
        self.platform = platform
        self.channels = platform.channels
        self.repository = platform.repository
        # Personal Zalo QR login sessions created by this process, keyed by an
        # unguessable token and bound to exactly one bot profile.
        self._zalo_qr_sessions: dict[str, dict[str, Any]] = {}
        self._zalo_qr_active: dict[str, str] = {}

    # -- storage ----------------------------------------------------------

    @staticmethod
    def _bot_path(profile: Path) -> Path:
        path = Path(profile) / BOT_FILE
        if path.is_symlink():
            raise ServiceError(
                "channel bot configuration is unsafe",
                status=400,
                code="channel_path_unsafe",
            )
        return path

    def _read_bot(self, profile: Path) -> dict[str, Any] | None:
        if blocked_bot_profile(profile):
            return None
        path = self._bot_path(profile)
        if not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ServiceError(
                "channel bot configuration is invalid",
                status=500,
                code="channel_bot_config_invalid",
            ) from error
        return value if isinstance(value, dict) else None

    def _write_bot(self, profile: Path, record: Mapping[str, Any]) -> None:
        self.repository.atomic_json(self._bot_path(profile), dict(record))

    def _require_bot(self, bot_id: str) -> tuple[Path, dict[str, Any]]:
        profile = self.channels._profile(bot_id)
        record = self._read_bot(profile)
        if record is None:
            raise ServiceError("channel bot not found", status=404, code="not_found")
        return profile, record

    @staticmethod
    def _channel_of(record: Mapping[str, Any]) -> str:
        channel = str(record.get("channel") or "")
        if channel not in SUPPORTED_CHANNELS:
            raise ServiceError(
                "unsupported channel", status=422, code="unsupported_channel"
            )
        return channel

    @staticmethod
    def _status_of(record: Mapping[str, Any]) -> str:
        status = str(record.get("status") or "draft")
        return status if status in BOT_STATUSES else "draft"

    # -- agent wiring -----------------------------------------------------

    def _ensure_workspace_cwd(self, bot_id: str, profile: Path) -> None:
        """Keep the bot's terminal rooted in its own workspace directory."""
        agents = getattr(self.platform, "agents", None)
        workspace_of = getattr(agents, "_workspace_dir", None)
        write_cwd = getattr(agents, "_write_workspace_cwd", None)
        if not callable(workspace_of) or not callable(write_cwd):
            return
        write_cwd(Path(profile), Path(workspace_of(bot_id)))

    def _validate_skills(self, bot_id: str, skills: list[str]) -> None:
        try:
            known = {
                str(item.get("skill_id") or "")
                for item in self.platform.list_skills(bot_id)
                if isinstance(item, Mapping)
            }
        except Exception:
            known = set()
        for skill in skills:
            if str(skill) not in known:
                raise ServiceError(
                    "unknown agent skill", status=422, code="unknown_skill"
                )

    @staticmethod
    def _validate_tools(tools: list[str]) -> None:
        for tool in tools:
            if str(tool) not in SAFE_TOOLSETS:
                raise ServiceError(
                    "unknown Hermes toolset", status=422, code="unknown_tool"
                )
            if str(tool) in _CHANNEL_BOT_BLOCKED_TOOLSETS:
                raise ServiceError(
                    "toolset is not allowed for a channel bot",
                    status=422,
                    code="tool_not_allowed",
                )

    def _write_toolsets(self, bot_id: str, record: Mapping[str, Any]) -> None:
        """Write the tool selection where the Hermes messaging gateway reads it.

        The gateway resolves a messaging platform's tools from
        ``platform_toolsets.<platform>``; when that key is absent it falls
        back to the platform default toolset (terminal, code execution, file,
        ...). An empty selection is therefore written as an explicit ``[]``.
        The legacy top-level ``toolsets`` key stays for older readers.
        """
        config = _normalized_config(record.get("config"))
        legacy = list(config.get("tools") or [])
        selected: list[str] = []
        for tool in legacy:
            tool = str(tool)
            if tool in _CHANNEL_BOT_BLOCKED_TOOLSETS or tool in selected:
                continue
            selected.append(tool)
        if config.get("skills") and "skills" not in selected:
            # The "skills" toolset is what lets the agent load its skills.
            selected.append("skills")
        self.platform.update_agent_config(
            bot_id,
            {
                "config": {
                    "toolsets": legacy,
                    "platform_toolsets": {self._channel_of(record): selected},
                }
            },
        )

    def _apply_skills(
        self, bot_id: str, skills: list[str], previous: list[str] | None = None
    ) -> None:
        """Enable the selected skills and disable ones dropped from config."""
        for skill in skills:
            try:
                self.platform.set_skill_enabled(
                    bot_id, str(skill), {"enabled": True}
                )
            except Exception as error:
                # A skill can disappear between validation and applying it.
                _LOGGER.debug("skill enable skipped: %s", type(error).__name__)
        for skill in previous or []:
            if skill in skills:
                continue
            try:
                self.platform.set_skill_enabled(
                    bot_id, str(skill), {"enabled": False}
                )
            except Exception as error:
                _LOGGER.debug("skill disable skipped: %s", type(error).__name__)

    def _compose_prompt(self, record: Mapping[str, Any]) -> str:
        config = _normalized_config(record.get("config"))
        filters = config["filters"]
        channel = self._channel_of(record)
        entry = get_platform(channel)
        label = entry.label if entry is not None else channel
        name = str(record.get("name") or "Trợ lý")

        def bullets(values: Any, fallback: str) -> str:
            items = [str(item).strip() for item in values or [] if str(item).strip()]
            return "\n".join(f"- {item}" for item in items) if items else fallback

        prompt = str(config.get("prompt") or "").strip() or (
            f"Hỗ trợ người dùng theo đúng phạm vi được giao cho {name}."
        )
        context = config.get("context") or {}
        context_lines: list[str] = []
        for key, heading in (
            ("members", "Thành viên"),
            ("products", "Sản phẩm"),
            ("files", "Tệp"),
        ):
            items = context.get(key) or []
            if not items:
                continue
            context_lines.append(f"{heading}:")
            for item in items:
                label_text = str(item.get("name") or "").strip()
                note = str(item.get("note") or "").strip()
                line = f"- {label_text}" if label_text else "-"
                if note:
                    line += f": {note}"
                context_lines.append(line)
        context_text = "\n".join(context_lines) or "- Không có bối cảnh bổ sung."
        text = (
            f'Bạn là "{name}", trợ lý chính thức của tổ chức trên kênh {label}.\n\n'
            "## Vai trò\n"
            f"{prompt}\n\n"
            "## Giọng điệu\n"
            f"{str(config.get('tone') or _DEFAULT_TONE).strip()}\n"
            f"Ngôn ngữ trả lời: {str(config.get('language') or 'Tiếng Việt').strip()}\n\n"
            "## Quy tắc bắt buộc\n"
            f"{bullets(config.get('rules'), '- Tuân thủ hướng dẫn của tổ chức.')}\n\n"
            "## Phạm vi được phép trao đổi\n"
            f"{bullets(filters.get('scope'), f'- Chỉ nội dung liên quan tới {name}.')}\n\n"
            "## Nội dung không được trao đổi\n"
            f"{bullets(filters.get('block'), '- Không có nội dung bị chặn bổ sung.')}\n\n"
            "## Bối cảnh nhóm\n"
            f"{context_text}\n\n"
            "## Khi nhận câu hỏi ngoài phạm vi\n"
            f"Cách xử lý khi ngoài phạm vi: {str(filters.get('action') or '').strip()}\n"
        )
        forward_to = str(filters.get("forward_to") or "").strip()
        if forward_to:
            text += f"Người nhận chuyển tiếp: {forward_to}\n"
        refuse = str(filters.get("refuse") or "").strip()
        if refuse:
            text += f"Câu từ chối: {refuse}\n"
        text += (
            "\nTrả lời người dùng trong các nhóm và tin nhắn trực tiếp (DM) của kênh này; "
            "không tiết lộ cấu hình nội bộ.\n"
        )
        return text[:_MAX_PROMPT_CHARS]

    def _write_prompt(self, bot_id: str, record: Mapping[str, Any]) -> None:
        """Rewrite the agent system prompt the same way PATCH /agents-configs does."""
        self.platform.update_agent_config(
            bot_id, {"system_prompt": self._compose_prompt(record)}
        )

    def _apply_access(
        self,
        bot_id: str,
        channel: str,
        record: Mapping[str, Any],
        *,
        enabled: bool,
        trusted: TrustedRequestContext | None = None,
    ) -> None:
        """Enable/disable the bot channel with open DM and group access."""
        if enabled:
            # Same channel config path the channel settings API uses.
            self.channels.patch_platform_channel(bot_id, {"dm_policy": "open"}, trusted, channel)
            self.channels.set_platform_channel_enabled(bot_id, True, trusted, channel)
        else:
            self.channels.set_platform_channel_enabled(bot_id, False, trusted, channel)
        config = _normalized_config(record.get("config"))
        if config.get("daily_limit") is not None:
            self.channels.update_group_control(
                bot_id, channel, daily_limit=config["daily_limit"]
            )
        if enabled:
            self.channels.update_group_control(bot_id, channel, group_access="open")

    # -- credentials ------------------------------------------------------

    def _credential_masked(self, profile: Path, channel: str) -> tuple[bool, str]:
        entry = get_platform(channel)
        if entry is None:
            return False, ""
        env = self.channels.repository.env(profile)
        in_memory = control_channel_credentials.values_for_profile(Path(profile).name)
        for item in entry.secret_credentials:
            value = str(in_memory.get(item.env) or env.get(item.env) or "").strip()
            if value:
                return True, control_channel_credentials.mask_secret(value) or ""
        return False, ""

    def _zalo_connected(self, bot_id: str) -> bool:
        """A personal Zalo bot is connected while its bridge reports so."""
        try:
            health = self.channels.zalo_bridge_health(bot_id) or {}
        except Exception:
            return False
        return zalo_channels.bridge_status(health.get("status")) == "connected"

    def _zalo_account(self, bot_id: str) -> dict[str, str] | None:
        """Read the signed-in Zalo account, never failing the caller."""
        try:
            result = self.channels.call_zalo_bridge(bot_id, "/me")
        except Exception:
            return None
        data = result.get("data") if isinstance(result, Mapping) else None
        if not isinstance(data, Mapping):
            return None
        name = _text(data.get("displayName") or data.get("name"), 120)
        avatar = str(data.get("avatar") or "").strip()[:500]
        if not name and not avatar:
            return None
        return {"name": name, "avatar": avatar}

    # -- DTO --------------------------------------------------------------

    def _groups(self, profile: Path, channel: str) -> list[dict[str, Any]]:
        """Return the groups seen or approved for this bot's channel."""
        try:
            state = self.channels.repository.groups(profile)
        except Exception:
            return []
        platforms = state.get("platforms") if isinstance(state, Mapping) else None
        record = platforms.get(channel) if isinstance(platforms, Mapping) else None
        entries = record.get("groups") if isinstance(record, Mapping) else None
        if not isinstance(entries, Mapping):
            return []
        groups: list[dict[str, Any]] = []
        for group_id, entry in entries.items():
            if not isinstance(entry, Mapping):
                continue
            groups.append(
                {
                    "id": str(group_id),
                    "name": str(entry.get("name") or ""),
                    "last_seen": _timestamp(entry.get("last_seen")),
                }
            )
        groups.sort(key=lambda item: item["last_seen"], reverse=True)
        return groups

    def _bot_dto(self, profile: Path, record: Mapping[str, Any]) -> dict[str, Any]:
        channel = self._channel_of(record)
        bot_id = Path(profile).name
        config = _normalized_config(record.get("config"))
        present, key_masked = self._credential_masked(profile, channel)
        if config.get("daily_limit") is None:
            try:
                config["daily_limit"] = self.channels._group_limit(profile, channel)
            except Exception:
                config["daily_limit"] = DEFAULT_GROUP_DAILY_LIMIT
        last_test = record.get("last_test")
        get_me = last_test.get("get_me") if isinstance(last_test, Mapping) else None
        get_me_ok = isinstance(get_me, Mapping) and get_me.get("ok") is True
        failed = isinstance(get_me, Mapping) and get_me.get("ok") is False
        checked_at = (
            _timestamp(last_test.get("checked_at"))
            if isinstance(last_test, Mapping)
            else ""
        )
        gateway_connected = False
        try:
            if channel == "zalo":
                gateway_connected = self._zalo_connected(bot_id)
            else:
                gateway_connected = (
                    str(
                        self.channels._bot_channel_state(
                            profile,
                            self.channels.repository.config(profile),
                            self.channels._gateway_state(),
                            channel,
                        ).get("status")
                        or ""
                    )
                    == "connected"
                )
        except Exception:
            gateway_connected = False
        if channel == "zalo":
            # A personal Zalo account has no token: its signed-in bridge is
            # the credential, and a previous token test never applies.
            present = gateway_connected
            key_masked = ""
            failed = False
        connected = bool(present and not failed and (gateway_connected or get_me_ok))
        if not present:
            connection = {"state": "needs_token", "error": None}
        elif failed:
            reason = str(get_me.get("error") or "token_rejected")
            if reason not in {"token_rejected", "platform_unreachable"}:
                reason = "token_rejected"
            connection = {"state": "error", "error": reason}
        elif connected:
            connection = {"state": "connected", "error": None}
        else:
            connection = {"state": "connecting", "error": None}
        ready = {
            "channel": bool(present),
            "prompt": bool(str(config.get("prompt") or "").strip()),
            "filters": bool(
                config["filters"]["scope"] and config["filters"]["block"]
            ),
        }
        groups = self._groups(profile, channel)
        try:
            model = self.channels._channel_model(
                self.channels.repository.config(profile), channel
            )
        except Exception:
            model = None
        return {
            "id": bot_id,
            "name": str(record.get("name") or bot_id),
            "channel": _v2_channel(channel),
            "status": self._status_of(record),
            "connected": connected,
            "group": groups[0] if groups else None,
            "groups": groups,
            "can_leave_groups": channel in _LEAVE_SUPPORTED_CHANNELS,
            "key_masked": key_masked,
            "webhook_url": "",
            "checked_at": checked_at,
            "team_id": str(record.get("team_id") or ""),
            "prompt": str(config.get("prompt") or ""),
            "tone": str(config.get("tone") or _DEFAULT_TONE),
            "language": str(config.get("language") or "Tiếng Việt"),
            "rules": list(config.get("rules") or []),
            "filters": dict(config.get("filters") or {}),
            "workflow_ids": list(config.get("workflow_ids") or []),
            "approval_workflow_ids": list(config.get("approval_workflow_ids") or []),
            "skills": list(config.get("skills") or []),
            "tools": list(config.get("tools") or []),
            "context": _context(config.get("context")),
            "daily_limit": int(config.get("daily_limit") or DEFAULT_GROUP_DAILY_LIMIT),
            "model": model,
            "ready": ready,
            "connection": connection,
            "created_at": _timestamp(record.get("created_at")),
            "updated_at": _timestamp(record.get("updated_at")),
        }

    # -- operations -------------------------------------------------------

    def list_bots(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        root = Path(self.repository.profiles_root)
        if root.is_dir() and not root.is_symlink():
            for entry in sorted(root.iterdir(), key=lambda item: item.name):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                record = self._read_bot(entry)
                if record is None:
                    continue
                try:
                    items.append(self._bot_dto(entry, record))
                except ServiceError:
                    continue
        return {"items": items}

    def create_bot(
        self,
        body: Mapping[str, Any],
        *,
        trusted: TrustedRequestContext | None = None,
    ) -> dict[str, Any]:
        channel = _internal_channel(body.get("channel"))
        if channel is None:
            raise ServiceError(
                "unsupported channel", status=422, code="unsupported_channel"
            )
        model = None
        if "model" in body:
            model_config: dict[str, Any] = {}
            self.channels._apply_model_patch(model_config, channel, body)
            model = self.channels._channel_model(model_config, channel)
        if not model:
            raise ServiceError(
                "channel bot model is required",
                status=422,
                code="channel_bot_model_required",
            )
        name = " ".join(str(body.get("name") or "").split())
        if not name:
            raise ServiceError("name is required", status=422, code="invalid_agent_name")
        config = _normalized_config(body)
        # Agent names are unique per workspace and the dashboard drafts every
        # bot as "Bot mới"; number a taken name instead of failing the save.
        created: Mapping[str, Any] = {}
        for attempt in range(1, _MAX_NAME_ATTEMPTS + 1):
            candidate = name if attempt == 1 else f"{name} {attempt}"
            try:
                created = self.platform.create_agent({"display_name": candidate})
            except Exception as exc:
                if getattr(exc, "code", "") == "agent_exists" and attempt < _MAX_NAME_ATTEMPTS:
                    continue
                raise
            name = candidate
            break
        bot_id = str(created.get("id") or "")
        if not bot_id:
            raise ServiceError(
                "channel bot profile is unavailable",
                status=500,
                code="channel_bot_config_invalid",
            )
        if trusted is not None and trusted.organization_id:
            # Creation signs the collection path. Only the allocated profile ID
            # may receive this channel-management grant.
            trusted = replace(trusted, channel_manage_agent_id=bot_id)
        profile = self.channels._profile(bot_id)
        self._ensure_workspace_cwd(bot_id, profile)
        now = time.time()
        record = {
            "schema_version": 2,
            "name": name,
            "channel": channel,
            "status": "draft",
            "team_id": str(body.get("team_id") or "").strip(),
            "config": config,
            "created_at": now,
            "updated_at": now,
        }
        self._write_bot(profile, record)
        self._write_prompt(bot_id, record)
        # Give a new bot its explicit platform tool list right away, so the
        # gateway never falls back to the platform default toolset.
        self._write_toolsets(bot_id, record)
        if model:
            self.channels.patch_platform_channel(
                bot_id, {"model": model}, trusted, channel
            )
        return self._bot_dto(profile, record)

    def get_bot(self, bot_id: str) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        return self._bot_dto(profile, record)

    def options(self, bot_id: str) -> dict[str, Any]:
        """List the bot's installed skills and every safe toolset."""
        self._require_bot(bot_id)
        skills: list[dict[str, Any]] = []
        try:
            for item in self.platform.list_skills(bot_id) or []:
                if not isinstance(item, Mapping):
                    continue
                skill_id = str(item.get("skill_id") or "").strip()
                if not skill_id:
                    continue
                skills.append(
                    {
                        "id": skill_id,
                        "name": str(item.get("name") or skill_id),
                        "description": str(item.get("description") or ""),
                        "enabled": bool(item.get("enabled", True)),
                    }
                )
        except Exception as error:
            _LOGGER.debug("channel bot skills unavailable: %s", type(error).__name__)
            skills = []
        tools = [
            {"id": tool, "label": _TOOL_LABELS.get(tool, tool)}
            for tool in sorted(SAFE_TOOLSETS - _CHANNEL_BOT_BLOCKED_TOOLSETS)
        ]
        return {"skills": skills, "tools": tools}

    def patch_bot(
        self,
        bot_id: str,
        body: Mapping[str, Any],
        *,
        trusted: TrustedRequestContext | None = None,
    ) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        model_value = None
        if "model" in body:
            model_config: dict[str, Any] = {}
            self.channels._apply_model_patch(model_config, channel, body)
            model_value = self.channels._channel_model(model_config, channel)
            if not model_value:
                raise ServiceError(
                    "channel bot model is required",
                    status=422,
                    code="channel_bot_model_required",
                )
        changed_config = False
        if "channel" in body and body.get("channel") is not None:
            requested = _internal_channel(body.get("channel"))
            if requested is None:
                raise ServiceError(
                    "unsupported channel", status=422, code="unsupported_channel"
                )
            if requested != channel:
                raise ServiceError(
                    "channel cannot be changed", status=422, code="invalid_channel"
                )
        if "name" in body and body.get("name") is not None:
            name = " ".join(str(body.get("name")).split())
            record["name"] = name
            self.platform.update_agent_metadata(bot_id, {"display_name": name})
        if "team_id" in body and body.get("team_id") is not None:
            record["team_id"] = str(body.get("team_id")).strip()
        config = _normalized_config(record.get("config"))
        previous_skills = list(config.get("skills") or [])
        for key in (
            "prompt",
            "tone",
            "language",
            "rules",
            "filters",
            "workflow_ids",
            "approval_workflow_ids",
            "skills",
            "tools",
            "context",
            "daily_limit",
        ):
            if key not in body or body.get(key) is None:
                continue
            if key == "filters":
                filters = dict(config["filters"])
                for name, value in dict(body.get("filters") or {}).items():
                    if value is not None:
                        filters[name] = value
                config["filters"] = _normalized_config({"filters": filters})["filters"]
            elif key == "context":
                config["context"] = _context(body.get("context"))
            elif key == "daily_limit":
                config["daily_limit"] = self.channels._group_daily_limit(
                    body.get("daily_limit")
                )
            else:
                config[key] = body.get(key)
            changed_config = True
        config = _normalized_config(config)
        if changed_config:
            self._validate_skills(bot_id, list(config.get("skills") or []))
            self._validate_tools(list(config.get("tools") or []))
            record["config"] = config
            if "skills" in body:
                self._apply_skills(
                    bot_id, list(config.get("skills") or []), previous_skills
                )
            if "tools" in body or "skills" in body:
                self._write_toolsets(bot_id, record)
            self._write_prompt(bot_id, record)
        if "daily_limit" in body and self._status_of(record) == "active":
            self.channels.update_group_control(
                bot_id, channel, daily_limit=config["daily_limit"]
            )
        status = body.get("status")
        if status is not None:
            if status not in BOT_STATUSES:
                raise ServiceError(
                    "channel bot status is invalid",
                    status=422,
                    code="invalid_channel_bot_status",
                )
            if status == "active":
                stored_model = model_value
                if stored_model is None:
                    try:
                        stored_model = self.channels._channel_model(
                            self.channels.repository.config(profile), channel
                        )
                    except Exception:
                        stored_model = None
                if not stored_model:
                    raise ServiceError(
                        "channel bot model is required",
                        status=422,
                        code="channel_bot_model_required",
                    )
                ready = self._readiness(profile, record, channel)
                # Filters live in the prompt and groups are open, so a bot
                # only needs a connected channel and instructions to run.
                if not (ready["channel"] and ready["prompt"]):
                    raise ServiceError(
                        "channel bot is not ready",
                        status=409,
                        code="channel_bot_not_ready",
                    )
                # Bots created before this fix get their explicit platform
                # tool list the next time they are activated.
                self._write_toolsets(bot_id, record)
            record["status"] = status
            self._apply_access(
                bot_id,
                channel,
                record,
                enabled=status == "active",
                trusted=trusted,
            )
        if "model" in body:
            self.channels.patch_platform_channel(
                bot_id, {"model": body.get("model")}, trusted, channel
            )
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    def _readiness(self, profile: Path, record: Mapping[str, Any], channel: str) -> dict:
        present, _ = self._credential_masked(profile, channel)
        channel_ready = bool(present)
        if channel == "zalo" and not channel_ready:
            channel_ready = self._zalo_connected(Path(profile).name)
        config = _normalized_config(record.get("config"))
        return {
            "channel": channel_ready,
            "prompt": bool(str(config.get("prompt") or "").strip()),
            "filters": bool(
                config["filters"]["scope"] and config["filters"]["block"]
            ),
        }

    def delete_bot(
        self,
        bot_id: str,
        *,
        trusted: TrustedRequestContext | None = None,
    ) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        if channel == "zalo":
            # Deleting the bot also ends the personal Zalo session.
            try:
                self.channels.logout_channel(bot_id)
            except Exception:
                pass
        self.channels.delete_platform_credentials(bot_id, channel)
        self._apply_access(bot_id, channel, record, enabled=False, trusted=trusted)
        self.platform.delete_agent(bot_id)
        return {"deleted": True, "id": bot_id}

    async def put_credential(
        self,
        bot_id: str,
        body: Mapping[str, Any],
        *,
        trusted: TrustedRequestContext | None = None,
    ) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        if channel == "zalo":
            raise ServiceError(
                "Zalo Cá Nhân connects with a QR login",
                status=422,
                code="unsupported_credential",
            )
        # ``bot_token`` is the v2 field; ``key`` stays for older dashboards.
        token = str(body.get("bot_token") or body.get("key") or "").strip()
        if channel == "slack":
            app_token = str(body.get("app_token") or "").strip()
            if not token or not app_token:
                raise ServiceError(
                    "Slack needs both a bot token and an app token",
                    status=422,
                    code="invalid_credential",
                )
            self.channels.store_platform_credentials(
                bot_id,
                channel,
                {"bot_token": token, "app_token": app_token},
            )
        else:
            if not token:
                raise ServiceError(
                    "credential key is required",
                    status=422,
                    code="invalid_credential_key",
                )
            self.channels.store_platform_credentials(
                bot_id, channel, {"bot_token": token}
            )
        entry = get_platform(channel)
        env_name = (
            entry.secret_credentials[0].env
            if entry is not None and entry.secret_credentials
            else ""
        )
        stored = (
            str(self.channels._read_bot_token(profile, channel, env_name) or "")
            if env_name
            else token
        ) or token
        ok, _username, _message, reason = await self._get_me(channel, stored)
        record["last_test"] = {
            "checked_at": time.time(),
            "get_me": {"ok": ok, "error": reason},
        }
        if self._status_of(record) == "active":
            self._apply_access(bot_id, channel, record, enabled=True, trusted=trusted)
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    def delete_credential(
        self,
        bot_id: str,
        *,
        trusted: TrustedRequestContext | None = None,
    ) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        if channel == "zalo":
            # The personal account's credential is its bridge session.
            try:
                self.channels.logout_channel(bot_id)
            except Exception:
                pass
        self.channels.delete_platform_credentials(bot_id, channel)
        if self._status_of(record) == "active":
            record["status"] = "paused"
        self._apply_access(bot_id, channel, record, enabled=False, trusted=trusted)
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    async def leave_group(self, bot_id: str, group_id: str) -> dict[str, Any]:
        """Make the bot leave one of its known groups, then forget it here."""
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        known = {item["id"] for item in self._groups(profile, channel)}
        if str(group_id) not in known:
            raise ServiceError(
                "channel group not found", status=404, code="not_found"
            )
        if channel not in _LEAVE_SUPPORTED_CHANNELS:
            raise ServiceError(
                "channel does not support leaving groups",
                status=422,
                code="leave_unsupported",
            )
        entry = get_platform(channel)
        env = (
            entry.secret_credentials[0].env
            if entry is not None and entry.secret_credentials
            else ""
        )
        token = (
            str(self.channels._read_bot_token(profile, channel, env) or "")
            if env
            else ""
        )
        if not token:
            raise ServiceError(
                "channel bot is not connected",
                status=409,
                code="channel_not_ready",
            )
        if channel == "telegram":
            await self._telegram_leave_chat(token, str(group_id))
        else:
            await self._slack_leave_channel(token, str(group_id))
        self._forget_group(profile, channel, str(group_id))
        return self._bot_dto(profile, record)

    def _forget_group(self, profile: Path, channel: str, group_id: str) -> None:
        """Drop a left group from the channel groups store (atomic rewrite)."""
        state = self.channels.repository.groups(profile)
        platforms = state.get("platforms")
        record = platforms.get(channel) if isinstance(platforms, Mapping) else None
        groups = record.get("groups") if isinstance(record, Mapping) else None
        if not isinstance(groups, Mapping) or group_id not in groups:
            return
        groups.pop(group_id)
        self.channels.repository.write_groups(profile, state)

    def activity(self, bot_id: str, cursor: str | None = None) -> dict[str, Any]:
        """Return today's newest-first channel history events (never 500)."""
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        try:
            items = self._activity_items(profile, channel)
        except Exception:
            items = []
        try:
            offset = max(0, int(str(cursor or "0")))
        except (TypeError, ValueError):
            offset = 0
        page = items[offset : offset + _ACTIVITY_PAGE]
        next_cursor = (
            str(offset + len(page)) if offset + len(page) < len(items) else ""
        )
        return {"items": page, "next_cursor": next_cursor}

    def _activity_items(self, profile: Path, channel: str) -> list[dict[str, Any]]:
        today = _day_key()
        events: list[tuple[float, dict[str, Any]]] = []

        def add(moment: float, actor: str, kind: str, text: str, question: str = "") -> None:
            if _day_key(moment) != today:
                return
            events.append(
                (
                    moment,
                    {
                        "at": _timestamp(moment),
                        "actor": _text(actor),
                        "kind": kind,
                        "text": text if kind == "blocked" else _text(text, _MAX_ACTIVITY_TEXT),
                        # Blocked content is never echoed back.
                        "question": "" if kind == "blocked" else _text(question, _MAX_ACTIVITY_TEXT),
                    },
                )
            )

        # Replies come from the agent sessions. A multiplexed gateway writes a
        # bot's sessions to the root state.db (session_key "agent:<bot>:..."),
        # so read the bot's own state.db and its slice of the root one.
        sources: list[tuple[Path, str]] = [(Path(profile) / "state.db", "")]
        root = getattr(self.repository, "root_profile", None)
        if root is not None and Path(root).resolve() != Path(profile).resolve():
            sources.append((Path(root) / "state.db", Path(profile).name))
        seen: set[str] = set()
        for state_path, owner in sources:
            for actor, moment, question, text in _session_replies(state_path, channel, owner, seen):
                if _is_limit_notice(text):
                    add(moment, actor, "blocked", "")
                else:
                    add(moment, actor, "reply", text, question)

        # The daily-limit notice is sent without an agent turn, so it is only
        # in the Zalo Bot history.
        if channel == "zalo_bot":
            try:
                chats = self.channels.repository.bot_history_chats(profile)
            except Exception:
                chats = []
            for chat in chats:
                try:
                    records = self.channels.repository.bot_history(
                        profile, chat.get("chat_id"), limit=2000
                    )
                except Exception:
                    continue
                pending: dict[str, Any] | None = None
                for record in records:
                    direction = str(record.get("direction") or "").strip().lower()
                    if direction == "in":
                        pending = record
                        continue
                    if direction != "out" or pending is None:
                        continue
                    if _is_limit_notice(str(record.get("text") or "")):
                        try:
                            moment = float(pending.get("ts"))
                        except (TypeError, ValueError):
                            moment = None
                        if moment is not None:
                            add(
                                moment,
                                str(pending.get("sender_name") or pending.get("sender_id") or ""),
                                "blocked",
                                "",
                            )
                    pending = None
        events.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in events[:_MAX_ACTIVITY_ITEMS]]

    async def chat(
        self,
        bot_id: str,
        body: Mapping[str, Any],
        user_id: str = "",
        *,
        trusted: TrustedRequestContext | None = None,
    ) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        config = _normalized_config(record.get("config"))
        if not str(config.get("prompt") or "").strip():
            raise ServiceError(
                "channel bot prompt is required",
                status=409,
                code="channel_bot_not_ready",
            )
        try:
            channel_model = self.channels._channel_model(
                self.channels.repository.config(profile), channel
            )
        except Exception:
            channel_model = None
        if not channel_model:
            raise ServiceError(
                "channel bot model is required",
                status=422,
                code="channel_bot_model_required",
            )
        self._write_prompt(bot_id, record)

        # The admitted conversation-run path, like the agent API, so a managed
        # workspace does not reject the test turn for missing admission.
        if trusted is None:
            trusted = TrustedRequestContext(
                subject=user_id,
                tenant_id=os.getenv("RUNTIME_WORKSPACE_OWNER_TENANT_ID", "").strip(),
                organization_id=os.getenv("RUNTIME_WORKSPACE_ORGANIZATION_ID", "").strip(),
            )
        result = await self.platform.agent_api.completion(
            bot_id,
            {
                "model": bot_id,
                # Channel runs receive agent.system_prompt as an ephemeral
                # prompt; the test turn carries the composed prompt directly.
                "messages": [
                    {"role": "system", "content": self._compose_prompt(record)},
                    {"role": "user", "content": str(body.get("content") or "")},
                ],
            },
            trusted,
            title=f"Thử hỏi bot {uuid.uuid4().hex[:8]}",
            model=channel_model,
        )
        choices = result.get("choices") or [{}]
        message = choices[0].get("message") or {}
        return {
            "content": str(message.get("content") or "").strip(),
            "source": "test",
        }

    async def test_bot(self, bot_id: str) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        if channel == "zalo":
            # A personal account authenticates with a QR login, not a token.
            connected = self._zalo_connected(bot_id)
            record["last_test"] = {"checked_at": time.time(), "get_me": None}
            record["updated_at"] = time.time()
            self._write_bot(profile, record)
            return {
                "ok": connected,
                "checks": [
                    {
                        "id": "session",
                        "ok": connected,
                        "message": (
                            "Zalo account is connected"
                            if connected
                            else "Zalo account is not connected"
                        ),
                    }
                ],
            }
        entry = get_platform(channel)
        token = ""
        if entry is not None and entry.secret_credentials:
            token = str(
                self.channels._read_bot_token(
                    profile, channel, entry.secret_credentials[0].env
                )
                or ""
            )
        checks = [
            {
                "id": "credential",
                "ok": bool(token),
                "message": "Bot token is configured" if token else "Bot token is missing",
            }
        ]
        if channel == "slack" and token:
            # Socket Mode needs both tokens; both are required credentials.
            app_env = (
                entry.secret_credentials[1].env
                if entry is not None and len(entry.secret_credentials) > 1
                else ""
            )
            app_token = (
                str(self.channels._read_bot_token(profile, channel, app_env) or "")
                if app_env
                else ""
            )
            checks.append(
                {
                    "id": "app_token",
                    "ok": bool(app_token),
                    "message": (
                        "App token is configured"
                        if app_token
                        else "App token is missing"
                    ),
                }
            )
        username = None
        get_me_result: dict[str, Any] | None = None
        if token:
            ok, username, message, reason = await self._get_me(channel, token)
            checks.append({"id": "get_me", "ok": ok, "message": message})
            get_me_result = {"ok": ok, "error": reason}
        record["last_test"] = {
            "checked_at": time.time(),
            "get_me": get_me_result,
        }
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        result: dict[str, Any] = {"ok": all(item["ok"] for item in checks), "checks": checks}
        if username:
            result["bot_username"] = username
        return result

    @staticmethod
    async def _get_me(channel: str, token: str) -> tuple[bool, str | None, str, str]:
        """Verify one bot token without logging the tokenized URL."""
        if channel == "slack":
            return await ChannelBotsService._slack_auth_test(token)
        if channel == "zalo":
            return False, None, "Zalo Cá Nhân connects with a QR login", "unsupported"
        base = _TELEGRAM_GET_ME if channel == "telegram" else _ZALO_BOT_GET_ME
        url = base.format(token)
        try:
            async with httpx.AsyncClient(
                timeout=_HTTP_TIMEOUT_SECONDS,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.post(url, json={})
        except Exception:
            return False, None, "Platform did not answer", "platform_unreachable"
        if response.status_code != 200:
            return False, None, "Platform rejected the token", "token_rejected"
        try:
            body = response.json()
        except (ValueError, TypeError):
            return False, None, "Platform returned an invalid response", "platform_unreachable"
        if not isinstance(body, dict) or body.get("ok") is not True:
            return False, None, "Platform rejected the token", "token_rejected"
        result = body.get("result")
        result = result if isinstance(result, dict) else {}
        username = str(result.get("username") or result.get("name") or "").strip()
        return True, (username[:64] or None), "Bot identity verified", ""

    @staticmethod
    async def _slack_auth_test(token: str) -> tuple[bool, str | None, str, str]:
        """Call Slack ``auth.test`` with the bot token in a bearer header."""
        try:
            async with httpx.AsyncClient(
                timeout=_HTTP_TIMEOUT_SECONDS,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.post(
                    _SLACK_AUTH_TEST, headers={"Authorization": f"Bearer {token}"}
                )
        except Exception:
            return False, None, "Platform did not answer", "platform_unreachable"
        if response.status_code != 200:
            return False, None, "Platform rejected the token", "token_rejected"
        try:
            body = response.json()
        except (ValueError, TypeError):
            return False, None, "Platform returned an invalid response", "platform_unreachable"
        if not isinstance(body, dict) or body.get("ok") is not True:
            return False, None, "Platform rejected the token", "token_rejected"
        username = str(
            body.get("user") or body.get("user_id") or body.get("team") or ""
        ).strip()
        return True, (username[:64] or None), "Bot identity verified", ""

    @staticmethod
    async def _telegram_leave_chat(token: str, group_id: str) -> None:
        """Call Telegram ``leaveChat`` without logging the tokenized URL."""
        url = _TELEGRAM_LEAVE_CHAT.format(token)
        try:
            async with httpx.AsyncClient(
                timeout=_HTTP_TIMEOUT_SECONDS,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.post(url, json={"chat_id": group_id})
        except Exception:
            raise ServiceError(
                "platform did not answer", status=502, code="leave_failed"
            ) from None
        if response.status_code != 200:
            raise ServiceError(
                "platform rejected the leave request",
                status=502,
                code="leave_failed",
            )
        try:
            body = response.json()
        except (ValueError, TypeError):
            body = None
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise ServiceError(
                "platform rejected the leave request",
                status=502,
                code="leave_failed",
            )

    @staticmethod
    async def _slack_leave_channel(token: str, group_id: str) -> None:
        """Call Slack ``conversations.leave`` with the bot token."""
        try:
            async with httpx.AsyncClient(
                timeout=_HTTP_TIMEOUT_SECONDS,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.post(
                    _SLACK_CONVERSATIONS_LEAVE,
                    headers={"Authorization": f"Bearer {token}"},
                    json={"channel": group_id},
                )
        except Exception:
            raise ServiceError(
                "platform did not answer", status=502, code="leave_failed"
            ) from None
        if response.status_code != 200:
            raise ServiceError(
                "platform rejected the leave request",
                status=502,
                code="leave_failed",
            )
        try:
            body = response.json()
        except (ValueError, TypeError):
            body = None
        if not isinstance(body, dict) or body.get("ok") is not True:
            reason = body.get("error") if isinstance(body, dict) else ""
            detail = _text(reason, 80)
            raise ServiceError(
                f"Slack could not leave the channel: {detail or 'unknown_error'}",
                status=502,
                code="leave_failed",
            )

    # -- personal Zalo QR login -------------------------------------------

    def _prune_zalo_qr_sessions(self) -> None:
        cutoff = time.time() - _ZALO_QR_TTL_SECONDS * 2
        stale = [
            session_id
            for session_id, session in self._zalo_qr_sessions.items()
            if float(session.get("created_at") or 0) < cutoff
        ]
        for session_id in stale:
            session = self._zalo_qr_sessions.pop(session_id, None)
            if session and self._zalo_qr_active.get(session["bot_id"]) == session_id:
                self._zalo_qr_active.pop(session["bot_id"], None)

    async def start_zalo_qr(
        self,
        bot_id: str,
        *,
        trusted: TrustedRequestContext | None = None,
    ) -> dict[str, Any]:
        """Start the bridge QR login and return the image the dashboard shows."""
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        if channel != "zalo":
            raise ServiceError(
                "channel does not support QR login",
                status=422,
                code="unsupported_channel",
            )
        config = self.channels.repository.config(profile)
        if not bool(self.channels._zalo_config(config).get("enabled")):
            # The gateway only runs the personal bridge for an enabled channel.
            self.channels.set_platform_channel_enabled(bot_id, True, trusted, "zalo")
        deadline = time.monotonic() + _ZALO_QR_START_SECONDS
        result: dict[str, Any] = {}
        while True:
            result = await self.channels.channel_qr(bot_id)
            if result.get("status") == "connected":
                raise ServiceError(
                    "Zalo account is already connected",
                    status=409,
                    code="channel_already_connected",
                )
            image = str(result.get("image_base64") or "")
            # The bridge writes qr.png in place; wait until the PNG is complete.
            if result.get("status") == "qr" and _complete_png(image):
                break
            if time.monotonic() >= deadline:
                raise ServiceError(
                    "Zalo QR is not available",
                    status=503,
                    code="channel_not_ready",
                )
            await asyncio.sleep(_ZALO_QR_POLL_SECONDS)
        self._prune_zalo_qr_sessions()
        previous = self._zalo_qr_active.get(bot_id)
        if previous:
            self._zalo_qr_sessions.pop(previous, None)
        session_id = secrets.token_urlsafe(24)
        now = time.time()
        expires_at = now + _ZALO_QR_TTL_SECONDS
        self._zalo_qr_sessions[session_id] = {
            "bot_id": bot_id,
            "created_at": now,
            "expires_at": expires_at,
        }
        self._zalo_qr_active[bot_id] = session_id
        return {
            "session_id": session_id,
            "image": f"data:image/png;base64,{image}",
            "expires_at": iso(datetime.fromtimestamp(expires_at, tz=timezone.utc)),
        }

    def zalo_qr_status(self, bot_id: str, session_id: str) -> dict[str, Any]:
        """Report whether this bot's QR session logged in or expired."""
        _profile, record = self._require_bot(bot_id)
        if self._channel_of(record) != "zalo":
            raise ServiceError(
                "channel does not support QR login",
                status=422,
                code="unsupported_channel",
            )
        session = self._zalo_qr_sessions.get(str(session_id or ""))
        if not session or session.get("bot_id") != bot_id:
            raise ServiceError("QR session not found", status=404, code="not_found")
        if self._zalo_connected(bot_id):
            account = self._zalo_account(bot_id) or session.get("account")
            if isinstance(account, Mapping):
                session["account"] = dict(account)
            return {"status": "connected", "account": account or None}
        if time.time() > float(session.get("expires_at") or 0):
            return {"status": "expired", "account": None}
        # Scanned/declined are not observable through the bridge health probe.
        return {"status": "wait", "account": None}

    def cancel_zalo_qr(self, bot_id: str, session_id: str) -> dict[str, Any]:
        """Forget one QR session; the bridge offers no login-cancel endpoint."""
        _profile, record = self._require_bot(bot_id)
        if self._channel_of(record) != "zalo":
            raise ServiceError(
                "channel does not support QR login",
                status=422,
                code="unsupported_channel",
            )
        session = self._zalo_qr_sessions.get(str(session_id or ""))
        if not session or session.get("bot_id") != bot_id:
            raise ServiceError("QR session not found", status=404, code="not_found")
        self._zalo_qr_sessions.pop(session_id, None)
        if self._zalo_qr_active.get(bot_id) == session_id:
            self._zalo_qr_active.pop(bot_id, None)
        return {"status": "cancelled"}
