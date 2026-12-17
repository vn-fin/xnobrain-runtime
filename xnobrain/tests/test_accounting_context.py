"""Concurrent attribution scopes must not exchange workload credentials."""

import asyncio
import unittest
from unittest.mock import patch

from xnobrain.integrations.accounting_context import current_accounting, inference_accounting
from xnobrain.integrations.conversation_credentials import workspace_router_key
from xnobrain.integrations.router_accounting import AccountingUnavailable


class AccountingContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_concurrent_agents_and_nested_children_are_context_local(self):
        async def invoke(key, conversation, run):
            with inference_accounting({"user_key": key, "agent_id": "agent"}, conversation, run):
                await asyncio.sleep(0)
                self.assertEqual(workspace_router_key(), key)
                self.assertEqual(current_accounting()["headers"]["X-GoRouter-Agent-Id"], "agent")
                parent = current_accounting()
                with inference_accounting(parent["binding"], conversation, run + "_child", run):
                    await asyncio.sleep(0)
                    self.assertEqual(
                        current_accounting()["headers"]["X-GoRouter-Parent-Run-Id"], run
                    )
                    self.assertNotIn("X-GoRouter-Request-Id", current_accounting()["headers"])
                self.assertEqual(current_accounting()["headers"]["X-GoRouter-Run-Id"], run)
            self.assertIsNone(current_accounting())

        with patch.dict("os.environ", {"RUNTIME_LLM_API_KEY": "not-used"}):
            await asyncio.gather(
                invoke("a", "conversation_a", "run_a"), invoke("b", "conversation_b", "run_b")
            )

    async def test_invalid_correlation_is_not_forwarded(self):
        with (
            self.assertRaises(AccountingUnavailable),
            inference_accounting({"user_key": "synthetic", "agent_id": "agent"}, "bad\nheader"),
        ):
            pass

    async def test_native_request_adapter_adds_correlation_without_reusing_request_id(self):
        from types import SimpleNamespace

        from xnobrain.integrations.conversation_runner import ConversationRunnerMixin

        agent = SimpleNamespace(_build_api_kwargs=lambda messages: {"messages": messages})
        ConversationRunnerMixin._install_provider_runtime_request_guard(agent)
        with inference_accounting(
            {"user_key": "synthetic", "agent_id": "agent"}, "conversation", "run"
        ):
            kwargs = agent._build_api_kwargs([])
        self.assertEqual(kwargs["extra_headers"]["X-GoRouter-Run-Id"], "run")
        self.assertNotIn("X-GoRouter-Request-Id", kwargs["extra_headers"])

    def test_sign_workspace_usage_matches_shared_test_vector(self):
        import hmac

        from xnobrain.integrations.accounting_context import sign_workspace_usage

        expected_key = "c375c5f67e7b3d12469241b1a031420aa505a10dc13422202d7d5fc978940e50"
        derived_key = hmac.digest(
            b"test-master", b"xnobrain-workspace-cost-v1\nws_test", "sha256"
        ).hex()
        self.assertEqual(derived_key, expected_key)

        headers = {
            "X-GoRouter-Agent-Id": "agent-1",
            "X-GoRouter-Conversation-Id": "conv-1",
            "X-GoRouter-Run-Id": "run-1",
        }
        with (
            patch.dict(
                "os.environ",
                {
                    "RUNTIME_WORKSPACE_ID": "ws_test",
                    "RUNTIME_WORKSPACE_COST_KEY": derived_key,
                },
            ),
            patch("xnobrain.integrations.accounting_context.time.time", return_value=1700000000),
        ):
            sign_workspace_usage(headers)

        self.assertEqual(
            headers["X-XNOBrain-Workspace-Proof"],
            "v1.1700000000.ws_test.564ba405aca0c5bb5f31beacde0a302419d1e2bc3681569e1e85805e251ca324",
        )

    def test_sign_workspace_usage_fails_closed_and_clears_stale_proof(self):
        from xnobrain.integrations.accounting_context import sign_workspace_usage

        for env in (
            {},
            {"RUNTIME_WORKSPACE_ID": "ws_test", "RUNTIME_WORKSPACE_COST_KEY": "not-hex"},
            {"RUNTIME_WORKSPACE_ID": "bad/ws", "RUNTIME_WORKSPACE_COST_KEY": "a" * 64},
            {"RUNTIME_WORKSPACE_ID": "ws_test", "RUNTIME_WORKSPACE_COST_KEY": "A" * 64},
        ):
            headers = {
                "X-GoRouter-Agent-Id": "agent-1",
                "X-XNOBrain-Workspace-Proof": "v1.1.stale.proof",
            }
            with (
                patch.dict("os.environ", env, clear=True),
                patch(
                    "xnobrain.integrations.workload_identity.resolve_service_identity",
                    return_value=None,
                ),
            ):
                sign_workspace_usage(headers)
            self.assertNotIn("X-XNOBrain-Workspace-Proof", headers)

    def test_a_machine_without_a_cost_key_warns_once(self):
        from xnobrain.integrations import accounting_context

        env = {"RUNTIME_WORKSPACE_ID": "ws_test", "RUNTIME_ACCOUNTING_MODE": "router"}
        with (
            patch.dict("os.environ", env, clear=True),
            patch.object(accounting_context, "_UNSIGNED_WARNED", False),
            patch(
                "xnobrain.integrations.workload_identity.resolve_service_identity",
                return_value=None,
            ),
            self.assertLogs(accounting_context.__name__, "WARNING") as logs,
        ):
            accounting_context.sign_workspace_usage({})
            accounting_context.sign_workspace_usage({})
        self.assertEqual(len(logs.records), 1)

    def test_router_transport_signs_helper_requests_outside_accounting_scope(self):
        from xnobrain.integrations.llm_router import LLMRouterClient

        client = LLMRouterClient(base_url="http://router.test")
        with patch.dict(
            "os.environ",
            {
                "RUNTIME_WORKSPACE_ID": "ws_test",
                "RUNTIME_WORKSPACE_COST_KEY": "a" * 64,
                "RUNTIME_LLM_API_KEY": "router-key",
            },
            clear=True,
        ):
            headers = client._request_headers()
        self.assertTrue(headers["X-XNOBrain-Workspace-Proof"].startswith("v1."))
        self.assertEqual(headers["Authorization"], "Bearer router-key")

    def test_credential_guard_strips_and_redacts_workspace_cost_key(self):
        from tools import code_execution_tool
        from tools.environments import local

        from xnobrain.integrations import credential_guard

        secret = "f" * 64
        with patch.dict(
            "os.environ",
            {"RUNTIME_WORKSPACE_COST_KEY": secret},
            clear=False,
        ):
            credential_guard.invalidate_value_cache()
            credential_guard._install_subprocess_env_guard()
            self.assertIn("RUNTIME_WORKSPACE_COST_KEY", local._ALWAYS_STRIP_KEYS)
            self.assertIn("RUNTIME_WORKSPACE_COST_KEY", local._HERMES_PROVIDER_ENV_BLOCKLIST)
            scrubbed = code_execution_tool._scrub_child_env(
                {"RUNTIME_WORKSPACE_COST_KEY": secret, "PATH": "/usr/bin"}
            )
            self.assertNotIn("RUNTIME_WORKSPACE_COST_KEY", scrubbed)
            self.assertNotIn(secret, credential_guard.redact_known_values(f"leaked {secret}"))
