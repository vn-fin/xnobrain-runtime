"""Channel bot service behavior (v2 shape) and the org-admin signed routes."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
import shutil
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from httpx import ASGITransport, AsyncClient

from xnobrain.integrations import control_channel_credentials as store
from xnobrain.models.channel_bots import ChannelBotCreate, ChannelBotPatch
from xnobrain.repositories.files import FileRepository
from xnobrain.routes.channel_bots import org_admin_signature
from xnobrain.routes.definition import API_PREFIX
from xnobrain.routes.setup import setup_routes
from xnobrain.services.base import ServiceError
from xnobrain.services.channel_bots import (
    V2_CHANNELS,
    ChannelBotsService,
    _v2_channel,
)
from xnobrain.services.channels import ChannelsService
from xnobrain.services.constants import SAFE_TOOLSETS
from xnobrain.trusted_context import (
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    TrustedRequestContext,
    principal_signature,
)

TOKEN = "internal-test-token"
TENANT = "organization-org_1"
ORGANIZATION = "org_1"
USER = "user-1"
PERSONAL_TENANT = "tenant-personal-1"
BOT_TOKEN = "123456:abcdefghijklmnop"
SLACK_BOT_TOKEN = "xoxb-1234567890-abcdefghij"
SLACK_APP_TOKEN = "xapp-1-A0123456789-abcdefghij"
ZALO_QR_PNG = b"\x89PNG\r\n\x1a\nchannel-bot-qr\x00\x00\x00\x00IEND\xaeB`\x82"


def _slug(name: str) -> str:
    folded = unicodedata.normalize("NFD", name.casefold()).replace("đ", "d")
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "-", folded).strip("-")[:64].rstrip("-")


class _FakeControl:
    def __init__(self):
        self.values: dict[str, dict[str, str]] = {}
        self.configured_flag = True

    def configured(self) -> bool:
        return self.configured_flag

    def status(self, *, refresh: bool = False) -> str:
        return "available" if self.configured_flag else "unconfigured"

    def platform_values(self, profile_id: str, platform: str) -> dict[str, str]:
        return dict(self.values.get(f"{profile_id}:{platform}") or {})

    def put(self, profile_id: str, platform: str, values: dict[str, str]):
        self.values[f"{profile_id}:{platform}"] = dict(values)
        return SimpleNamespace(values=values, masked={})

    def delete(self, profile_id: str, platform: str | None = None) -> int:
        self.values.pop(f"{profile_id}:{platform}", None)
        return 1


class _Agents:
    def __init__(self, platform):
        self.platform = platform
        self.chat_calls: list[dict] = []
        self.reply = "Tra loi thu"

    def _workspace_dir(self, agent_id: str) -> Path:
        return self.platform.repository.profile_path(agent_id) / "workspace"

    def _write_workspace_cwd(self, profile: Path, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        path = Path(profile) / "config.yaml"
        config = {}
        if path.is_file():
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        config.setdefault("terminal", {})["cwd"] = str(workspace)
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    async def chat(self, agent_id, body):
        self.chat_calls.append({"agent_id": agent_id, "body": dict(body)})
        return {"response": self.reply}


class _AgentAPI:
    def __init__(self):
        self.calls: list[dict] = []
        self.reply = "Tra loi thu"

    async def completion(self, agent_id, body, trusted, title="API request", model=None):
        self.calls.append(
            {
                "agent_id": agent_id,
                "body": dict(body),
                "trusted": trusted,
                "title": title,
                "model": model,
            }
        )
        return {"choices": [{"message": {"role": "assistant", "content": self.reply}}]}


class _Platform:
    def __init__(self, root: Path, repository: FileRepository):
        self.repository = repository
        self.config = SimpleNamespace(root_profile=root)
        self.created: list[str] = []
        self.prompts: dict[str, str] = {}
        self.skills: dict[str, bool] = {}
        self.agents = _Agents(self)
        self.agent_api = _AgentAPI()
        self.channels = ChannelsService(self)

    def _conversation_profile(self, agent_id: str) -> Path:
        if agent_id == "big-brother":
            return self.config.root_profile
        profile = self.repository.profile_path(agent_id)
        if not profile.is_dir():
            raise ServiceError("agent profile not found", status=404, code="not_found")
        return profile

    def _snapshot_agent(self, agent_id, kind, target, content):
        return self.repository.snapshot(agent_id, kind, target, content)

    def create_agent(self, body):
        name = _slug(body["display_name"])
        profile = self.repository.profile_path(name)
        if profile.exists():
            raise ServiceError("agent exists", status=409, code="agent_exists")
        profile.mkdir(parents=True)
        self.agents._workspace_dir(name).mkdir(parents=True)
        (profile / "config.yaml").write_text(
            yaml.safe_dump({"terminal": {"cwd": str(self.agents._workspace_dir(name))}}),
            encoding="utf-8",
        )
        self.created.append(name)
        return {"id": name, "name": body["display_name"]}

    def update_agent_metadata(self, agent_id, body):
        return {"id": agent_id, "name": body.get("display_name")}

    def update_agent_config(self, agent_id, body):
        profile = self.repository.profile_path(agent_id)
        path = profile / "config.yaml"
        config = {}
        if path.is_file():
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "system_prompt" in body:
            config.setdefault("agent", {})["system_prompt"] = body["system_prompt"]
            self.prompts[agent_id] = body["system_prompt"]
        if isinstance(body.get("config"), dict):
            # Mirror the real writer's deep merge so nested keys such as
            # platform_toolsets keep other entries.
            for key, value in body["config"].items():
                if isinstance(value, dict) and isinstance(config.get(key), dict):
                    config[key].update(value)
                else:
                    config[key] = value
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        return config

    def list_skills(self, agent_id):
        return [
            {
                "skill_id": "skill-a",
                "name": "Skill A",
                "description": "Mo ta A",
                "enabled": True,
            },
            {
                "skill_id": "skill-b",
                "name": "Skill B",
                "description": "Mo ta B",
                "enabled": True,
            },
        ]

    def set_skill_enabled(self, agent_id, skill_id, body):
        self.skills[skill_id] = bool(body.get("enabled"))
        return self.list_skills(agent_id)

    def delete_agent(self, agent_id):
        shutil.rmtree(self.repository.profile_path(agent_id))
        return {"deleted": True}


@pytest.fixture
def platform(tmp_path):
    root = tmp_path / "root"
    profiles = tmp_path / "profiles"
    root.mkdir()
    profiles.mkdir()
    repository = FileRepository(tmp_path / "data", profiles, root_profile=root)
    return _Platform(root, repository)


@pytest.fixture
def service(platform):
    return ChannelBotsService(platform)


@pytest.fixture(autouse=True)
def _reset_store(monkeypatch):
    monkeypatch.setenv("FT_ENABLE_AGENT_CHANNELS", "true")
    store.reset_for_tests()
    yield
    store.reset_for_tests()


def _patch_control(monkeypatch, control: _FakeControl):
    monkeypatch.setattr(
        "xnobrain.services.channels.ChannelCredentialClient", lambda: control
    )
    original_put = control.put

    def put(profile_id, platform, values):
        record = original_put(profile_id, platform, values)
        store.remember(profile_id, platform, values)
        return record

    monkeypatch.setattr(control, "put", put)


def _patch_get_me(monkeypatch, ok=True, reason="", username=None):
    async def get_me(channel, token):
        if ok:
            return True, username or "test_bot", "Bot identity verified", ""
        return False, None, "Platform rejected the token", reason or "token_rejected"

    monkeypatch.setattr(ChannelBotsService, "_get_me", staticmethod(get_me))


def _create(service, name="Bot Uu Viet", channel="Telegram", trusted=None, **kwargs):
    body = {
        "name": name,
        "channel": channel,
        "team_id": "team-1",
        "prompt": "Ho tro khach hang",
        "tone": "Than thien",
        "rules": ["Khong bia dat"],
        "filters": {
            "scope": ["ho tro"],
            "block": ["bao mat"],
            "action": "Tu choi lich su",
            "forward_to": "",
            "refuse": "Vui long lien he bo phan ho tro.",
        },
        "workflow_ids": ["wf-1"],
        "approval_workflow_ids": ["awf-1"],
        "skills": ["skill-a"],
        "tools": ["web"],
        "context": {
            "members": [{"name": "Chi Lan", "note": "Phu trach"}],
            "products": [{"name": "Goi A", "note": "San pham"}],
            "files": [],
        },
        "model": "gpt-4o",
    }
    body.update(kwargs)
    return service.create_bot(body, trusted=trusted)


def _activate(service, bot_id, monkeypatch, token=BOT_TOKEN, trusted=None):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    _patch_get_me(monkeypatch)
    asyncio.run(service.put_credential(bot_id, {"key": token}, trusted=trusted))
    return service.patch_bot(bot_id, {"status": "active"}, trusted=trusted)


def _profile_config(platform, bot_id):
    profile = platform.repository.profile_path(bot_id)
    return yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))


def test_v2_shape_create_patch_and_delete(service, platform):
    bot = _create(service)
    for key in (
        "id",
        "name",
        "channel",
        "status",
        "connected",
        "group",
        "groups",
        "key_masked",
        "webhook_url",
        "checked_at",
        "team_id",
        "prompt",
        "tone",
        "rules",
        "filters",
        "workflow_ids",
        "approval_workflow_ids",
        "skills",
        "tools",
        "context",
        "daily_limit",
        "ready",
        "connection",
    ):
        assert key in bot
    assert bot["channel"] == "Telegram"
    assert bot["team_id"] == "team-1"
    assert bot["filters"]["action"] == "Tu choi lich su"
    assert bot["daily_limit"] == 20
    assert bot["ready"] == {"channel": False, "prompt": True, "filters": True}
    assert bot["context"]["members"][0] == {"name": "Chi Lan", "note": "Phu trach"}
    assert (platform.repository.profile_path("bot-uu-viet") / "workspace").is_dir()

    updated = service.patch_bot(
        "bot-uu-viet",
        {
            "prompt": "Ho tro chung khoan",
            "filters": {
                "scope": ["co phieu"],
                "block": ["tu van ca nhan"],
                "action": "Chuyen tiep",
                "forward_to": "bo phan CSKH",
                "refuse": "",
            },
            "context": {"members": [], "products": [], "files": []},
            "daily_limit": 5,
        },
    )
    assert updated["prompt"] == "Ho tro chung khoan"
    assert updated["filters"]["action"] == "Chuyen tiep"
    assert updated["filters"]["forward_to"] == "bo phan CSKH"
    assert updated["daily_limit"] == 5
    prompt = platform.prompts["bot-uu-viet"]
    assert "Cách xử lý khi ngoài phạm vi: Chuyen tiep" in prompt
    assert "Người nhận chuyển tiếp: bo phan CSKH" in prompt
    assert "Bối cảnh nhóm" in prompt

    assert service.delete_bot("bot-uu-viet") == {"deleted": True, "id": "bot-uu-viet"}
    assert not platform.repository.profile_path("bot-uu-viet").exists()


def test_model_create_patch_dto_and_reject_clear(service, platform):
    bot = _create(service, model=" gpt-4o ")
    assert bot["model"] == "gpt-4o"
    config = _profile_config(platform, bot["id"])
    assert config["platforms"]["telegram"]["extra"]["model"] == "gpt-4o"
    assert platform.channels._channel_model(config, "telegram") == "gpt-4o"
    assert service.get_bot(bot["id"])["model"] == "gpt-4o"
    assert service.list_bots()["items"][0]["model"] == "gpt-4o"

    unchanged = service.patch_bot(bot["id"], {"tone": "Ngắn gọn"})
    assert unchanged["model"] == "gpt-4o"

    updated = service.patch_bot(bot["id"], {"model": "claude-3.7"})
    assert updated["model"] == "claude-3.7"
    assert (
        _profile_config(platform, bot["id"])["platforms"]["telegram"]["extra"]["model"]
        == "claude-3.7"
    )

    for value in ("", None, "   "):
        with pytest.raises(ServiceError) as raised:
            service.patch_bot(bot["id"], {"model": value})
        assert raised.value.status == 422
        assert raised.value.code == "channel_bot_model_required"
    assert service.get_bot(bot["id"])["model"] == "claude-3.7"
    assert (
        _profile_config(platform, bot["id"])["platforms"]["telegram"]["extra"]["model"]
        == "claude-3.7"
    )


def test_model_validation_rejects_invalid_values(service, platform):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ChannelBotPatch(model=123)
    with pytest.raises(ValidationError):
        ChannelBotPatch(model="x" * 257)
    with pytest.raises(ValidationError):
        ChannelBotPatch(model="bad\nmodel")
    assert ChannelBotPatch(model=" gpt-4o ").model == "gpt-4o"
    assert ChannelBotPatch(model="   ").model is None

    bot = _create(service)
    for value in ("x" * 257, "bad\nmodel", 123):
        with pytest.raises(ServiceError) as raised:
            service.patch_bot(bot["id"], {"model": value})
        assert raised.value.status == 422
        assert raised.value.code == "invalid_model"
    with pytest.raises(ServiceError) as raised:
        service.create_bot(
            {"name": "Bot Bad Model", "channel": "Telegram", "model": "x" * 257}
        )
    assert raised.value.status == 422
    assert raised.value.code == "invalid_model"
    assert not platform.repository.profile_path("bot-bad-model").exists()


def test_create_requires_model(service, platform):
    for body in (
        {"name": "Bot No Model", "channel": "Telegram"},
        {"name": "Bot No Model", "channel": "Telegram", "model": None},
        {"name": "Bot No Model", "channel": "Telegram", "model": ""},
        {"name": "Bot No Model", "channel": "Telegram", "model": "   "},
    ):
        with pytest.raises(ServiceError) as raised:
            service.create_bot(body)
        assert raised.value.status == 422
        assert raised.value.code == "channel_bot_model_required"
    assert not platform.repository.profile_path("bot-no-model").exists()

    created = ChannelBotCreate(name="Bot", channel="Telegram", model=" gpt-4o ")
    assert created.model == "gpt-4o"


def test_create_numbers_a_taken_name(service):
    first = service.create_bot(
        {"name": "Bot mới", "channel": "Zalo", "model": "gpt-4o"}
    )
    second = service.create_bot(
        {"name": "Bot mới", "channel": "Zalo", "model": "gpt-4o"}
    )
    assert first["name"] == "Bot mới"
    assert second["name"] == "Bot mới 2"
    assert second["id"] != first["id"]


def test_unsupported_channels_are_422(service):
    for channel in ("ZaloOA", "Messenger", "Teams", "zalo_bot", "zalo", "slack"):
        with pytest.raises(ServiceError) as raised:
            service.create_bot(
                {"name": f"Bot {channel}", "channel": channel, "model": "gpt-4o"}
            )
        assert raised.value.status == 422
        assert raised.value.code == "unsupported_channel"


def test_v2_channels_round_trip():
    assert V2_CHANNELS == {
        "Telegram": "telegram",
        "Zalo": "zalo_bot",
        "ZaloCN": "zalo",
        "Slack": "slack",
    }
    for name, internal in V2_CHANNELS.items():
        assert _v2_channel(internal) == name


def test_new_channels_create_and_keep_their_name(service):
    for name in ("ZaloCN", "Slack"):
        bot = service.create_bot(
            {"name": f"Bot {name}", "channel": name, "model": "gpt-4o"}
        )
        assert bot["channel"] == name
        assert bot["connection"]["state"] == "needs_token"
        assert service.get_bot(bot["id"])["channel"] == name
        unchanged = service.patch_bot(bot["id"], {"channel": name})
        assert unchanged["channel"] == name
        with pytest.raises(ServiceError) as raised:
            service.patch_bot(bot["id"], {"channel": "Telegram"})
        assert raised.value.code == "invalid_channel"


def test_telegram_credential_accepts_bot_token_field(service, monkeypatch):
    bot = _create(service, channel="Telegram")
    _patch_control(monkeypatch, _FakeControl())
    _patch_get_me(monkeypatch)
    connected = asyncio.run(service.put_credential(bot["id"], {"bot_token": BOT_TOKEN}))
    assert connected["connected"] is True
    assert connected["key_masked"] == "\u2026mnop"

    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )
    zalo = _create(service, name="Bot Zalo Credential", channel="ZaloCN")
    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.put_credential(zalo["id"], {"key": BOT_TOKEN}))
    assert raised.value.status == 422
    assert raised.value.code == "unsupported_credential"


def test_slack_credential_needs_both_tokens(service, monkeypatch):
    bot = _create(service, name="Bot Slack", channel="Slack")
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    _patch_get_me(monkeypatch)

    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.put_credential(bot["id"], {"bot_token": SLACK_BOT_TOKEN}))
    assert raised.value.status == 422
    assert raised.value.code == "invalid_credential"
    assert SLACK_BOT_TOKEN not in str(raised.value)

    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.put_credential(bot["id"], {"app_token": SLACK_APP_TOKEN}))
    assert raised.value.status == 422
    assert raised.value.code == "invalid_credential"

    connected = asyncio.run(
        service.put_credential(
            bot["id"],
            {"bot_token": SLACK_BOT_TOKEN, "app_token": SLACK_APP_TOKEN},
        )
    )
    assert connected["connected"] is True
    assert connected["key_masked"] == "\u2026ghij"
    assert "bot-slack:slack" in control.values
    assert control.values["bot-slack:slack"] == {
        "SLACK_BOT_TOKEN": SLACK_BOT_TOKEN,
        "SLACK_APP_TOKEN": SLACK_APP_TOKEN,
    }


def test_slack_test_bot_calls_auth_test_without_leaking_the_token(service, monkeypatch):
    bot = _create(service, name="Bot Slack Test", channel="Slack")
    control = _FakeControl()
    _patch_control(monkeypatch, control)

    calls: list[tuple[str, dict]] = []

    class _Response:
        status_code = 200

        def json(self):
            return {"ok": True, "user": "slackbot", "team": "Acme"}

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return _Response()

    monkeypatch.setattr(
        "xnobrain.services.channel_bots.httpx.AsyncClient", _Client
    )
    asyncio.run(
        service.put_credential(
            bot["id"],
            {"bot_token": SLACK_BOT_TOKEN, "app_token": SLACK_APP_TOKEN},
        )
    )
    result = asyncio.run(service.test_bot(bot["id"]))
    assert result["ok"] is True
    assert result["bot_username"] == "slackbot"
    assert calls and all(url == "https://slack.com/api/auth.test" for url, _ in calls)
    # The token travels in the bearer header, never the URL or the result.
    assert all(SLACK_BOT_TOKEN not in url for url, _ in calls)
    assert "headers" in calls[-1][1]
    assert SLACK_BOT_TOKEN not in repr(result)


def test_slack_test_bot_reports_auth_failure(service, monkeypatch):
    bot = _create(service, name="Bot Slack Bad", channel="Slack")
    control = _FakeControl()
    _patch_control(monkeypatch, control)

    class _Response:
        status_code = 200

        def json(self):
            return {"ok": False, "error": "invalid_auth"}

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, **_kwargs):
            return _Response()

    monkeypatch.setattr(
        "xnobrain.services.channel_bots.httpx.AsyncClient", _Client
    )
    asyncio.run(
        service.put_credential(
            bot["id"],
            {"bot_token": SLACK_BOT_TOKEN, "app_token": SLACK_APP_TOKEN},
        )
    )
    result = asyncio.run(service.test_bot(bot["id"]))
    assert result["ok"] is False
    checks = {item["id"]: item for item in result["checks"]}
    assert checks["get_me"]["ok"] is False
    assert SLACK_BOT_TOKEN not in json.dumps(result)


def _mock_zalo_qr(service, monkeypatch, image=ZALO_QR_PNG):
    enabled: list[tuple] = []
    monkeypatch.setattr(
        service.channels,
        "set_platform_channel_enabled",
        lambda agent_id, on, trusted, platform: (
            enabled.append((agent_id, on, platform)) or {}
        ),
    )

    async def channel_qr(_agent_id):
        return {
            "status": "qr",
            "image_base64": base64.b64encode(image).decode("ascii"),
        }

    monkeypatch.setattr(service.channels, "channel_qr", channel_qr)
    return enabled


def test_zalo_qr_start_poll_and_cancel(service, monkeypatch):
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )
    bot = _create(service, name="Bot Zalo CN", channel="ZaloCN")
    enabled = _mock_zalo_qr(service, monkeypatch)

    started = asyncio.run(service.start_zalo_qr(bot["id"]))
    assert enabled == [(bot["id"], True, "zalo")]
    assert started["image"] == (
        "data:image/png;base64," + base64.b64encode(ZALO_QR_PNG).decode("ascii")
    )
    assert started["expires_at"]
    session_id = started["session_id"]

    health = {"status": "qr"}
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: dict(health)
    )
    assert service.zalo_qr_status(bot["id"], session_id) == {
        "status": "wait",
        "account": None,
    }

    health["status"] = "connected"
    monkeypatch.setattr(
        service.channels,
        "call_zalo_bridge",
        lambda _agent_id, _path: {
            "ok": True,
            "data": {"displayName": "Minh", "avatar": "https://a/avatar.png"},
        },
    )
    assert service.zalo_qr_status(bot["id"], session_id) == {
        "status": "connected",
        "account": {"name": "Minh", "avatar": "https://a/avatar.png"},
    }

    assert service.cancel_zalo_qr(bot["id"], session_id) == {"status": "cancelled"}
    with pytest.raises(ServiceError) as raised:
        service.zalo_qr_status(bot["id"], session_id)
    assert raised.value.status == 404


def test_zalo_qr_expires_and_foreign_session_is_404(service, monkeypatch):
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )
    first = _create(service, name="Bot Zalo A", channel="ZaloCN")
    second = _create(service, name="Bot Zalo B", channel="ZaloCN")
    _mock_zalo_qr(service, monkeypatch)
    started = asyncio.run(service.start_zalo_qr(first["id"]))
    session_id = started["session_id"]

    for operation in (service.zalo_qr_status, service.cancel_zalo_qr):
        with pytest.raises(ServiceError) as raised:
            operation(second["id"], session_id)
        assert raised.value.status == 404
    with pytest.raises(ServiceError) as raised:
        service.zalo_qr_status(first["id"], "unknown-session")
    assert raised.value.status == 404

    service._zalo_qr_sessions[session_id]["expires_at"] = time.time() - 1
    assert service.zalo_qr_status(first["id"], session_id) == {
        "status": "expired",
        "account": None,
    }


def test_zalo_qr_rejects_other_channels(service, monkeypatch):
    bot = _create(service, name="Bot Telegram QR", channel="Telegram")
    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.start_zalo_qr(bot["id"]))
    assert raised.value.status == 422
    assert raised.value.code == "unsupported_channel"


def test_zalo_connected_state_and_credential_delete(service, monkeypatch):
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )
    bot = _create(service, name="Bot Zalo Live", channel="ZaloCN")
    assert bot["connected"] is False
    assert bot["connection"]["state"] == "needs_token"

    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "connected"}
    )
    monkeypatch.setattr(
        service.channels,
        "call_zalo_bridge",
        lambda _agent_id, _path: {"ok": True, "data": {"displayName": "Minh"}},
    )
    connected = service.get_bot(bot["id"])
    assert connected["connected"] is True
    assert connected["key_masked"] == ""
    assert connected["ready"]["channel"] is True

    _patch_control(monkeypatch, _FakeControl())
    profile = service.repository.profile_path(bot["id"])
    session = profile / "zalo" / "session.json"
    session.parent.mkdir(parents=True, exist_ok=True)
    session.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(service.channels, "set_platform_channel_enabled", lambda *a, **k: {})
    monkeypatch.setattr(service.channels, "patch_platform_channel", lambda *a, **k: {})
    # Logging out drops the bridge session, so the next read is unconnected.
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )
    cleared = service.delete_credential(bot["id"])
    assert not session.exists()
    assert cleared["connected"] is False


def test_activation_requires_credential_and_prompt(service, monkeypatch):
    _create(service, prompt="", filters={"scope": [], "block": []})
    with pytest.raises(ServiceError) as raised:
        service.patch_bot("bot-uu-viet", {"status": "active"})
    assert raised.value.status == 409
    assert raised.value.code == "channel_bot_not_ready"

    control = _FakeControl()
    _patch_control(monkeypatch, control)
    _patch_get_me(monkeypatch)
    asyncio.run(service.put_credential("bot-uu-viet", {"key": BOT_TOKEN}))
    with pytest.raises(ServiceError) as raised:
        service.patch_bot("bot-uu-viet", {"status": "active"})
    assert raised.value.code == "channel_bot_not_ready"

    # Filters are optional: they live in the prompt.
    service.patch_bot("bot-uu-viet", {"prompt": "Trả lời ngắn gọn."})
    assert service.patch_bot("bot-uu-viet", {"status": "active"})["status"] == "active"


def _strip_stored_model(platform, bot_id, channel="telegram"):
    path = platform.repository.profile_path(bot_id) / "config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    config["platforms"][channel]["extra"].pop("model", None)
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def test_activation_requires_stored_model(service, platform, monkeypatch):
    bot = _create(service)
    _strip_stored_model(platform, bot["id"])
    assert service.get_bot(bot["id"])["model"] is None

    control = _FakeControl()
    _patch_control(monkeypatch, control)
    _patch_get_me(monkeypatch)
    assert service.patch_bot(bot["id"], {"status": "paused"})["status"] == "paused"
    asyncio.run(service.put_credential(bot["id"], {"key": BOT_TOKEN}))
    with pytest.raises(ServiceError) as raised:
        service.patch_bot(bot["id"], {"status": "active"})
    assert raised.value.status == 422
    assert raised.value.code == "channel_bot_model_required"

    activated = service.patch_bot(
        bot["id"], {"status": "active", "model": "claude-3.7"}
    )
    assert activated["status"] == "active"
    assert activated["model"] == "claude-3.7"


def test_active_open_access_and_credential_put(service, platform, monkeypatch):
    _create(service)
    bot = _activate(service, "bot-uu-viet", monkeypatch)
    assert bot["status"] == "active"
    assert bot["connected"] is True
    assert bot["key_masked"] == "\u2026mnop"
    assert bot["ready"]["channel"] is True

    profile = platform.repository.profile_path("bot-uu-viet")
    config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    assert config["platforms"]["telegram"]["enabled"] is True
    assert config["platforms"]["telegram"]["extra"]["dm_policy"] == "open"
    env = platform.channels.repository.env(profile)
    assert env["TELEGRAM_ALLOW_ALL_USERS"] == "true"
    groups = platform.channels.repository.groups(profile)["platforms"]["telegram"]
    assert groups["group_access"] == "open"
    assert groups["daily_limit"] == 20
    assert platform.channels._group_is_approved(profile, "telegram", "-100999")


def test_language_is_saved_and_composed_into_prompt(service, platform):
    bot = _create(service, language="Tiếng Anh")
    assert bot["language"] == "Tiếng Anh"
    assert "Ngôn ngữ trả lời: Tiếng Anh" in platform.prompts["bot-uu-viet"]

    updated = service.patch_bot("bot-uu-viet", {"language": "Tiếng Việt"})
    assert updated["language"] == "Tiếng Việt"
    assert "Ngôn ngữ trả lời: Tiếng Việt" in platform.prompts["bot-uu-viet"]


def test_route_models_accept_language_and_daily_limit():
    created = ChannelBotCreate(
        name="Bot",
        channel="Telegram",
        model="gpt-4o",
        language="Tiếng Anh",
        daily_limit=5,
    )
    assert created.model == "gpt-4o"
    assert created.language == "Tiếng Anh"
    assert created.daily_limit == 5

    patched = ChannelBotPatch(daily_limit=7, language="Tiếng Việt")
    assert patched.daily_limit == 7
    assert patched.language == "Tiếng Việt"
    assert ChannelBotPatch().daily_limit is None

    with pytest.raises(ValueError):
        ChannelBotCreate(name="Bot", channel="Telegram", daily_limit=0)
    with pytest.raises(ValueError):
        ChannelBotPatch(daily_limit=10_000)


def test_active_patch_daily_limit_updates_group_control(service, platform, monkeypatch):
    _create(service)
    _activate(service, "bot-uu-viet", monkeypatch)
    service.patch_bot("bot-uu-viet", {"daily_limit": 7})
    profile = platform.repository.profile_path("bot-uu-viet")
    groups = platform.channels.repository.groups(profile)["platforms"]["telegram"]
    assert groups["daily_limit"] == 7


def test_options_lists_skills_and_safe_tools(service):
    _create(service)
    options = service.options("bot-uu-viet")
    assert [item["id"] for item in options["skills"]] == ["skill-a", "skill-b"]
    assert options["skills"][0] == {
        "id": "skill-a",
        "name": "Skill A",
        "description": "Mo ta A",
        "enabled": True,
    }
    tools = options["tools"]
    ids = [item["id"] for item in tools]
    assert ids == sorted(SAFE_TOOLSETS - {"terminal", "code_execution", "computer_use"})
    labels = {item["id"]: item["label"] for item in tools}
    assert labels["browser"] == "Trình duyệt web"
    assert labels["session_search"] == "Tìm trong hội thoại cũ"
    assert labels["web"] == "Tìm trên web"
    for item in tools:
        assert set(item) == {"id", "label"}


def test_channel_bot_rejects_risky_toolsets(service):
    _create(service)
    for tool in ("terminal", "code_execution", "computer_use"):
        with pytest.raises(ServiceError) as caught:
            service.patch_bot("bot-uu-viet", {"tools": [tool]})
        assert caught.value.code == "tool_not_allowed"


def test_create_writes_platform_toolsets(service, platform):
    _create(service)
    config = _profile_config(platform, "bot-uu-viet")
    # Selected tools plus "skills" because the bot has a selected skill.
    assert set(config["platform_toolsets"]["telegram"]) == {"web", "skills"}
    # The legacy key that other readers of the profile may still use.
    assert config["toolsets"] == ["web"]


def test_create_maps_each_channel_to_its_platform_key(service, platform):
    zalo_bot = _create(service, name="Bot Zalo Bot", channel="Zalo")
    zalo = _create(service, name="Bot Zalo", channel="ZaloCN")
    slack = _create(service, name="Bot Slack", channel="Slack")
    assert set(_profile_config(platform, zalo_bot["id"])["platform_toolsets"]) == {
        "zalo_bot"
    }
    assert set(_profile_config(platform, zalo["id"])["platform_toolsets"]) == {"zalo"}
    assert set(_profile_config(platform, slack["id"])["platform_toolsets"]) == {"slack"}


def test_patch_tools_and_skills_rewrite_platform_toolsets(service, platform):
    _create(service)
    service.patch_bot("bot-uu-viet", {"tools": [], "skills": []})
    assert _profile_config(platform, "bot-uu-viet")["platform_toolsets"]["telegram"] == []

    service.patch_bot("bot-uu-viet", {"tools": ["web", "browser"]})
    assert set(
        _profile_config(platform, "bot-uu-viet")["platform_toolsets"]["telegram"]
    ) == {"web", "browser"}

    service.patch_bot("bot-uu-viet", {"skills": ["skill-a"]})
    assert set(
        _profile_config(platform, "bot-uu-viet")["platform_toolsets"]["telegram"]
    ) == {"web", "browser", "skills"}

    service.patch_bot("bot-uu-viet", {"skills": []})
    assert set(
        _profile_config(platform, "bot-uu-viet")["platform_toolsets"]["telegram"]
    ) == {"web", "browser"}


def test_activation_writes_platform_toolsets_for_older_bots(
    service, platform, monkeypatch
):
    _create(service)
    profile = platform.repository.profile_path("bot-uu-viet")
    path = profile / "config.yaml"
    stale = yaml.safe_load(path.read_text(encoding="utf-8"))
    stale.pop("platform_toolsets", None)
    path.write_text(yaml.safe_dump(stale, sort_keys=False), encoding="utf-8")
    regular = platform.create_agent({"display_name": "Agent Thuong"})
    assert "platform_toolsets" not in _profile_config(platform, regular["id"])

    _activate(service, "bot-uu-viet", monkeypatch)
    assert set(
        _profile_config(platform, "bot-uu-viet")["platform_toolsets"]["telegram"]
    ) == {"web", "skills"}
    # Activation of a channel bot never touches another agent's profile.
    assert "platform_toolsets" not in _profile_config(platform, regular["id"])


def test_blocked_toolsets_are_never_written(service, platform):
    _create(
        service,
        tools=["web", "terminal", "code_execution", "computer_use"],
        skills=[],
    )
    config = _profile_config(platform, "bot-uu-viet")
    assert config["platform_toolsets"]["telegram"] == ["web"]
    assert not {"terminal", "code_execution", "computer_use"}.intersection(
        config["platform_toolsets"]["telegram"]
    )


def test_patch_disables_removed_skills(service, platform):
    _create(service, skills=["skill-a", "skill-b"])
    assert platform.skills == {}
    service.patch_bot("bot-uu-viet", {"skills": ["skill-a"]})
    assert platform.skills == {"skill-a": True, "skill-b": False}


def test_groups_read_from_channel_store(service, platform):
    _create(service)
    profile = platform.repository.profile_path("bot-uu-viet")
    path = profile / "zalo" / "groups.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "platforms": {
                    "telegram": {
                        "daily_limit": 20,
                        "group_access": "open",
                        "groups": {
                            "-1001": {
                                "status": "approved",
                                "name": "Nhóm A",
                                "last_seen": 1_700_000_000.0,
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    bot = service.get_bot("bot-uu-viet")
    assert bot["groups"] == [
        {
            "id": "-1001",
            "name": "Nhóm A",
            "last_seen": bot["groups"][0]["last_seen"],
        }
    ]
    assert bot["groups"][0]["last_seen"]
    assert bot["group"] == bot["groups"][0]

    other = service.create_bot(
        {"name": "Bot Khong Nhom", "channel": "Telegram", "model": "gpt-4o"}
    )
    assert other["groups"] == []
    assert other["group"] is None


def test_paused_and_delete_credential(service, platform, monkeypatch):
    _create(service)
    _activate(service, "bot-uu-viet", monkeypatch)
    profile = platform.repository.profile_path("bot-uu-viet")
    bot = service.get_bot("bot-uu-viet")
    assert bot["group"] is None

    paused = service.patch_bot("bot-uu-viet", {"status": "paused"})
    assert paused["status"] == "paused"
    paused_config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    assert paused_config["platforms"]["telegram"]["enabled"] is False

    service.patch_bot("bot-uu-viet", {"status": "active"})
    cleared = service.delete_credential("bot-uu-viet")
    assert cleared["status"] == "paused"
    assert cleared["key_masked"] == ""
    final = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    assert final["platforms"]["telegram"]["enabled"] is False


def _write_sessions(path, sessions):
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(path)
    database.execute(
        "CREATE TABLE sessions (id TEXT, source TEXT, session_key TEXT, display_name TEXT,"
        " user_id TEXT, last_activity_at REAL, started_at REAL)"
    )
    database.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT,"
        " content TEXT, timestamp REAL, display_metadata TEXT)"
    )
    for session_id, key, name, messages in sessions:
        database.execute(
            "INSERT INTO sessions VALUES (?, 'zalo_bot', ?, ?, 'u', ?, ?)",
            (session_id, key, name, messages[-1][2], messages[0][2]),
        )
        for role, content, moment in messages:
            database.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, display_metadata)"
                " VALUES (?, ?, ?, ?, NULL)",
                (session_id, role, content, moment),
            )
    database.commit()
    database.close()


def test_activity_empty_and_basic(service, platform, monkeypatch):
    _create(service, channel="Zalo")
    assert service.activity("bot-uu-viet") == {"items": [], "next_cursor": ""}

    profile = platform.repository.profile_path("bot-uu-viet")
    history = profile / "zalo_bot" / "history"
    history.mkdir(parents=True, exist_ok=True)
    now = time.time()
    records = [
        {
            "message_id": "in-1",
            "chat_type": "group",
            "direction": "in",
            "sender_id": "u1",
            "sender_name": "Chi Lan",
            "type": "text",
            "text": "Xin chao",
            "ts": now - 20,
        },
        {
            "message_id": "out-1",
            "chat_type": "group",
            "direction": "out",
            "sender_id": "",
            "sender_name": "bot",
            "type": "text",
            "text": "Xin chao, toi co the giup gi?",
            "ts": now - 10,
        },
        {
            "message_id": "in-2",
            "chat_type": "dm",
            "direction": "in",
            "sender_id": "u2",
            "sender_name": "Anh Minh",
            "type": "text",
            "text": "Hoi tiep",
            "ts": now - 5,
        },
        {
            "message_id": "out-2",
            "chat_type": "dm",
            "direction": "out",
            "sender_id": "",
            "sender_name": "bot",
            "type": "text",
            "text": "Bạn đã dùng hết 20 lượt hỏi hôm nay. Vui lòng quay lại vào ngày mai.",
            "ts": now - 2,
        },
    ]
    (history / "chat1.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )
    # Replies come from the agent sessions; a multiplexed gateway stores them
    # in the root state.db under the bot's session key.
    _write_sessions(
        platform.repository.root_profile / "state.db",
        [
            ("s1", "agent:bot-uu-viet:zalo_bot:group:g1", "Chi Lan", [
                ("user", "Xin chao", now - 20),
                ("assistant", "", now - 19),
                ("assistant", "Xin chao, toi co the giup gi?", now - 10),
            ]),
            ("s2", "agent:other-bot:zalo_bot:dm:u9", "Nguoi khac", [
                ("user", "Bot khac", now - 8),
                ("assistant", "Khong thuoc bot nay", now - 7),
            ]),
        ],
    )
    activity = service.activity("bot-uu-viet")
    assert [item["kind"] for item in activity["items"]] == ["blocked", "reply"]
    assert activity["items"][1]["actor"] == "Chi Lan"
    assert activity["items"][1]["question"] == "Xin chao"
    assert activity["items"][0]["question"] == ""
    assert activity["items"][1]["text"] == "Xin chao, toi co the giup gi?"
    assert activity["items"][0]["text"] == ""
    assert activity["next_cursor"] == ""


def test_chat_runs_agent_without_sending(service, platform, monkeypatch):
    _create(service)
    _patch_get_me(monkeypatch)
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    result = asyncio.run(
        service.chat("bot-uu-viet", {"content": "Xin chao"}, "user-1")
    )
    assert result == {"content": "Tra loi thu", "source": "test"}
    call = platform.agent_api.calls[-1]
    assert call["body"]["model"] == "bot-uu-viet"
    system, user = call["body"]["messages"]
    assert system["role"] == "system" and system["content"]
    assert user == {"role": "user", "content": "Xin chao"}
    assert call["trusted"].subject == "user-1"
    assert call["title"].startswith("Thử hỏi bot ")

    _create(service, name="Bot Khong Prompt", prompt="")
    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.chat("bot-khong-prompt", {"content": "Xin chao"}))
    assert raised.value.status == 409


def test_chat_passes_stored_model(service, platform):
    bot = _create(service, model="gpt-4o")
    result = asyncio.run(
        service.chat(bot["id"], {"content": "Xin chao"}, "user-1")
    )
    assert result == {"content": "Tra loi thu", "source": "test"}
    call = platform.agent_api.calls[-1]
    assert call["body"]["model"] == bot["id"]
    assert call["model"] == "gpt-4o"


def test_chat_requires_stored_model(service, platform):
    bot = _create(service)
    _strip_stored_model(platform, bot["id"])
    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.chat(bot["id"], {"content": "Xin chao"}, "user-1"))
    assert raised.value.status == 422
    assert raised.value.code == "channel_bot_model_required"
    assert platform.agent_api.calls == []


def test_personal_activation_binds_owner_and_rejects_another_subject(
    service, platform, monkeypatch
):
    personal = TrustedRequestContext(subject=USER, tenant_id=PERSONAL_TENANT)
    bot = _create(service, trusted=personal)
    _activate(service, bot["id"], monkeypatch, trusted=personal)
    profile = platform.repository.profile_path(bot["id"])
    owner = platform.channels.repository.read_owner(profile)
    assert owner["user_id"] == USER
    assert owner["tenant_id"] == PERSONAL_TENANT
    assert owner["organization_id"] == ""
    assert platform.channels._require_owner_binding(bot["id"], profile)["user_id"] == USER

    other = TrustedRequestContext(subject="user-2", tenant_id=PERSONAL_TENANT)
    with pytest.raises(ServiceError) as raised:
        service.patch_bot(bot["id"], {"status": "active"}, trusted=other)
    assert raised.value.status == 403
    assert raised.value.code == "channel_owner_mismatch"


def test_organization_activation_writes_no_personal_owner(service, platform, monkeypatch):
    bot = _create(service)
    _activate(service, bot["id"], monkeypatch)
    profile = platform.repository.profile_path(bot["id"])
    assert platform.channels.repository.read_owner(profile) is None


def test_personal_zalo_qr_start_binds_owner(service, platform, monkeypatch):
    personal = TrustedRequestContext(subject=USER, tenant_id=PERSONAL_TENANT)
    bot = _create(service, name="Bot Zalo Personal", channel="ZaloCN", trusted=personal)
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )

    async def channel_qr(_agent_id):
        return {
            "status": "qr",
            "image_base64": base64.b64encode(ZALO_QR_PNG).decode("ascii"),
        }

    monkeypatch.setattr(service.channels, "channel_qr", channel_qr)
    started = asyncio.run(service.start_zalo_qr(bot["id"], trusted=personal))
    assert started["session_id"]
    profile = platform.repository.profile_path(bot["id"])
    owner = platform.channels.repository.read_owner(profile)
    assert owner["user_id"] == USER
    assert owner["tenant_id"] == PERSONAL_TENANT
    assert owner["organization_id"] == ""
    assert platform.channels._require_owner_binding(bot["id"], profile)["user_id"] == USER


def test_personal_chat_uses_the_personal_trusted_context(service, platform):
    personal = TrustedRequestContext(subject=USER, tenant_id=PERSONAL_TENANT)
    _create(service)
    result = asyncio.run(
        service.chat(
            "bot-uu-viet",
            {"content": "Xin chao"},
            USER,
            trusted=personal,
        )
    )
    assert result == {"content": "Tra loi thu", "source": "test"}
    call = platform.agent_api.calls[-1]
    assert call["trusted"] == personal
    assert call["trusted"].subject == USER
    assert call["trusted"].tenant_id == PERSONAL_TENANT
    assert call["trusted"].organization_id == ""


# -- routes ---------------------------------------------------------------


def _sign(method: str, path: str) -> dict[str, str]:
    return {
        "x-xnobrain-org-admin-user": USER,
        "x-xnobrain-org-admin-signature": org_admin_signature(
            TOKEN, method, path, USER, TENANT, ORGANIZATION
        ),
    }


def _personal_headers(
    method: str,
    path: str,
    *,
    subject: str = USER,
    tenant: str = PERSONAL_TENANT,
) -> dict[str, str]:
    return {
        "x-xnobrain-org-admin-user": subject,
        "x-xnobrain-org-admin-signature": org_admin_signature(
            TOKEN, method, path, subject, tenant, ""
        ),
        TRUSTED_SUBJECT_HEADER: subject,
        TRUSTED_TENANT_HEADER: tenant,
        TRUSTED_ORGANIZATION_HEADER: "",
        TRUSTED_SIGNATURE_HEADER: principal_signature(TOKEN, subject, tenant, ""),
    }


def _use_personal_workspace(monkeypatch, *, owner_tenant: str | None = PERSONAL_TENANT) -> None:
    monkeypatch.delenv("RUNTIME_WORKSPACE_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("RUNTIME_WORKSPACE_OWNER_KIND", raising=False)
    if owner_tenant is None:
        monkeypatch.delenv("RUNTIME_WORKSPACE_OWNER_TENANT_ID", raising=False)
    else:
        monkeypatch.setenv("RUNTIME_WORKSPACE_OWNER_TENANT_ID", owner_tenant)


def _get_channel_bots(app, headers=None):
    path = f"{API_PREFIX}/channel-bots"

    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get(path, headers=headers)

    return asyncio.run(scenario())


class _Handlers:
    def __init__(self, service):
        self.service = SimpleNamespace(channel_bots=service)

    async def dispatch(self, request, body):
        from xnobrain.handlers.operations.channel_bots import operations

        operation, message, status = operations(
            self, request, body
        )[request.scope["route"].name]
        try:
            result = operation()
            if inspect.isawaitable(result):
                result = await result
        except ServiceError as error:
            return JSONResponse(
                {
                    "success": False,
                    "message": str(error),
                    "status_code": error.status,
                    "error": {"code": error.code},
                },
                status_code=error.status,
            )
        if status == 204:
            return Response(status_code=204)
        return JSONResponse(
            {"success": True, "data": result, "message": message, "status_code": status},
            status_code=status,
        )


@pytest.fixture
def app(service, monkeypatch):
    monkeypatch.setenv("FT_ENABLE_AGENT_CHANNELS", "true")
    monkeypatch.setenv("RUNTIME_INTERNAL_SERVICE_TOKEN", TOKEN)
    monkeypatch.setenv("RUNTIME_WORKSPACE_OWNER_TENANT_ID", TENANT)
    monkeypatch.setenv("RUNTIME_WORKSPACE_ORGANIZATION_ID", ORGANIZATION)
    application = FastAPI()
    setup_routes(application, _Handlers(service))
    return application


def test_routes_require_signature_and_expose_v2_shape(app, service):
    _create(service)
    path = f"{API_PREFIX}/channel-bots"

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            unsigned = await client.get(path)
            assert unsigned.status_code == 401
            assert unsigned.json()["error"]["code"] == "org_admin_signature_required"

            signed = await client.get(path, headers=_sign("GET", path))
            assert signed.status_code == 200
            bot = signed.json()["data"]["items"][0]
            assert bot["channel"] == "Telegram"
            assert bot["key_masked"] == ""
            assert bot["group"] is None

    asyncio.run(scenario())


def test_personal_route_accepted_with_env_tenant(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    response = _get_channel_bots(app, _personal_headers("GET", path))
    assert response.status_code == 200


def test_personal_route_accepted_without_env_tenant(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch, owner_tenant=None)
    path = f"{API_PREFIX}/channel-bots"
    response = _get_channel_bots(app, _personal_headers("GET", path))
    assert response.status_code == 200


def _assert_personal_rejected(app, headers):
    response = _get_channel_bots(app, headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "org_admin_signature_required"


def test_personal_route_rejects_missing_principal_headers(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    headers = _personal_headers("GET", path)
    headers.pop(TRUSTED_SUBJECT_HEADER)
    headers.pop(TRUSTED_TENANT_HEADER)
    headers.pop(TRUSTED_ORGANIZATION_HEADER)
    headers.pop(TRUSTED_SIGNATURE_HEADER)
    _assert_personal_rejected(app, headers)


def test_personal_route_rejects_forged_principal_signature(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    headers = _personal_headers("GET", path)
    headers[TRUSTED_SIGNATURE_HEADER] = "0" * 64
    _assert_personal_rejected(app, headers)


def test_personal_route_rejects_principal_subject_mismatch(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    headers = _personal_headers("GET", path, subject=USER)
    headers[TRUSTED_SUBJECT_HEADER] = "user-2"
    headers[TRUSTED_SIGNATURE_HEADER] = principal_signature(TOKEN, "user-2", PERSONAL_TENANT, "")
    _assert_personal_rejected(app, headers)


def test_personal_route_rejects_tenant_that_differs_from_env(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch, owner_tenant=TENANT)
    path = f"{API_PREFIX}/channel-bots"
    _assert_personal_rejected(app, _personal_headers("GET", path))


def test_personal_route_rejects_principal_with_organization(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    headers = _personal_headers("GET", path)
    headers[TRUSTED_ORGANIZATION_HEADER] = ORGANIZATION
    headers[TRUSTED_SIGNATURE_HEADER] = principal_signature(
        TOKEN, USER, PERSONAL_TENANT, ORGANIZATION
    )
    _assert_personal_rejected(app, headers)


def test_personal_route_rejects_signature_computed_with_organization(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    headers = _personal_headers("GET", path)
    headers["x-xnobrain-org-admin-signature"] = org_admin_signature(
        TOKEN, "GET", path, USER, PERSONAL_TENANT, ORGANIZATION
    )
    _assert_personal_rejected(app, headers)


def test_personal_route_rejects_signature_for_another_path(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    headers = _personal_headers("GET", f"{path}/other")
    _assert_personal_rejected(app, headers)


def test_personal_route_rejects_signature_for_another_method(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    path = f"{API_PREFIX}/channel-bots"
    headers = _personal_headers("POST", path)
    _assert_personal_rejected(app, headers)


def test_personal_route_rejects_organization_owner_kind_without_org_env(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    monkeypatch.setenv("RUNTIME_WORKSPACE_OWNER_KIND", " Organization ")
    path = f"{API_PREFIX}/channel-bots"
    _assert_personal_rejected(app, _personal_headers("GET", path))


def test_personal_route_rejects_empty_service_token(app, service, monkeypatch):
    _use_personal_workspace(monkeypatch)
    monkeypatch.setenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
    path = f"{API_PREFIX}/channel-bots"
    _assert_personal_rejected(app, _personal_headers("GET", path))


def test_organization_route_accepts_org_signature_and_rejects_personal_signature(app, service):
    path = f"{API_PREFIX}/channel-bots"
    accepted = _get_channel_bots(app, _sign("GET", path))
    assert accepted.status_code == 200
    rejected = _get_channel_bots(app, _personal_headers("GET", path))
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "org_admin_signature_required"


def test_personal_route_forwards_trusted_context(app, service, platform, monkeypatch):
    _use_personal_workspace(monkeypatch)
    _patch_get_me(monkeypatch)
    _patch_control(monkeypatch, _FakeControl())
    path = f"{API_PREFIX}/channel-bots"
    bot_path = f"{path}/bot-ca-nhan"

    async def scenario():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                path,
                json={
                    "name": "Bot Cá Nhân",
                    "channel": "Telegram",
                    "model": "gpt-4o",
                    "prompt": "Hỗ trợ khách hàng",
                },
                headers=_personal_headers("POST", path),
            )
            assert created.status_code == 201
            credential = await client.put(
                f"{bot_path}/credential",
                json={"key": BOT_TOKEN},
                headers=_personal_headers("PUT", f"{bot_path}/credential"),
            )
            assert credential.status_code == 200
            active = await client.patch(
                bot_path,
                json={"status": "active"},
                headers=_personal_headers("PATCH", bot_path),
            )
            assert active.status_code == 200
            chat = await client.post(
                f"{bot_path}/chat",
                json={"content": "Xin chao"},
                headers=_personal_headers("POST", f"{bot_path}/chat"),
            )
            assert chat.status_code == 200

    asyncio.run(scenario())
    profile = platform.repository.profile_path("bot-ca-nhan")
    owner = platform.channels.repository.read_owner(profile)
    assert owner["user_id"] == USER
    assert owner["tenant_id"] == PERSONAL_TENANT
    call = platform.agent_api.calls[-1]
    assert call["trusted"].subject == USER
    assert call["trusted"].tenant_id == PERSONAL_TENANT
    assert call["trusted"].organization_id == ""


def test_routes_create_and_patch_require_model(app, service):
    path = f"{API_PREFIX}/channel-bots"

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            missing = await client.post(
                path,
                json={"name": "Bot Thiếu Model", "channel": "Telegram"},
                headers=_sign("POST", path),
            )
            assert missing.status_code == 422
            assert (
                missing.json()["error"]["code"] == "channel_bot_model_required"
            )
            empty = await client.post(
                path,
                json={
                    "name": "Bot Rỗng Model",
                    "channel": "Telegram",
                    "model": "   ",
                },
                headers=_sign("POST", path),
            )
            assert empty.status_code == 422
            assert empty.json()["error"]["code"] == "channel_bot_model_required"

            created = await client.post(
                path,
                json={
                    "name": "Bot Có Model",
                    "channel": "Telegram",
                    "model": "gpt-4o",
                },
                headers=_sign("POST", path),
            )
            assert created.status_code == 201
            bot_path = f"{path}/{created.json()['data']['id']}"
            for value in ("", None):
                cleared = await client.patch(
                    bot_path,
                    json={"model": value},
                    headers=_sign("PATCH", bot_path),
                )
                assert cleared.status_code == 422
                assert (
                    cleared.json()["error"]["code"]
                    == "channel_bot_model_required"
                )

    asyncio.run(scenario())


def test_routes_credential_activity_chat(app, service, platform, monkeypatch):
    _create(service)
    _patch_get_me(monkeypatch)
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    path = f"{API_PREFIX}/channel-bots/bot-uu-viet"

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            credential = await client.put(
                f"{path}/credential",
                json={"key": BOT_TOKEN},
                headers=_sign("PUT", f"{path}/credential"),
            )
            assert credential.status_code == 200
            assert credential.json()["data"]["connected"] is True
            assert credential.json()["data"]["key_masked"] == "\u2026mnop"

            activity = await client.get(
                f"{path}/activity", headers=_sign("GET", f"{path}/activity")
            )
            assert activity.status_code == 200
            assert activity.json()["data"] == {"items": [], "next_cursor": ""}

            options = await client.get(
                f"{path}/options", headers=_sign("GET", f"{path}/options")
            )
            assert options.status_code == 200
            options_data = options.json()["data"]
            assert set(options_data) == {"skills", "tools"}
            assert options_data["skills"][0]["id"] == "skill-a"
            assert options_data["tools"][0]["id"] == sorted(SAFE_TOOLSETS)[0]

            chat = await client.post(
                f"{path}/chat",
                json={"content": "Xin chao"},
                headers=_sign("POST", f"{path}/chat"),
            )
            assert chat.status_code == 200
            assert chat.json()["data"] == {"content": "Tra loi thu", "source": "test"}

            deleted = await client.delete(path, headers=_sign("DELETE", path))
            assert deleted.status_code == 204

    asyncio.run(scenario())


def test_routes_not_ready(app, service, monkeypatch):
    _create(service)
    _patch_get_me(monkeypatch)
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    path = f"{API_PREFIX}/channel-bots/bot-uu-viet"

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            not_ready = await client.patch(
                path, json={"status": "active"}, headers=_sign("PATCH", path)
            )
            assert not_ready.status_code == 409
            assert not_ready.json()["error"]["code"] == "channel_bot_not_ready"

            await client.put(
                f"{path}/credential",
                json={"key": BOT_TOKEN},
                headers=_sign("PUT", f"{path}/credential"),
            )
            active = await client.patch(
                path, json={"status": "active"}, headers=_sign("PATCH", path)
            )
            assert active.status_code == 200
            assert active.json()["data"]["group"] is None

    asyncio.run(scenario())


def test_routes_zalo_qr_are_signed_and_forward(app, service, monkeypatch):
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )
    bot = _create(service, name="Bot Zalo Route", channel="ZaloCN")
    _mock_zalo_qr(service, monkeypatch)
    base = f"{API_PREFIX}/channel-bots/{bot['id']}/zalo-qr"

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            unsigned = await client.post(base, json={})
            assert unsigned.status_code == 401
            assert unsigned.json()["error"]["code"] == "org_admin_signature_required"

            started = await client.post(base, json={}, headers=_sign("POST", base))
            assert started.status_code == 200
            data = started.json()["data"]
            assert data["image"].startswith("data:image/png;base64,")
            session_id = data["session_id"]
            poll_path = f"{base}/{session_id}"

            monkeypatch.setattr(
                service.channels,
                "zalo_bridge_health",
                lambda _agent_id: {"status": "qr"},
            )
            polled = await client.get(poll_path, headers=_sign("GET", poll_path))
            assert polled.status_code == 200
            assert polled.json()["data"] == {"status": "wait", "account": None}

            unsigned_cancel = await client.delete(poll_path)
            assert unsigned_cancel.status_code == 401
            cancelled = await client.delete(
                poll_path, headers=_sign("DELETE", poll_path)
            )
            assert cancelled.status_code == 200
            assert cancelled.json()["data"] == {"status": "cancelled"}

    asyncio.run(scenario())


# -- leave group ----------------------------------------------------------


def _write_groups(platform, bot_id: str, channel: str, groups: dict) -> None:
    profile = platform.repository.profile_path(bot_id)
    path = profile / "zalo" / "groups.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "platforms": {
                    channel: {
                        "daily_limit": 20,
                        "group_access": "open",
                        "groups": groups,
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def _mock_leave_http(monkeypatch, payload, status_code=200):
    calls: list[tuple[str, dict]] = []

    class _Response:
        def __init__(self, code):
            self.status_code = code

        def json(self):
            return payload

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return _Response(status_code)

    monkeypatch.setattr("xnobrain.services.channel_bots.httpx.AsyncClient", _Client)
    return calls


def _stored_groups(platform, bot_id: str, channel: str) -> dict:
    profile = platform.repository.profile_path(bot_id)
    state = platform.channels.repository.groups(profile)
    return state["platforms"][channel]["groups"]


def test_leave_group_telegram_success_removes_group(service, platform, monkeypatch):
    bot = _create(service)
    _activate(service, bot["id"], monkeypatch)
    _write_groups(
        platform,
        bot["id"],
        "telegram",
        {"-1001": {"status": "approved", "name": "Nhóm A", "last_seen": time.time()}},
    )
    calls = _mock_leave_http(monkeypatch, {"ok": True, "result": True})

    result = asyncio.run(service.leave_group(bot["id"], "-1001"))

    assert result["id"] == bot["id"]
    assert result["groups"] == []
    assert result["group"] is None
    assert result["can_leave_groups"] is True
    assert len(calls) == 1
    assert calls[0][0].endswith("/leaveChat")
    assert calls[0][0].startswith("https://api.telegram.org/bot")
    assert calls[0][1] == {"json": {"chat_id": "-1001"}}
    assert _stored_groups(platform, bot["id"], "telegram") == {}
    assert BOT_TOKEN not in json.dumps(result)


def test_leave_group_unknown_group_is_404(service, platform):
    bot = _create(service)
    _write_groups(
        platform,
        bot["id"],
        "telegram",
        {"-1001": {"status": "approved", "name": "Nhóm A", "last_seen": time.time()}},
    )
    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.leave_group(bot["id"], "-9999"))
    assert raised.value.status == 404
    assert raised.value.code == "not_found"
    assert _stored_groups(platform, bot["id"], "telegram") != {}


@pytest.mark.parametrize("channel", ["Zalo", "ZaloCN"])
def test_leave_group_unsupported_channels(service, platform, monkeypatch, channel):
    monkeypatch.setattr(
        service.channels, "zalo_bridge_health", lambda _agent_id: {"status": "needs_login"}
    )
    bot = _create(service, name=f"Bot {channel}", channel=channel)
    internal = V2_CHANNELS[channel]
    assert service.get_bot(bot["id"])["can_leave_groups"] is False
    _write_groups(
        platform,
        bot["id"],
        internal,
        {"g1": {"status": "approved", "name": "Nhóm Zalo", "last_seen": time.time()}},
    )
    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.leave_group(bot["id"], "g1"))
    assert raised.value.status == 422
    assert raised.value.code == "leave_unsupported"
    assert "g1" in _stored_groups(platform, bot["id"], internal)


def test_leave_group_slack_failure_is_502_without_token(service, platform, monkeypatch):
    bot = _create(service, name="Bot Slack Leave", channel="Slack")
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    _patch_get_me(monkeypatch)
    asyncio.run(
        service.put_credential(
            bot["id"],
            {"bot_token": SLACK_BOT_TOKEN, "app_token": SLACK_APP_TOKEN},
        )
    )
    _write_groups(
        platform,
        bot["id"],
        "slack",
        {"C123": {"status": "approved", "name": "Kenh", "last_seen": time.time()}},
    )
    calls = _mock_leave_http(monkeypatch, {"ok": False, "error": "not_in_channel"})

    with pytest.raises(ServiceError) as raised:
        asyncio.run(service.leave_group(bot["id"], "C123"))
    assert raised.value.status == 502
    assert raised.value.code == "leave_failed"
    assert "not_in_channel" in str(raised.value)
    assert SLACK_BOT_TOKEN not in str(raised.value)
    assert len(calls) == 1
    assert calls[0][0] == "https://slack.com/api/conversations.leave"
    assert calls[0][1]["headers"] == {
        "Authorization": f"Bearer {SLACK_BOT_TOKEN}"
    }
    assert calls[0][1]["json"] == {"channel": "C123"}
    assert "C123" in _stored_groups(platform, bot["id"], "slack")


def test_routes_leave_group_is_signed_and_forwards(app, service, platform, monkeypatch):
    bot = _create(service)
    _activate(service, bot["id"], monkeypatch)
    _write_groups(
        platform,
        bot["id"],
        "telegram",
        {"-1001": {"status": "approved", "name": "Nhóm A", "last_seen": time.time()}},
    )
    _mock_leave_http(monkeypatch, {"ok": True, "result": True})
    path = f"{API_PREFIX}/channel-bots/{bot['id']}/groups/-1001/leave"

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            unsigned = await client.post(path, json={})
            assert unsigned.status_code == 401
            assert unsigned.json()["error"]["code"] == "org_admin_signature_required"

            signed = await client.post(path, json={}, headers=_sign("POST", path))
            assert signed.status_code == 200
            data = signed.json()["data"]
            assert data["groups"] == []
            assert data["can_leave_groups"] is True
            assert BOT_TOKEN not in json.dumps(data)

    asyncio.run(scenario())
