"""Focused tests for the organization Brain channel-bot tool."""

from __future__ import annotations

import json
import unittest
import uuid
from types import SimpleNamespace

from xnobrain.integrations import channel_bot_tools as tools
from xnobrain.services.base import ServiceError
from xnobrain.trusted_context import TrustedRequestContext


def _dto(**overrides):
    bot = {
        "id": "bot-1",
        "name": "Hỗ trợ",
        "channel": "Telegram",
        "status": "draft",
        "connected": False,
        "groups": [{"id": "1"}, {"id": "2"}],
        "key_masked": "123456:****",
        "team_id": "",
        "prompt": "Trả lời khách hàng.",
    }
    bot.update(overrides)
    return bot


class FakeChannelBotsService:
    def __init__(self):
        self.calls = []
        self.error = None
        self.bot = _dto()
        self.items = [_dto()]

    def _raise(self):
        if self.error is not None:
            raise self.error

    def list_bots(self):
        self.calls.append(("list_bots",))
        self._raise()
        return {"items": self.items}

    def get_bot(self, bot_id):
        self.calls.append(("get_bot", bot_id))
        self._raise()
        return self.bot

    def options(self, bot_id):
        self.calls.append(("options", bot_id))
        self._raise()
        return {"skills": [{"id": "support"}], "tools": [{"id": "web"}]}

    def activity(self, bot_id, cursor=None):
        self.calls.append(("activity", bot_id, cursor))
        self._raise()
        return {"items": [{"kind": "reply"}], "next_cursor": ""}

    def create_bot(self, body, *, trusted=None):
        self.calls.append(("create_bot", body))
        self._raise()
        return _dto(name=body.get("name") or "Hỗ trợ")

    def patch_bot(self, bot_id, body, *, trusted=None):
        self.calls.append(("patch_bot", bot_id, body))
        self._raise()
        return self.bot


class ChannelBotToolTests(unittest.TestCase):
    def setUp(self):
        self.service = FakeChannelBotsService()
        self.principal = TrustedRequestContext(
            subject="admin",
            tenant_id="organization-org-1",
            organization_id="org-1",
            channel_manage_agent_id="big-brother",
        )
        self.session = uuid.uuid4().hex

    def _call(self, args, *, principal="default"):
        principal = self.principal if principal == "default" else principal
        with tools.bind_run(self.service, self.session, principal):
            return json.loads(
                tools.call(tools.TOOL_NAME, args, session_id=self.session)
            )

    def test_list_returns_compact_bots_without_secrets(self):
        result = self._call({"action": "list"})
        self.assertTrue(result["success"])
        self.assertEqual(
            result["bots"],
            [
                {
                    "id": "bot-1",
                    "name": "Hỗ trợ",
                    "channel": "Telegram",
                    "status": "draft",
                    "connected": False,
                    "groups_count": 2,
                }
            ],
        )
        self.assertNotIn("key_masked", json.dumps(result))
        self.assertEqual(self.service.calls, [("list_bots",)])

    def test_get_returns_dto_without_key_masked(self):
        result = self._call({"action": "get", "bot_id": "bot-1"})
        self.assertTrue(result["success"])
        self.assertEqual(result["bot"]["id"], "bot-1")
        self.assertEqual(result["bot"]["prompt"], "Trả lời khách hàng.")
        self.assertNotIn("key_masked", result["bot"])
        self.assertEqual(self.service.calls, [("get_bot", "bot-1")])

    def test_options_and_activity_dispatch(self):
        options = self._call({"action": "options", "bot_id": "bot-1"})
        self.assertTrue(options["success"])
        self.assertEqual(options["options"]["skills"][0]["id"], "support")

        activity = self._call({"action": "activity", "bot_id": "bot-1", "cursor": "50"})
        self.assertTrue(activity["success"])
        self.assertEqual(activity["activity"]["items"][0]["kind"], "reply")
        self.assertEqual(
            self.service.calls,
            [("options", "bot-1"), ("activity", "bot-1", "50")],
        )

    def test_create_validates_body_and_points_to_the_page(self):
        result = self._call(
            {
                "action": "create",
                "bot": {
                    "name": "CSKH",
                    "channel": "Telegram",
                    "model": "gpt-4o",
                    "prompt": "Trả lời khách hàng.",
                    "filters": {"scope": ["đơn hàng"]},
                },
            }
        )
        self.assertTrue(result["success"])
        self.assertEqual(self.service.calls[0][0], "create_bot")
        body = self.service.calls[0][1]
        self.assertEqual(body["name"], "CSKH")
        self.assertEqual(body["channel"], "Telegram")
        self.assertEqual(body["model"], "gpt-4o")
        self.assertEqual(body["filters"]["scope"], ["đơn hàng"])
        self.assertNotIn("key_masked", result["bot"])
        self.assertIn("Agent → Bot hỗ trợ kênh → CSKH → tab Kênh", result["bot"]["next_steps"])
        self.assertIn("token Telegram", result["bot"]["next_steps"])

    def test_update_sends_only_given_fields_and_adds_next_steps(self):
        result = self._call(
            {
                "action": "update",
                "bot_id": "bot-1",
                "bot": {"tone": "Ngắn gọn"},
            }
        )
        self.assertTrue(result["success"])
        self.assertEqual(
            self.service.calls,
            [("patch_bot", "bot-1", {"tone": "Ngắn gọn"})],
        )
        self.assertIn("next_steps", result["bot"])

    def test_update_passes_model_and_serves_activation_guard_error(self):
        result = self._call(
            {
                "action": "update",
                "bot_id": "bot-1",
                "bot": {"status": "active", "model": "claude-3.7"},
            }
        )
        self.assertTrue(result["success"])
        self.assertEqual(
            self.service.calls[-1],
            ("patch_bot", "bot-1", {"status": "active", "model": "claude-3.7"}),
        )

        self.service.error = ServiceError(
            "channel bot model is required",
            status=422,
            code="channel_bot_model_required",
        )
        failed = self._call(
            {"action": "update", "bot_id": "bot-1", "bot": {"status": "active"}}
        )
        self.assertFalse(failed["success"])
        self.assertEqual(
            failed["error"],
            {
                "code": "channel_bot_model_required",
                "message": "channel bot model is required",
            },
        )

    def test_connected_bot_has_no_next_steps(self):
        self.service.bot = _dto(connected=True)
        result = self._call(
            {"action": "update", "bot_id": "bot-1", "bot": {"tone": "Ngắn gọn"}}
        )
        self.assertTrue(result["success"])
        self.assertNotIn("next_steps", result["bot"])

    def test_channel_specific_next_steps(self):
        cases = {
            "Telegram": "token Telegram",
            "Zalo": "token Zalo Bot",
            "ZaloCN": "QR",
            "Slack": "hai token Slack",
        }
        for channel, expected in cases.items():
            with self.subTest(channel=channel):
                self.service.bot = _dto(channel=channel, connected=False)
                result = self._call(
                    {"action": "update", "bot_id": "bot-1", "bot": {"tone": "x"}}
                )
                self.assertIn(expected, result["bot"]["next_steps"])

    def test_credential_looking_keys_are_rejected_everywhere(self):
        cases = (
            {"action": "create", "bot": {"name": "x", "channel": "Telegram", "bot_token": "s"}},
            {"action": "create", "bot": {"name": "x", "channel": "Telegram", "app_token": "s"}},
            {"action": "create", "bot": {"name": "x", "channel": "Telegram", "secret": "s"}},
            {
                "action": "create",
                "bot": {
                    "name": "x",
                    "channel": "Telegram",
                    "filters": {"action": "x", "password": "s"},
                },
            },
            {"action": "update", "bot_id": "bot-1", "bot": {"credential": "s"}},
            {"action": "list", "token": "s"},
        )
        for args in cases:
            with self.subTest(args=args):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(
                    result["error"]["code"], "channel_bots_credentials_not_accepted"
                )
                self.assertNotIn('"s"', json.dumps(result))
        self.assertEqual(self.service.calls, [])

    def test_unknown_action_and_missing_bot_id_are_rejected(self):
        for args in (
            {"action": "delete", "bot_id": "bot-1"},
            {"action": "get"},
            {"action": "update", "bot": {"tone": "x"}},
            {"action": "list", "bot_id": "bot-1"},
            {"action": "list", "cursor": "1"},
        ):
            with self.subTest(args=args):
                result = self._call(args)
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "invalid_channel_bots_request")

    def test_invalid_bot_body_is_rejected_before_the_service(self):
        for body in (
            {"channel": "Telegram"},
            {"name": "x", "channel": "Telegram", "unknown_field": True},
            {"name": "x", "channel": "Telegram", "daily_limit": 0},
        ):
            with self.subTest(body=body):
                result = self._call({"action": "create", "bot": body})
                self.assertFalse(result["success"])
                self.assertEqual(result["error"]["code"], "invalid_channel_bots_request")
        self.assertEqual(self.service.calls, [])

    def test_service_error_maps_to_compact_error(self):
        self.service.error = ServiceError(
            "channel bot not found", status=404, code="not_found"
        )
        result = self._call({"action": "get", "bot_id": "missing"})
        self.assertFalse(result["success"])
        self.assertEqual(
            result["error"], {"code": "not_found", "message": "channel bot not found"}
        )

    def test_unbound_run_requires_authority(self):
        result = json.loads(
            tools.call(tools.TOOL_NAME, {"action": "list"}, session_id="unbound")
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "channel_bots_authority_required")

    def test_bind_rejects_unsigned_principal(self):
        for principal in (
            None,
            SimpleNamespace(
                subject="admin",
                organization_id="org-1",
                channel_manage_agent_id="big-brother",
            ),
            TrustedRequestContext(),
            TrustedRequestContext(subject="admin", organization_id="org-1"),
        ):
            with self.subTest(principal=principal):
                with tools.bind_run(self.service, self.session, principal) as bound:
                    self.assertFalse(bound)
                result = json.loads(
                    tools.call(
                        tools.TOOL_NAME, {"action": "list"}, session_id=self.session
                    )
                )
                self.assertEqual(
                    result["error"]["code"], "channel_bots_authority_required"
                )


class ChannelBotGatingTests(unittest.TestCase):
    def _principal(self, **overrides):
        values = {
            "subject": "admin",
            "organization_id": "org-1",
            "channel_manage_agent_id": "big-brother",
        }
        values.update(overrides)
        return TrustedRequestContext(**values)

    def test_only_the_signed_organization_brain_is_allowed(self):
        self.assertTrue(
            tools.allowed_for_run(
                self._principal(), name="big-brother", organization_connect=True
            )
        )

    def test_personal_runs_and_other_agents_are_not_allowed(self):
        cases = (
            ("personal", self._principal(organization_id=""), "big-brother", False),
            ("non-brain", self._principal(channel_manage_agent_id="sales"), "sales", True),
            ("other-agent", self._principal(), "sales", True),
            ("not-manager", self._principal(channel_manage_agent_id="sales"), "big-brother", True),
        )
        for label, principal, name, organization_connect in cases:
            with self.subTest(label=label):
                self.assertFalse(
                    tools.allowed_for_run(
                        principal, name=name, organization_connect=organization_connect
                    )
                )

    def test_unsigned_principals_are_not_allowed(self):
        for principal in (
            None,
            SimpleNamespace(
                subject="admin",
                organization_id="org-1",
                channel_manage_agent_id="big-brother",
            ),
            TrustedRequestContext(subject="", organization_id="org-1", channel_manage_agent_id="big-brother"),
            TrustedRequestContext(subject="admin", organization_id="org-1"),
        ):
            with self.subTest(principal=principal):
                self.assertFalse(
                    tools.allowed_for_run(
                        principal, name="big-brother", organization_connect=True
                    )
                )


class ChannelBotRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.service = FakeChannelBotsService()
        self.principal = TrustedRequestContext(
            subject="admin",
            organization_id="org-1",
            channel_manage_agent_id="big-brother",
        )
        self.session = uuid.uuid4().hex
        self.profile = "/tmp/channel-bot-tool-profile"

    def test_install_requires_binding_and_skips_delegated_children(self):
        unbound = SimpleNamespace(tools=[], valid_tool_names=set())
        tools.install_tools(unbound, "not-bound", self.profile)
        self.assertEqual(unbound.tools, [])

        bound = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=["web"])
        with tools.bind_run(self.service, self.session, self.principal):
            tools.install_tools(bound, self.session, self.profile)
            self.assertEqual(len(bound.tools), 1)
            self.assertIn(tools.TOOL_NAME, bound.valid_tool_names)
            self.assertIn(tools.TOOLSET, bound.enabled_toolsets)

            from hermes_constants import hermes_home_key
            from tools.registry import registry

            scope = hermes_home_key(self.profile)
            self.assertIsNotNone(registry.get_entry(tools.TOOL_NAME, scope=scope))

            child = SimpleNamespace(tools=[], valid_tool_names=set(), _delegate_depth=1)
            tools.install_tools(child, self.session, self.profile)
            self.assertEqual(child.tools, [])

    def test_schema_has_no_credential_fields(self):
        schema = tools._function_schema()
        properties = schema["parameters"]["properties"]
        self.assertEqual(set(properties), {"action", "bot_id", "bot", "cursor"})
        for name in properties:
            self.assertNotIn("token", name)
            self.assertNotIn("secret", name)
        self.assertIn("model", properties["bot"]["description"])
        self.assertIn("never accepts tokens", schema["description"])
        self.assertIn(tools.TOOL_NAME, tools.CHANNEL_BOTS_GUIDANCE)
        self.assertIn("Agent → Bot hỗ trợ kênh", tools.CHANNEL_BOTS_GUIDANCE)


if __name__ == "__main__":
    unittest.main()
