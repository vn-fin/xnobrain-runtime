"""Channel bot service behavior and the org-admin signed routes."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import shutil
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from httpx import ASGITransport, AsyncClient

from xnobrain.integrations import control_channel_credentials as store
from xnobrain.repositories.files import FileRepository
from xnobrain.routes.channel_bots import org_admin_signature
from xnobrain.routes.definition import API_PREFIX
from xnobrain.routes.setup import setup_routes
from xnobrain.services.base import ServiceError
from xnobrain.services.channel_bots import ChannelBotsService
from xnobrain.services.channels import ChannelsService

TOKEN = "internal-test-token"
TENANT = "organization-org_1"
ORGANIZATION = "org_1"
USER = "user-1"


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


class _Platform:
    def __init__(self, root: Path, repository: FileRepository):
        self.repository = repository
        self.config = SimpleNamespace(root_profile=root)
        self.created: list[str] = []
        self.enabled: dict[str, bool] = {}
        self.prompts: dict[str, str] = {}
        self.skills: dict[str, bool] = {}
        self.agents = SimpleNamespace(
            _workspace_dir=self._workspace_dir,
            _write_workspace_cwd=self._write_workspace_cwd,
        )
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

    def _workspace_dir(self, agent_id: str) -> Path:
        return self.repository.profile_path(agent_id) / "workspace"

    def _write_workspace_cwd(self, profile: Path, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        path = Path(profile) / "config.yaml"
        config = {}
        if path.is_file():
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        config.setdefault("terminal", {})["cwd"] = str(workspace)
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    def create_agent(self, body):
        name = _slug(body["display_name"])
        profile = self.repository.profile_path(name)
        if profile.exists():
            raise ServiceError("agent exists", status=409, code="agent_exists")
        profile.mkdir(parents=True)
        self._workspace_dir(name).mkdir(parents=True)
        (profile / "config.yaml").write_text(
            yaml.safe_dump({"terminal": {"cwd": str(self._workspace_dir(name))}}),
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
            config.update(body["config"])
        path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        return config

    def list_skills(self, agent_id):
        return [{"skill_id": "skill-a", "name": "Skill A"}]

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
    # Keep the shared map in step with the fake store.
    original_put = control.put

    def put(profile_id, platform, values):
        record = original_put(profile_id, platform, values)
        store.remember(profile_id, platform, values)
        return record

    monkeypatch.setattr(control, "put", put)


def test_create_patch_and_delete_bot(service, platform):
    bot = service.create_bot({"name": "Tro Ly SSI", "channel": "telegram"})
    assert bot["id"] == "tro-ly-ssi"
    assert bot["status"] == "draft"
    assert bot["ready"] == {"channel": False, "prompt": False, "filters": False}
    assert bot["connection"]["state"] == "needs_token"
    assert (platform.repository.profile_path("tro-ly-ssi") / "workspace").is_dir()
    terminal = yaml.safe_load(
        (platform.repository.profile_path("tro-ly-ssi") / "config.yaml").read_text(
            encoding="utf-8"
        )
    )["terminal"]["cwd"]
    assert terminal == str(platform.repository.profile_path("tro-ly-ssi") / "workspace")

    updated = service.patch_bot(
        "tro-ly-ssi",
        {
            "config": {
                "prompt": "Tra loi cau hoi ve chung khoan",
                "scope": ["co phieu"],
                "block": ["tu van dau tu ca nhan"],
                "skills": ["skill-a"],
                "tools": ["terminal"],
            }
        },
    )
    assert updated["ready"]["prompt"] is True
    assert updated["ready"]["filters"] is True
    assert "Tro Ly SSI" in platform.prompts["tro-ly-ssi"]
    assert platform.skills["skill-a"] is True

    with pytest.raises(ServiceError) as raised:
        service.patch_bot("tro-ly-ssi", {"config": {"skills": ["missing"]}})
    assert raised.value.code == "unknown_skill"
    with pytest.raises(ServiceError) as raised:
        service.patch_bot("tro-ly-ssi", {"config": {"tools": ["missing"]}})
    assert raised.value.code == "unknown_tool"

    assert service.delete_bot("tro-ly-ssi") == {"deleted": True, "id": "tro-ly-ssi"}
    assert not platform.repository.profile_path("tro-ly-ssi").exists()


def test_active_requires_ready_and_returns_conflict(service, platform):
    service.create_bot({"name": "Chua San Sang", "channel": "telegram"})
    with pytest.raises(ServiceError) as raised:
        service.patch_bot("chua-san-sang", {"status": "active"})
    assert raised.value.status == 409
    assert raised.value.code == "channel_bot_not_ready"


def test_credential_goes_to_control_and_is_masked(service, platform, monkeypatch):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Bao Mat", "channel": "telegram"})
    token = "123456:abcdefghijklmnop"
    bot = service.put_credential("bot-bao-mat", {"fields": {"bot_token": token}})
    assert bot["connection"]["credential_masked"] == "\u2026mnop"
    assert token not in json.dumps(bot)
    assert control.platform_values("bot-bao-mat", "telegram") == {
        "TELEGRAM_BOT_TOKEN": token
    }
    env_path = platform.repository.profile_path("bot-bao-mat") / ".env"
    assert not env_path.exists() or token not in env_path.read_text(encoding="utf-8")

    cleared = service.delete_credential("bot-bao-mat")
    assert cleared["connection"]["state"] == "needs_token"
    assert control.platform_values("bot-bao-mat", "telegram") == {}


def test_group_binding_allows_only_one_group(service, monkeypatch):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Nhom", "channel": "telegram"})
    bound = service.bind_group("bot-nhom", {"group_id": "-1001234567890"})
    assert bound["group"]["id"] == "-1001234567890"
    with pytest.raises(ServiceError) as raised:
        service.bind_group("bot-nhom", {"group_id": "-1009999999999"})
    assert raised.value.status == 409
    assert raised.value.code == "channel_bot_group_bound"

    left = service.leave_group("bot-nhom")
    assert left["group"] is None
    assert left["status"] == "draft"


def _ready(service, bot_id: str, token: str = "123456:abcdefghijklmnop"):
    service.patch_bot(
        bot_id,
        {"config": {"prompt": "Ho tro", "scope": ["ho tro"], "block": ["khac"]}},
    )
    service.put_credential(bot_id, {"fields": {"bot_token": token}})
    return service.patch_bot(bot_id, {"status": "active"})


def test_active_open_access_uses_existing_dm_and_group_policy(
    service, platform, monkeypatch
):
    from xnobrain.services.channels import _GUEST_DM_USAGE_KEY

    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Open", "channel": "telegram"})
    bot = _ready(service, "bot-open")

    assert bot["ready"]["channel"] is True
    profile = platform.repository.profile_path("bot-open")
    config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    platform_config = config["platforms"]["telegram"]
    assert platform_config["enabled"] is True
    assert platform_config["extra"]["dm_policy"] == "open"
    env = platform.channels.repository.env(profile)
    assert env["TELEGRAM_ALLOW_ALL_USERS"] == "true"

    groups = platform.channels.repository.groups(profile)["platforms"]["telegram"]
    assert groups["group_access"] == "open"
    assert groups["daily_limit"] == 20
    assert groups["groups"] == {}
    assert platform.channels._group_is_approved(
        profile, "telegram", "-1009999999999"
    )
    assert "tin nhắn trực tiếp (DM)" in platform.prompts["bot-open"]
    assert "Không xử lý tin nhắn trực tiếp" not in platform.prompts["bot-open"]

    # Open group turns and open guest DMs share the existing per-sender limit.
    for index in range(20):
        asyncio.run(
            platform.channels._consume_group_turn(
                profile, "telegram", "-1009999999999", "sender-1", f"g{index}"
            )
        )
    with pytest.raises(ServiceError) as raised:
        asyncio.run(
            platform.channels._consume_group_turn(
                profile, "telegram", "-1009999999999", "sender-1", "g20"
            )
        )
    assert raised.value.status == 429
    for index in range(20):
        asyncio.run(
            platform.channels._consume_group_turn(
                profile, "telegram", _GUEST_DM_USAGE_KEY, "sender-1", f"d{index}"
            )
        )
    with pytest.raises(ServiceError) as raised:
        asyncio.run(
            platform.channels._consume_group_turn(
                profile, "telegram", _GUEST_DM_USAGE_KEY, "sender-1", "d20"
            )
        )
    assert raised.value.status == 429

    updated = service.patch_bot("bot-open", {"config": {"daily_limit": 5}})
    assert updated["config"]["daily_limit"] == 5
    groups = platform.channels.repository.groups(profile)["platforms"]["telegram"]
    assert groups["daily_limit"] == 5


def test_draft_and_paused_disable_channel_and_bound_group_restricts(
    service, platform, monkeypatch
):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Lifecycle", "channel": "telegram"})
    bot_id = "bot-lifecycle"
    profile = platform.repository.profile_path(bot_id)
    service.patch_bot(
        bot_id,
        {"config": {"prompt": "Ho tro", "scope": ["a"], "block": ["b"]}},
    )
    service.put_credential(
        bot_id, {"fields": {"bot_token": "123456:abcdefghijklmnop"}}
    )
    draft_config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    assert not draft_config.get("platforms", {}).get("telegram", {}).get("enabled")

    active = service.patch_bot(bot_id, {"status": "active"})
    assert active["status"] == "active"

    bound = service.bind_group(bot_id, {"group_id": "-1001234567890"})
    groups = platform.channels.repository.groups(profile)["platforms"]["telegram"]
    assert groups["group_access"] == "approval"
    assert set(groups["groups"]) == {"-1001234567890"}
    assert groups["groups"]["-1001234567890"]["status"] == "approved"
    assert not platform.channels._group_is_approved(
        profile, "telegram", "-1009999999999"
    )

    paused = service.patch_bot(bot_id, {"status": "paused"})
    assert paused["status"] == "paused"
    assert paused["group"]["id"] == "-1001234567890"
    paused_config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    assert paused_config["platforms"]["telegram"]["enabled"] is False

    left = service.leave_group(bot_id)
    assert left["group"] is None
    assert left["status"] == "paused"
    groups = platform.channels.repository.groups(profile)["platforms"]["telegram"]
    assert groups["group_access"] == "open"
    assert platform.channels._group_is_approved(profile, "telegram", "-1001234")

    paused_active = service.patch_bot(bot_id, {"status": "active"})
    assert paused_active["status"] == "active"
    cleared = service.delete_credential(bot_id)
    assert cleared["status"] == "paused"
    final_config = yaml.safe_load((profile / "config.yaml").read_text(encoding="utf-8"))
    assert final_config["platforms"]["telegram"]["enabled"] is False


def test_channel_patch_writes_tokens_to_control(service, platform, monkeypatch):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Patch", "channel": "telegram"})
    token = "123456:abcdefghijklmnop"
    state = platform.channels.patch_telegram("bot-patch", {"bot_token": token}, None)
    assert state["token_set"] is True
    assert control.platform_values("bot-patch", "telegram") == {
        "TELEGRAM_BOT_TOKEN": token
    }
    env_path = platform.repository.profile_path("bot-patch") / ".env"
    assert not env_path.exists() or token not in env_path.read_text(encoding="utf-8")


def test_channel_patch_falls_back_to_env_when_store_unconfigured(
    service, platform, monkeypatch
):
    control = _FakeControl()
    control.configured_flag = False
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Fallback", "channel": "telegram"})
    token = "123456:abcdefghijklmnop"
    platform.channels.patch_telegram("bot-fallback", {"bot_token": token}, None)
    env_text = (platform.repository.profile_path("bot-fallback") / ".env").read_text(
        encoding="utf-8"
    )
    assert f"TELEGRAM_BOT_TOKEN={token}" in env_text
    assert control.values == {}


def test_failed_get_me_is_persisted_and_cleared_by_new_credential(
    service, platform, monkeypatch
):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Test Ket Noi", "channel": "telegram"})
    bot_id = "bot-test-ket-noi"
    service.put_credential(
        bot_id, {"fields": {"bot_token": "123456:abcdefghijklmnop"}}
    )

    async def token_rejected(channel, token):
        return False, None, "Platform rejected the token", "token_rejected"

    monkeypatch.setattr(ChannelBotsService, "_get_me", staticmethod(token_rejected))
    result = asyncio.run(service.test_bot(bot_id))
    assert result["ok"] is False
    failed = service.get_bot(bot_id)
    assert failed["connection"]["state"] == "error"
    assert failed["connection"]["error"] == "token_rejected"
    assert failed["connection"]["checked_at"] is not None
    stored = json.loads(
        (platform.repository.profile_path(bot_id) / "channel_bot.json").read_text(
            encoding="utf-8"
        )
    )
    assert stored["last_test"]["get_me"] == {"ok": False, "error": "token_rejected"}

    # A fresh credential drops the stale verdict.
    service.put_credential(
        bot_id, {"fields": {"bot_token": "654321:ponmlkjihgfedcba"}}
    )
    cleared = service.get_bot(bot_id)
    assert cleared["connection"]["state"] == "connecting"
    assert cleared["connection"]["error"] is None
    stored = json.loads(
        (platform.repository.profile_path(bot_id) / "channel_bot.json").read_text(
            encoding="utf-8"
        )
    )
    assert "last_test" not in stored

    async def unreachable(channel, token):
        return False, None, "Platform did not answer", "platform_unreachable"

    monkeypatch.setattr(ChannelBotsService, "_get_me", staticmethod(unreachable))
    asyncio.run(service.test_bot(bot_id))
    network_failure = service.get_bot(bot_id)
    assert network_failure["connection"]["state"] == "error"
    assert network_failure["connection"]["error"] == "platform_unreachable"


def test_group_pending_entries_are_reported(service, platform, monkeypatch):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Cho Duyet", "channel": "telegram"})
    profile = platform.repository.profile_path("bot-cho-duyet")
    platform.channels._record_group_seen(profile, "telegram", "-100555", "Nhom thu")
    bot = service.get_bot("bot-cho-duyet")
    assert bot["pending_groups"][0]["id"] == "-100555"
    assert bot["pending_groups"][0]["name"] == "Nhom thu"


def test_status_active_enables_channel_when_ready(service, platform, monkeypatch):
    control = _FakeControl()
    _patch_control(monkeypatch, control)
    service.create_bot({"name": "Bot Hoat Dong", "channel": "telegram"})
    service.patch_bot(
        "bot-hoat-dong",
        {"config": {"prompt": "Ho tro", "scope": ["ho tro"], "block": ["khac"]}},
    )
    service.put_credential(
        "bot-hoat-dong", {"fields": {"bot_token": "123456:abcdefghijklmnop"}}
    )
    service.bind_group("bot-hoat-dong", {"group_id": "-1001234567890"})
    active = service.patch_bot("bot-hoat-dong", {"status": "active"})
    assert active["status"] == "active"
    assert active["ready"] == {"channel": True, "prompt": True, "filters": True}


# -- routes ---------------------------------------------------------------


def _sign(method: str, path: str) -> dict[str, str]:
    return {
        "x-xnobrain-org-admin-user": USER,
        "x-xnobrain-org-admin-signature": org_admin_signature(
            TOKEN, method, path, USER, TENANT, ORGANIZATION
        ),
    }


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


def test_routes_require_valid_org_admin_signature(app, service):
    service.create_bot({"name": "Bot Route", "channel": "telegram"})
    path = f"{API_PREFIX}/channel-bots"

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            unsigned = await client.get(path)
            assert unsigned.status_code == 401
            assert unsigned.json()["error"]["code"] == "org_admin_signature_required"

            forged = await client.get(
                path,
                headers={
                    "x-xnobrain-org-admin-user": USER,
                    "x-xnobrain-org-admin-signature": "0" * 64,
                },
            )
            assert forged.status_code == 401

            signed = await client.get(path, headers=_sign("GET", path))
            assert signed.status_code == 200
            assert signed.json()["data"]["items"][0]["id"] == "bot-route"

    asyncio.run(scenario())


def test_routes_report_not_ready_and_group_bound(app, service, monkeypatch):
    control = _FakeControl()
    _patch_control(monkeypatch, control)

    async def scenario():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                f"{API_PREFIX}/channel-bots",
                json={"name": "Bot API", "channel": "telegram"},
                headers=_sign("POST", f"{API_PREFIX}/channel-bots"),
            )
            assert created.status_code == 201
            bot_id = created.json()["data"]["id"]

            path = f"{API_PREFIX}/channel-bots/{bot_id}"
            not_ready = await client.patch(
                path,
                json={"status": "active"},
                headers=_sign("PATCH", path),
            )
            assert not_ready.status_code == 409
            assert not_ready.json()["error"]["code"] == "channel_bot_not_ready"

            first = await client.post(
                f"{path}/group",
                json={"group_id": "-1001234567890"},
                headers=_sign("POST", f"{path}/group"),
            )
            assert first.status_code == 200
            second = await client.post(
                f"{path}/group",
                json={"group_id": "-1009999999999"},
                headers=_sign("POST", f"{path}/group"),
            )
            assert second.status_code == 409
            assert second.json()["error"]["code"] == "channel_bot_group_bound"

            deleted = await client.delete(path, headers=_sign("DELETE", path))
            assert deleted.status_code == 204

    asyncio.run(scenario())
