"""Config writes must work inside a chat turn; MCP writes must still wait for it."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from xnobrain.integrations import extension_policy
from xnobrain.integrations.hermes import AgentManager
from xnobrain.repositories import StoreError
from xnobrain.repositories.custom_page_locks import ExecutionLease, lifecycle_gate
from xnobrain.repositories.runtime_update_gate import is_coordination_file


class ConfigGateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = self.root / "research"
        self.profile.mkdir()
        environment = patch.dict(os.environ, {"DATA_DIR": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)

    def hold_turn(self):
        lease = ExecutionLease(self.root, "research")
        self.addCleanup(lease.close)

    def config(self):
        return yaml.safe_load((self.profile / "config.yaml").read_text())

    def test_chat_turn_can_prepare_its_own_profile(self):
        manager = AgentManager(
            root_profile=self.root / "root",
            profiles_root=self.root,
            legacy_agents_root=self.root / "legacy",
        )
        self.hold_turn()
        manager._ensure_router_profile(self.profile)
        self.assertEqual(self.config()["prompt_caching"]["cache_ttl"], "1h")

    def test_mcp_write_still_requires_an_idle_agent(self):
        self.hold_turn()
        with self.assertRaises(StoreError) as caught:
            extension_policy.update_config(
                self.profile, lambda config: config.update(mcp_servers={}), preserve_mcp=False
            )
        self.assertEqual(caught.exception.code, "custom_page_jobs_active")

    def test_lifecycle_owner_can_write_config(self):
        with lifecycle_gate(self.root, "research"):
            extension_policy.update_config(self.profile, lambda config: config.update(x=1))
        self.assertEqual(self.config()["x"], 1)

    def test_config_write_waits_out_another_lifecycle_owner(self):
        entered, leave = threading.Event(), threading.Event()

        def own():
            with lifecycle_gate(self.root, "research"):
                entered.set()
                leave.wait(10)

        owner = threading.Thread(target=own)
        owner.start()
        self.addCleanup(owner.join)
        self.addCleanup(leave.set)
        self.assertTrue(entered.wait(5))
        with self.assertRaises(StoreError) as caught:
            extension_policy.update_config(self.profile, lambda config: config.update(x=1))
        self.assertEqual(caught.exception.code, "custom_page_storage_busy")

    def test_concurrent_writers_in_turns_keep_every_change(self):
        self.hold_turn()
        failures = []

        def add(index):
            try:
                extension_policy.update_config(
                    self.profile, lambda config: config.update({f"k{index}": index})
                )
            except Exception as error:  # noqa: BLE001
                failures.append(error)

        writers = [threading.Thread(target=add, args=(index,)) for index in range(8)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join()
        self.assertEqual(failures, [])
        self.assertEqual({f"k{index}" for index in range(8)} - set(self.config()), set())

    def test_config_lock_is_a_coordination_file(self):
        extension_policy.update_config(self.profile, lambda config: config.update(x=1))
        locks = list(self.root.glob(".custom-page-config-*.lock"))
        self.assertEqual(len(locks), 1)
        self.assertTrue(is_coordination_file(locks[0], self.root))


if __name__ == "__main__":
    unittest.main()
