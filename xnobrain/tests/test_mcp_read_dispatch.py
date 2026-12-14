"""Keep slow MCP profile reads off the API event loop."""

import asyncio
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xnobrain.handlers.api import APIHandlers
from xnobrain.handlers.operations.mcp import operations
from xnobrain.services.mcp import MCPService
from xnobrain.trusted_context import TrustedRequestContext


class MCPReadDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch("xnobrain.handlers.operations.OPERATION_GROUPS", (operations,)))
        self.agents = Mock()
        service = MCPService(Mock(), self.agents, Mock(), Mock())
        self.handler = APIHandlers(SimpleNamespace(mcp=service))
        self.request = SimpleNamespace(
            path_params={"agent_id": "agent-a"},
            scope={"route": SimpleNamespace(name="mcp_get")},
        )
        self.trusted = TrustedRequestContext(
            subject="owner", organization_id="org-test", channel_manage_agent_id="agent-a"
        )

    async def test_read_allows_loop_to_continue_before_profile_io_finishes(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        loop_thread = threading.get_ident()

        def read_profile(agent_id):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(release.wait(timeout=3))
            return {"servers": {}, "chat_status": {}}

        self.agents.get_mcp.side_effect = read_profile
        with patch("xnobrain.handlers.operations.mcp.from_request", return_value=self.trusted):
            task = asyncio.create_task(self.handler.dispatch(self.request, {}))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                self.assertFalse(task.done())
            finally:
                release.set()
                response = await task
        self.agents.get_mcp.assert_called_once_with("agent-a")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["data"], {"servers": {}, "chat_status": {}})

    async def test_wrong_agent_grant_is_rejected_before_profile_io(self):
        self.request.path_params["agent_id"] = "agent-b"
        with patch("xnobrain.handlers.operations.mcp.from_request", return_value=self.trusted):
            response = await self.handler.dispatch(self.request, {})
        self.assertEqual(response.status_code, 403)
        self.agents.get_mcp.assert_not_called()
