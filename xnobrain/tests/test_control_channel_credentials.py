"""Control channel credential client, process map, and one-time migration."""

from __future__ import annotations

import json
import os
from unittest import mock

import pytest

from xnobrain.integrations import control_channel_credentials as store
from xnobrain.integrations.control_channel_credentials import (
    ChannelCredentialClient,
    ChannelCredentialError,
)

CONTROL = "https://control.test"
TOKEN = "internal-service-token"


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _Client:
    def __init__(self, handler=None):
        self.handler = handler
        self.calls: list[tuple[str, str, dict | None]] = []

    def request(self, method: str, url: str, *, headers=None, json=None):
        self.calls.append((method, url, json))
        if self.handler is not None:
            return self.handler(method, url, json)
        return _Response(200, {"available": True, "items": [], "deleted": 0})


@pytest.fixture(autouse=True)
def _reset_store(monkeypatch):
    store.reset_for_tests()
    monkeypatch.setenv("RUNTIME_CONTROL_URL", CONTROL)
    monkeypatch.setenv("RUNTIME_WORKSPACE_ID", "workspace-1")
    monkeypatch.setenv("RUNTIME_INTERNAL_SERVICE_TOKEN", TOKEN)
    for name in (
        "RUNTIME_WORKLOAD_ID",
        "RUNTIME_WORKLOAD_TOKEN",
        "RUNTIME_WORKSPACE_OWNER_TENANT_ID",
        "RUNTIME_WORKLOAD_IDENTITY_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
    store.reset_for_tests()


def test_status_and_fetch_use_identity_and_never_mask_whole_secret():
    def handler(method, url, payload):
        if url.endswith("/status"):
            return _Response(200, {"available": True})
        return _Response(
            200,
            {
                "items": [
                    {
                        "profile_id": "agent-one",
                        "platform": "telegram",
                        "values": {"TELEGRAM_BOT_TOKEN": "123456:abcdefghijklmnop"},
                        "masked": {"TELEGRAM_BOT_TOKEN": "\u2026mnop"},
                        "revision": 2,
                        "updated_at": "2026-12-09T00:00:00Z",
                    }
                ]
            },
        )

    client = _Client(handler)
    credential = ChannelCredentialClient(client)
    assert credential.status() == "available"
    records = credential.fetch(["agent-one"])
    assert len(records) == 1
    assert records[0].values["TELEGRAM_BOT_TOKEN"] == "123456:abcdefghijklmnop"
    assert "123456" not in repr(records[0])
    assert client.calls[0][0] == "GET"
    assert client.calls[0][1] == CONTROL + store._PATH + "/status"
    assert client.calls[1][2] == {"profile_ids": ["agent-one"]}


def test_put_and_delete_send_contract_bodies():
    client = _Client(
        lambda method, url, payload: _Response(
            200,
            {
                "profile_id": "agent-one",
                "platform": "zalo_bot",
                "masked": {"ZALO_BOT_TOKEN": "\u2026zzzz"},
                "revision": 1,
                "updated_at": "2026-12-09T00:00:00Z",
                "deleted": 1,
            },
        )
    )
    credential = ChannelCredentialClient(client)
    record = credential.put("agent-one", "zalo_bot", {"ZALO_BOT_TOKEN": "123:zzzz"})
    assert record.masked["ZALO_BOT_TOKEN"].endswith("zzzz")
    assert client.calls[-1][0] == "PUT"
    assert client.calls[-1][2]["values"] == {"ZALO_BOT_TOKEN": "123:zzzz"}
    assert credential.delete("agent-one", "zalo_bot") == 1
    assert client.calls[-1][0] == "DELETE"
    assert client.calls[-1][2] == {"profile_id": "agent-one", "platform": "zalo_bot"}


def test_unavailable_store_is_reported_not_leaked():
    client = _Client(lambda method, url, payload: _Response(503, {"error": {"code": "x"}}))
    credential = ChannelCredentialClient(client)
    assert credential.status(refresh=True) == "unavailable"
    with pytest.raises(ChannelCredentialError) as raised:
        credential.fetch()
    assert raised.value.reason == "unavailable"
    assert "123456" not in str(raised.value)


def test_remembered_values_join_guard_redaction_and_profile_paths():
    from xnobrain.integrations import credential_guard

    store.remember("agent-one", "telegram", {"TELEGRAM_BOT_TOKEN": "secret-token-1234"})
    assert store.values_for_profile("agent-one") == {
        "TELEGRAM_BOT_TOKEN": "secret-token-1234"
    }
    assert store.masked_for_profile("agent-one") == {"TELEGRAM_BOT_TOKEN": "\u2026" + "1234"}
    assert credential_guard.redact_known_values("see secret-token-1234") == "see ***"
    store.forget("agent-one", "telegram")
    assert store.values_for_profile("agent-one") == {}


def test_migration_moves_only_channel_credentials_and_is_idempotent(monkeypatch, tmp_path):
    root = tmp_path / "root"
    profiles = tmp_path / "profiles"
    profile = profiles / "agent-one"
    root.mkdir()
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_ROOT_PROFILE", str(root))
    monkeypatch.setenv("HERMES_PROFILES_ROOT", str(profiles))
    env_file = profile / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=123456:abcdefghijklmnop\n"
        "PROFILE_LOCAL_KEY=keep-me\n"
        "EMAIL_PASSWORD=not-storable\n",
        encoding="utf-8",
    )
    sent: list[tuple[str, dict]] = []

    class _MigrationClient:
        def put(self, profile_id, platform, values):
            sent.append((platform, values))
            return object()

    migrated = store.migrate_env_credentials(_MigrationClient(), [profile])
    assert migrated == 1
    assert sent == [("telegram", {"TELEGRAM_BOT_TOKEN": "123456:abcdefghijklmnop"})]
    remaining = env_file.read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN" not in remaining
    assert "PROFILE_LOCAL_KEY=keep-me" in remaining
    assert "EMAIL_PASSWORD=not-storable" in remaining
    assert store.value("agent-one", "TELEGRAM_BOT_TOKEN") == "123456:abcdefghijklmnop"
    # Idempotent: nothing left to migrate.
    assert store.migrate_env_credentials(_MigrationClient(), [profile]) == 0
    assert len(sent) == 1


def test_migration_keeps_env_when_control_is_unavailable(monkeypatch, tmp_path):
    root = tmp_path / "root"
    profiles = tmp_path / "profiles"
    profile = profiles / "agent-one"
    root.mkdir()
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_ROOT_PROFILE", str(root))
    monkeypatch.setenv("HERMES_PROFILES_ROOT", str(profiles))
    env_file = profile / ".env"
    env_file.write_text("ZALO_BOT_TOKEN=123:abcdefgh\n", encoding="utf-8")

    class _Unavailable:
        def put(self, profile_id, platform, values):
            raise ChannelCredentialError("unavailable", 503)

    assert store.migrate_env_credentials(_Unavailable(), [profile]) == 0
    assert "ZALO_BOT_TOKEN=123:abcdefgh" in env_file.read_text(encoding="utf-8")
    assert store.values_for_profile("agent-one") == {}


def test_conversation_scope_prefers_in_memory_control_values(tmp_path):
    from agent.secret_scope import get_secret

    from xnobrain.integrations.conversation_credentials import conversation_profile_scope

    profile = tmp_path / "agent-one"
    profile.mkdir()
    store.remember(
        "agent-one",
        "telegram",
        {"TELEGRAM_BOT_TOKEN": "in-memory-control-token"},
    )
    with conversation_profile_scope(profile):
        assert get_secret("TELEGRAM_BOT_TOKEN") == "in-memory-control-token"
    assert not (profile / ".env").exists()
    assert "TELEGRAM_BOT_TOKEN" not in os.environ


def test_sync_reads_and_replaces_whole_map():
    def handler(method, url, payload):
        if url.endswith("/status"):
            return _Response(200, {"available": True})
        return _Response(
            200,
            {
                "items": [
                    {
                        "profile_id": "agent-one",
                        "platform": "telegram",
                        "values": {"TELEGRAM_BOT_TOKEN": "synced-token"},
                        "masked": {},
                    }
                ]
            },
        )

    with mock.patch.object(
        store, "ChannelCredentialClient", lambda: ChannelCredentialClient(_Client(handler))
    ):
        result = store.sync_channel_credentials(migrate=False)
    assert result["available"] is True
    assert store.value("agent-one", "TELEGRAM_BOT_TOKEN") == "synced-token"
    assert json.dumps(result)
