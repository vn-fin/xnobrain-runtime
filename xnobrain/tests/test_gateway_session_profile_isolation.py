"""Multiplexed gateway sessions never recover another profile's transcript."""

import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from xnobrain.integrations import gateway_cli

MAIN_KEY = "agent:main:telegram:dm:42"
CHANNEL_KEY = "agent:ho-tro-khach:telegram:dm:42"
LEGACY_KEY = "telegram:dm:42"


def _fake_gateway_session_module(*, with_method: bool = True):
    session_module = types.ModuleType("gateway.session")
    package = types.ModuleType("gateway")
    package.__path__ = []

    class SessionStore:
        def __init__(self, multiplex_profiles: bool):
            self.config = SimpleNamespace(multiplex_profiles=multiplex_profiles)
            self.original_calls = []

        @staticmethod
        def _profile_from_session_key(session_key):
            parts = str(session_key or "").split(":")
            if not parts or parts[0] != "agent":
                return None
            namespace = parts[1] if len(parts) > 1 and parts[1] else "main"
            return "default" if namespace == "main" else namespace

        def _recovered_row_allowed_for_active_profile(
            self, *, requested_session_key, recovered
        ):
            self.original_calls.append((requested_session_key, recovered))
            return True

    if not with_method:
        del SessionStore._recovered_row_allowed_for_active_profile

    session_module.SessionStore = SessionStore
    package.session = session_module
    return {
        "gateway": package,
        "gateway.session": session_module,
    }, SessionStore


class GatewaySessionProfileIsolationTests(unittest.TestCase):
    def install(self, *, with_method: bool = True):
        modules, store_class = _fake_gateway_session_module(with_method=with_method)
        module_patch = mock.patch.dict(sys.modules, modules)
        module_patch.start()
        self.addCleanup(module_patch.stop)
        gateway_cli.install_gateway_session_profile_isolation()
        return store_class

    def test_multiplex_rejects_root_row_for_channel_profile(self):
        store = self.install()(multiplex_profiles=True)

        allowed = store._recovered_row_allowed_for_active_profile(
            requested_session_key=CHANNEL_KEY,
            recovered={"session_key": MAIN_KEY},
        )

        self.assertFalse(allowed)
        self.assertEqual(store.original_calls, [])

    def test_multiplex_allows_same_profile_row(self):
        store = self.install()(multiplex_profiles=True)

        allowed = store._recovered_row_allowed_for_active_profile(
            requested_session_key=CHANNEL_KEY,
            recovered={"session_key": "agent:ho-tro-khach:telegram:dm:99"},
        )

        self.assertTrue(allowed)
        self.assertEqual(store.original_calls, [])

    def test_multiplex_allows_identical_session_key(self):
        store = self.install()(multiplex_profiles=True)

        allowed = store._recovered_row_allowed_for_active_profile(
            requested_session_key=CHANNEL_KEY,
            recovered={"session_key": CHANNEL_KEY},
        )

        self.assertTrue(allowed)
        self.assertEqual(store.original_calls, [])

    def test_multiplex_allows_legacy_row_for_main_profile(self):
        store = self.install()(multiplex_profiles=True)

        allowed = store._recovered_row_allowed_for_active_profile(
            requested_session_key=MAIN_KEY,
            recovered={"session_key": LEGACY_KEY},
        )

        self.assertTrue(allowed)
        self.assertEqual(store.original_calls, [])

    def test_multiplex_rejects_legacy_row_for_channel_profile(self):
        store = self.install()(multiplex_profiles=True)

        allowed = store._recovered_row_allowed_for_active_profile(
            requested_session_key=CHANNEL_KEY,
            recovered={"session_key": LEGACY_KEY},
        )

        self.assertFalse(allowed)
        self.assertEqual(store.original_calls, [])

    def test_multiplex_off_defers_to_the_original_guard(self):
        store = self.install()(multiplex_profiles=False)

        allowed = store._recovered_row_allowed_for_active_profile(
            requested_session_key=CHANNEL_KEY,
            recovered={"session_key": MAIN_KEY},
        )

        self.assertTrue(allowed)
        self.assertEqual(
            store.original_calls,
            [(CHANNEL_KEY, {"session_key": MAIN_KEY})],
        )

    def test_install_is_idempotent(self):
        store_class = self.install()
        installed = store_class._recovered_row_allowed_for_active_profile

        gateway_cli.install_gateway_session_profile_isolation()

        self.assertIs(
            store_class._recovered_row_allowed_for_active_profile, installed
        )
        self.assertTrue(getattr(installed, "_xnobrain_profile_isolation", False))

    def test_missing_upstream_method_warns_without_crashing(self):
        modules, store_class = _fake_gateway_session_module(with_method=False)
        with (
            mock.patch.dict(sys.modules, modules),
            self.assertLogs("xnobrain.integrations.gateway_cli", level="WARNING"),
        ):
            gateway_cli.install_gateway_session_profile_isolation()

        self.assertFalse(
            hasattr(store_class, "_recovered_row_allowed_for_active_profile")
        )


if __name__ == "__main__":
    unittest.main()
