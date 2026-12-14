"""Zalo Bot open access, bot history scope, and per-profile prompts."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from xnobrain.integrations import gateway_cli


def _adapter_class():
    class ZaloAdapter:
        def __init__(self, policy, home):
            self.config = SimpleNamespace(extra={"dm_policy": policy})
            self._home = home

        def _passes_allowlist(self, user_id):
            return False

        def _dm_history_allowed(self, user_id):
            return False

        def _group_is_approved(self, chat_id):
            return False

        def _resolve_state_home(self):
            return self._home

    gateway_cli._wrap_zalo_bot_open_access(ZaloAdapter)
    return ZaloAdapter


def _write_groups(home: Path, access: str) -> None:
    path = home / "zalo" / "groups.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"platforms": {"zalo_bot": {"group_access": access, "groups": {}}}}),
        encoding="utf-8",
    )


class ZaloBotOpenAccessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_open_policy_admits_dm_and_stores_history(self):
        adapter = _adapter_class()("open", self.home)
        self.assertTrue(adapter._passes_allowlist("u1"))
        self.assertTrue(adapter._dm_history_allowed("u1"))

    def test_pairing_policy_keeps_the_adapter_decision(self):
        adapter = _adapter_class()("pairing", self.home)
        self.assertFalse(adapter._passes_allowlist("u1"))
        self.assertFalse(adapter._dm_history_allowed("u1"))

    def test_open_group_access_puts_groups_in_history_scope(self):
        _write_groups(self.home, "open")
        adapter = _adapter_class()("pairing", self.home)
        self.assertTrue(adapter._group_is_approved("g1"))
        self.assertFalse(adapter._group_is_approved(""))

    def test_approval_group_access_needs_an_approved_group(self):
        _write_groups(self.home, "approval")
        adapter = _adapter_class()("open", self.home)
        self.assertFalse(adapter._group_is_approved("g1"))

    def test_wrap_is_idempotent(self):
        cls = _adapter_class()
        wrapped = cls._passes_allowlist
        gateway_cli._wrap_zalo_bot_open_access(cls)
        self.assertIs(cls._passes_allowlist, wrapped)

    def test_dm_authorization_follows_the_open_policy(self):
        source = SimpleNamespace(platform=SimpleNamespace(value="zalo_bot"), chat_type="dm")
        adapter = _adapter_class()("open", self.home)
        runner = SimpleNamespace(_adapter_for_source=lambda _source: adapter)
        self.assertTrue(gateway_cli._zalo_bot_dm_is_open(runner, source))
        adapter.config.extra["dm_policy"] = "pairing"
        self.assertFalse(gateway_cli._zalo_bot_dm_is_open(runner, source))
        other = SimpleNamespace(platform=SimpleNamespace(value="telegram"), chat_type="dm")
        self.assertFalse(gateway_cli._zalo_bot_dm_is_open(runner, other))


class ProfileSystemPromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = Path(self.tmp.name) / "profiles" / "bot"
        self.profile.mkdir(parents=True)
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump({"agent": {"system_prompt": "Kết câu bằng haha"}}),
            encoding="utf-8",
        )
        gateway_cli._PROFILE_PROMPT_CACHE.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def _override(self, value):
        return mock.patch("hermes_constants.get_hermes_home_override", return_value=value)

    def test_reads_the_active_profile_prompt(self):
        with self._override(str(self.profile)), mock.patch.dict(
            "os.environ", {"HERMES_HOME": self.tmp.name}
        ):
            self.assertEqual(gateway_cli._active_profile_system_prompt(), "Kết câu bằng haha")

    def test_outside_a_profile_returns_none(self):
        with self._override(None):
            self.assertIsNone(gateway_cli._active_profile_system_prompt())
        with self._override(str(self.profile)), mock.patch.dict(
            "os.environ", {"HERMES_HOME": str(self.profile)}
        ):
            self.assertIsNone(gateway_cli._active_profile_system_prompt())


if __name__ == "__main__":
    unittest.main()


class SeenGroupNameTests(unittest.TestCase):
    def test_telegram_group_title_is_recorded(self):
        source = SimpleNamespace(
            platform=SimpleNamespace(value="telegram"), chat_name="  Test   brain "
        )
        self.assertEqual(gateway_cli._seen_group_name(source), "Test brain")

    def test_unknown_platform_has_no_name(self):
        source = SimpleNamespace(platform=SimpleNamespace(value="slack"), chat_name="x")
        self.assertEqual(gateway_cli._seen_group_name(source), "")
