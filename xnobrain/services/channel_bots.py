"""Organization channel bots built on the existing agent and channel services."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx

from ..integrations import control_channel_credentials
from ..integrations.channel_platforms import get_platform, matches_id_pattern
from ..repositories.channels import DEFAULT_GROUP_DAILY_LIMIT, MAX_GROUP_DAILY_LIMIT
from .base import ServiceError, iso
from .constants import SAFE_TOOLSETS

_LOGGER = logging.getLogger(__name__)
BOT_FILE = "channel_bot.json"
SUPPORTED_CHANNELS = frozenset({"telegram", "zalo_bot"})
BOT_STATUSES = frozenset({"draft", "active", "paused"})
_DEFAULT_TONE = "Thân thiện, chuyên nghiệp"
_LANGUAGE_LABELS = {
    "auto": "Tự động theo ngôn ngữ của người dùng",
    "vi": "Tiếng Việt",
    "en": "Tiếng Anh",
}
_REFUSAL_ACTIONS = frozenset({"refuse", "forward", "silent"})
_MAX_PROMPT_CHARS = 19_000
_TELEGRAM_GET_ME = "https://api.telegram.org/bot{}/getMe"
_ZALO_BOT_GET_ME = "https://bot-api.zaloplatforms.com/bot{}/getMe"
_HTTP_TIMEOUT_SECONDS = 5.0


def default_config() -> dict[str, Any]:
    return {
        "prompt": "",
        "tone": _DEFAULT_TONE,
        "language": "auto",
        "rules": [],
        "scope": [],
        "block": [],
        "refusal_action": "refuse",
        "forward_to": "",
        "refusal_text": "",
        "skills": [],
        "tools": [],
        "workflow_ids": [],
        "approval_workflow_ids": [],
        "daily_limit": None,
    }


def _daily_limit_value(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_GROUP_DAILY_LIMIT
    return value if 0 <= value <= MAX_GROUP_DAILY_LIMIT else DEFAULT_GROUP_DAILY_LIMIT


def _timestamp(value: Any) -> str | None:
    try:
        moment = float(value)
    except (TypeError, ValueError):
        return None
    if moment <= 0:
        return None
    return iso(datetime.fromtimestamp(moment, tz=timezone.utc))


def _normalized_config(value: Any) -> dict[str, Any]:
    config = default_config()
    if isinstance(value, Mapping):
        for key in config:
            if key in value:
                config[key] = value[key]
    raw_limit = config.get("daily_limit")
    config["daily_limit"] = (
        None if raw_limit is None else _daily_limit_value(raw_limit)
    )
    return config


class ChannelBotsService:
    """Create, configure, and tear down one-channel organization agents."""

    def __init__(self, platform):
        self.platform = platform
        self.channels = platform.channels
        self.repository = platform.repository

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

    def _apply_skills(self, bot_id: str, skills: list[str]) -> None:
        for skill in skills:
            self.platform.set_skill_enabled(bot_id, str(skill), {"enabled": True})

    def _compose_prompt(self, record: Mapping[str, Any]) -> str:
        config = _normalized_config(record.get("config"))
        channel = self._channel_of(record)
        entry = get_platform(channel)
        label = entry.label if entry is not None else channel
        name = str(record.get("name") or "Trợ lý")

        def bullets(values: Any, fallback: str) -> str:
            items = [str(item).strip() for item in values or [] if str(item).strip()]
            return "\n".join(f"- {item}" for item in items) if items else fallback

        language = _LANGUAGE_LABELS.get(
            str(config.get("language") or "auto"), _LANGUAGE_LABELS["auto"]
        )
        action = str(config.get("refusal_action") or "refuse")
        if action not in _REFUSAL_ACTIONS:
            action = "refuse"
        refusal_text = str(config.get("refusal_text") or "").strip()
        if action == "forward":
            target = str(config.get("forward_to") or "").strip()
            refusal = f"Chuyển tiếp câu hỏi tới {target or 'bộ phận phụ trách'}."
            if refusal_text:
                refusal += " " + refusal_text
        elif action == "silent":
            refusal = "Không trả lời (im lặng)."
        else:
            refusal = "Từ chối lịch sự."
            refusal += " " + (
                refusal_text
                or "Hướng người dùng tới kênh hỗ trợ chính thức của tổ chức."
            )
        prompt = str(config.get("prompt") or "").strip() or (
            f"Hỗ trợ người dùng theo đúng phạm vi được giao cho {name}."
        )
        text = (
            f'Bạn là "{name}", trợ lý chính thức của tổ chức trên kênh {label}.\n\n'
            "## Vai trò\n"
            f"{prompt}\n\n"
            "## Giọng điệu\n"
            f"{str(config.get('tone') or _DEFAULT_TONE).strip()}\n\n"
            "## Ngôn ngữ\n"
            f"{language}\n\n"
            "## Quy tắc bắt buộc\n"
            f"{bullets(config.get('rules'), '- Tuân thủ hướng dẫn của tổ chức.')}\n\n"
            "## Phạm vi được phép trao đổi\n"
            f"{bullets(config.get('scope'), f'- Chỉ nội dung liên quan tới {name}.')}\n\n"
            "## Nội dung không được trao đổi\n"
            f"{bullets(config.get('block'), '- Không có nội dung bị chặn bổ sung.')}\n\n"
            "## Khi nhận câu hỏi ngoài phạm vi\n"
            f"{refusal}\n\n"
            "Trả lời người dùng trong các nhóm và tin nhắn trực tiếp (DM) của kênh này; "
            "không tiết lộ cấu hình nội bộ.\n"
        )
        return text[:_MAX_PROMPT_CHARS]

    def _write_prompt(self, bot_id: str, record: Mapping[str, Any]) -> None:
        """Rewrite the agent system prompt the same way PATCH /agents-configs does."""
        self.platform.update_agent_config(
            bot_id, {"system_prompt": self._compose_prompt(record)}
        )

    def _apply_access(
        self, bot_id: str, channel: str, record: Mapping[str, Any], *, enabled: bool
    ) -> None:
        """Enable/disable the bot channel and apply open or approved access."""
        if enabled:
            # Same channel config path the channel settings API uses.
            self.channels.patch_platform_channel(
                bot_id, {"dm_policy": "open"}, None, channel
            )
            self.channels.set_platform_channel_enabled(bot_id, True, None, channel)
        else:
            self.channels.set_platform_channel_enabled(bot_id, False, None, channel)
        config = _normalized_config(record.get("config"))
        if config.get("daily_limit") is not None:
            self.channels.update_group_control(
                bot_id, channel, daily_limit=config["daily_limit"]
            )
        if not enabled:
            return
        group = record.get("group")
        bound_id = ""
        group_name = ""
        if isinstance(group, Mapping):
            bound_id = str(group.get("id") or "").strip()
            group_name = str(group.get("name") or "").strip()
        if bound_id:
            self.channels.update_group_control(
                bot_id, channel, group_access="approval"
            )
            self.channels.bind_bot_group(bot_id, channel, bound_id, group_name)
        else:
            self.channels.unbind_bot_group(bot_id, channel)
            self.channels.update_group_control(
                bot_id, channel, group_access="open"
            )

    # -- credentials ------------------------------------------------------

    def _credential_masked(self, profile: Path, channel: str) -> tuple[bool, str | None]:
        entry = get_platform(channel)
        if entry is None:
            return False, None
        env = self.channels.repository.env(profile)
        in_memory = control_channel_credentials.values_for_profile(Path(profile).name)
        present = False
        masked: str | None = None
        for item in entry.secret_credentials:
            value = str(
                in_memory.get(item.env) or env.get(item.env) or ""
            ).strip()
            if not value:
                continue
            present = True
            if masked is None:
                masked = control_channel_credentials.mask_secret(value)
        return present, masked

    # -- DTO --------------------------------------------------------------

    def _bot_dto(self, profile: Path, record: Mapping[str, Any]) -> dict[str, Any]:
        channel = self._channel_of(record)
        bot_id = Path(profile).name
        config = _normalized_config(record.get("config"))
        if config.get("daily_limit") is None:
            try:
                config["daily_limit"] = self.channels._group_limit(profile, channel)
            except Exception:
                config["daily_limit"] = DEFAULT_GROUP_DAILY_LIMIT
        present, masked = self._credential_masked(profile, channel)
        group = record.get("group") if isinstance(record.get("group"), Mapping) else None
        try:
            approved, pending = self.channels.bot_group_state(bot_id, channel)
        except Exception:
            approved, pending = None, []
        if group is not None and approved is not None and approved.get("id") == group.get("id"):
            group = {**group, **approved}
        ready = {
            "channel": bool(present),
            "prompt": bool(str(config.get("prompt") or "").strip()),
            "filters": bool(config.get("scope") and config.get("block")),
        }
        return {
            "id": bot_id,
            "name": str(record.get("name") or bot_id),
            "channel": channel,
            "status": self._status_of(record),
            "connection": self._connection(profile, record, channel, present, masked),
            "group": group,
            "pending_groups": pending,
            "config": config,
            "ready": ready,
            "created_at": _timestamp(record.get("created_at")),
            "updated_at": _timestamp(record.get("updated_at")),
        }

    def _connection(
        self,
        profile: Path,
        record: Mapping[str, Any],
        channel: str,
        present: bool,
        masked: str | None,
    ) -> dict[str, Any]:
        if not present:
            return {
                "state": "needs_token",
                "credential_masked": None,
                "error": None,
                "checked_at": None,
            }
        last_test = record.get("last_test")
        get_me = last_test.get("get_me") if isinstance(last_test, Mapping) else None
        checked_at = (
            _timestamp(last_test.get("checked_at"))
            if isinstance(last_test, Mapping)
            else None
        )
        if isinstance(get_me, Mapping) and get_me.get("ok") is False:
            reason = str(get_me.get("error") or "")
            if reason not in {"token_rejected", "platform_unreachable"}:
                reason = "token_rejected"
            return {
                "state": "error",
                "credential_masked": masked,
                "error": reason,
                "checked_at": checked_at,
            }
        try:
            state = self.channels._bot_channel_state(
                profile,
                self.channels.repository.config(profile),
                self.channels._gateway_state(),
                channel,
            )
            status = str(state.get("status") or "")
        except Exception:
            status = ""
        if status == "connected":
            return {
                "state": "connected",
                "credential_masked": masked,
                "error": None,
                "checked_at": checked_at or iso(),
            }
        return {
            "state": "connecting",
            "credential_masked": masked,
            "error": None,
            "checked_at": checked_at or iso(),
        }

    def _readiness(self, profile: Path, record: Mapping[str, Any], channel: str) -> dict:
        present, _ = self._credential_masked(profile, channel)
        config = _normalized_config(record.get("config"))
        return {
            "channel": bool(present),
            "prompt": bool(str(config.get("prompt") or "").strip()),
            "filters": bool(config.get("scope") and config.get("block")),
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

    def create_bot(self, body: Mapping[str, Any]) -> dict[str, Any]:
        channel = str(body.get("channel") or "").strip()
        if channel not in SUPPORTED_CHANNELS:
            raise ServiceError(
                "unsupported channel", status=422, code="unsupported_channel"
            )
        name = " ".join(str(body.get("name") or "").split())
        if not name:
            raise ServiceError("name is required", status=422, code="invalid_agent_name")
        created = self.platform.create_agent({"display_name": name})
        bot_id = str(created.get("id") or "")
        if not bot_id:
            raise ServiceError(
                "channel bot profile is unavailable",
                status=500,
                code="channel_bot_config_invalid",
            )
        profile = self.channels._profile(bot_id)
        self._ensure_workspace_cwd(bot_id, profile)
        now = time.time()
        record = {
            "schema_version": 1,
            "name": name,
            "channel": channel,
            "status": "draft",
            "group": None,
            "pending_groups": [],
            "config": default_config(),
            "created_at": now,
            "updated_at": now,
        }
        self._write_bot(profile, record)
        self._write_prompt(bot_id, record)
        return self._bot_dto(profile, record)

    def get_bot(self, bot_id: str) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        return self._bot_dto(profile, record)

    def patch_bot(self, bot_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        changed_config = False
        if "name" in body and body.get("name") is not None:
            name = " ".join(str(body.get("name")).split())
            record["name"] = name
            self.platform.update_agent_metadata(bot_id, {"display_name": name})
        patch = body.get("config")
        if isinstance(patch, Mapping):
            config = _normalized_config(record.get("config"))
            if "skills" in patch:
                self._validate_skills(bot_id, list(patch.get("skills") or []))
            if "tools" in patch:
                self._validate_tools(list(patch.get("tools") or []))
            for key, value in patch.items():
                if value is None or key not in config:
                    continue
                config[key] = value
            if "daily_limit" in patch:
                config["daily_limit"] = self.channels._group_daily_limit(
                    patch.get("daily_limit")
                )
            record["config"] = config
            changed_config = True
        if changed_config or "name" in body:
            if isinstance(patch, Mapping) and "skills" in patch:
                self._apply_skills(bot_id, list(patch.get("skills") or []))
            if isinstance(patch, Mapping) and "tools" in patch:
                self.platform.update_agent_config(
                    bot_id, {"config": {"toolsets": list(patch.get("tools") or [])}}
                )
            self._write_prompt(bot_id, record)
        if (
            isinstance(patch, Mapping)
            and "daily_limit" in patch
            and self._status_of(record) == "active"
        ):
            self.channels.update_group_control(
                bot_id, channel, daily_limit=record["config"]["daily_limit"]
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
                ready = self._readiness(profile, record, channel)
                if not all(ready.values()):
                    raise ServiceError(
                        "channel bot is not ready",
                        status=409,
                        code="channel_bot_not_ready",
                    )
            record["status"] = status
            self._apply_access(
                bot_id, channel, record, enabled=status == "active"
            )
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    def delete_bot(self, bot_id: str) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        self.channels.delete_platform_credentials(bot_id, channel)
        self._apply_access(bot_id, channel, record, enabled=False)
        self.platform.delete_agent(bot_id)
        return {"deleted": True, "id": bot_id}

    def put_credential(self, bot_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        fields = body.get("fields")
        if not isinstance(fields, Mapping) or not fields:
            raise ServiceError(
                "credential fields are required",
                status=422,
                code="invalid_credential_fields",
            )
        self.channels.store_platform_credentials(bot_id, channel, fields)
        # A new credential invalidates the previous getMe verdict.
        record.pop("last_test", None)
        if self._status_of(record) == "active":
            self._apply_access(bot_id, channel, record, enabled=True)
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    def delete_credential(self, bot_id: str) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        self.channels.delete_platform_credentials(bot_id, channel)
        if self._status_of(record) == "active":
            record["status"] = "paused"
        self._apply_access(bot_id, channel, record, enabled=False)
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    def bind_group(self, bot_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        approved, _ = self.channels.bot_group_state(bot_id, channel)
        if approved is not None or isinstance(record.get("group"), Mapping):
            raise ServiceError(
                "a group is already bound; leave it first",
                status=409,
                code="channel_bot_group_bound",
            )
        group_id = str(body.get("group_id") or "").strip()
        if not matches_id_pattern(channel, group_id):
            raise ServiceError(
                "group_id is invalid", status=422, code="invalid_group_id"
            )
        name = ""
        _, pending = self.channels.bot_group_state(bot_id, channel)
        for item in pending:
            if item.get("id") == group_id:
                name = str(item.get("name") or "")
                break
        group_record = {"id": group_id, "name": name, "member_count": None}
        if self._status_of(record) == "active":
            self.channels.update_group_control(
                bot_id, channel, group_access="approval"
            )
            group_record = self.channels.bind_bot_group(
                bot_id, channel, group_id, name
            )
        record["group"] = group_record
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    def leave_group(self, bot_id: str) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
        self.channels.unbind_bot_group(bot_id, channel)
        self.channels.update_group_control(bot_id, channel, group_access="open")
        record["group"] = None
        record["updated_at"] = time.time()
        self._write_bot(profile, record)
        return self._bot_dto(profile, record)

    async def test_bot(self, bot_id: str) -> dict[str, Any]:
        profile, record = self._require_bot(bot_id)
        channel = self._channel_of(record)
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
        access = self.channels.bot_group_access(bot_id, channel)
        checks.append(
            {
                "id": "group",
                "ok": True,
                "message": (
                    "A group is bound; only that group is served"
                    if access == "approval"
                    else "No group bound; open to all groups and DMs"
                ),
            }
        )
        result: dict[str, Any] = {"ok": all(item["ok"] for item in checks), "checks": checks}
        if username:
            result["bot_username"] = username
        return result

    @staticmethod
    async def _get_me(channel: str, token: str) -> tuple[bool, str | None, str, str]:
        """Call the platform getMe endpoint without logging the tokenized URL."""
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
