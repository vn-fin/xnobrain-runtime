"""Cron home target is chosen from approved senders/groups only."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from xnobrain.repositories.files import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.channels import ChannelsService
from xnobrain.services.cron import CronService
from xnobrain.tests.test_channels_cron_target import _Agents


class HomeTargetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.profiles = root / "profiles"
        self.profile = self.profiles / "agent-1"
        self.profile.mkdir(parents=True)
        (self.profiles / "big-brother").mkdir()
        env = mock.patch.dict(
            os.environ,
            {"FT_ENABLE_AGENT_CHANNELS": "true", "RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": ""},
        )
        env.start()
        self.addCleanup(env.stop)
        self.repository = FileRepository(
            root / "data", self.profiles, root_profile=self.profiles / "big-brother"
        )
        platform = SimpleNamespace(repository=self.repository, agents=SimpleNamespace())
        self.service = ChannelsService(platform)

    def _approved(self, users=("111",), groups=("-100",)):
        pairings = {"approved": [{"user_id": u} for u in users]}
        grouped = {"approved": [{"group_id": g} for g in groups]}
        return (
            mock.patch.object(self.service, "list_pairings", mock.AsyncMock(return_value=pairings)),
            mock.patch.object(self.service, "list_groups", mock.AsyncMock(return_value=grouped)),
            mock.patch.object(self.service, "_profile", return_value=self.profile),
        )

    async def test_approved_sender_or_group_is_accepted(self):
        for target in ("111", "-100"):
            a, b, c = self._approved()
            with a, b, c, mock.patch.object(
                self.service, "_patch_bot", return_value={"home_channel": target}
            ) as patch:
                result = await self.service.set_home_target("agent-1", "telegram", target, object())
            self.assertEqual(result, {"platform": "telegram", "home_channel": target})
            self.assertEqual(patch.call_args.args[1], {"home_channel": target})

    async def test_unapproved_target_is_refused(self):
        a, b, c = self._approved()
        with a, b, c, mock.patch.object(self.service, "_patch_bot") as patch:
            with self.assertRaises(ServiceError) as raised:
                await self.service.set_home_target("agent-1", "telegram", "999", object())
        self.assertEqual(raised.exception.code, "home_target_not_approved")
        patch.assert_not_called()

    async def test_null_clears_home(self):
        with mock.patch.object(
            self.service, "_patch_bot", return_value={"home_channel": None}
        ) as patch:
            result = await self.service.set_home_target("agent-1", "telegram", None, object())
        self.assertIsNone(result["home_channel"])
        self.assertEqual(patch.call_args.args[1], {"home_channel": None})

    def test_cron_option_available_when_profile_env_has_home(self):
        cron = CronService(self.repository, _Agents(self.profiles))
        rows = [{"id": "telegram", "name": "Telegram", "home_target_set": False,
                 "home_env_var": "TELEGRAM_HOME_CHANNEL"}]

        def option():
            with mock.patch.object(cron, "_native_module", return_value=rows):
                found = cron.list_delivery_target_options("agent-1")["options"]
            return next(item for item in found if item["id"] == "telegram")

        self.assertFalse(option()["available"])
        self.profile.joinpath(".env").write_text("TELEGRAM_HOME_CHANNEL=111\n", encoding="utf-8")
        self.assertTrue(option()["available"])


if __name__ == "__main__":
    unittest.main()
