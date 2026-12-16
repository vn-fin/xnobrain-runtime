import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

from xnobrain.integrations.llm_router import LLMRouterClient
from xnobrain.integrations.llm_router_support import LLMRouterAPIError, brain_model


class BrainModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_defaults_and_catalog(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "config.yaml"
            for name in ["auto", "cc/auto", "AUTO", "default", ""]:
                path.write_text(f"model: {{default: '{name}'}}")
                with self.assertRaises(LLMRouterAPIError):
                    brain_model(root, name)
            for name in ["cc/claude-sonnet-5-5", "cx/new"]:
                path.write_text(f"model: {{default: '{name}'}}")
                self.assertEqual(brain_model(root, "auto", "cc/auto"), name)
                self.assertEqual(brain_model(root, None, "cc/profile"), "cc/profile")
                self.assertEqual(brain_model(root, "cx/task", "cc/profile"), "cx/task")
            router = LLMRouterClient()
            router.root_profile = root
            router._request = AsyncMock(
                return_value={"data": [{"id": m} for m in ["auto", "cc/auto", "cx/new", "default"]]}
            )
            self.assertEqual([m["id"] for m in (await router.list_models())["data"]], ["cx/new"])
            self.assertEqual(await router.model_route_candidates("auto"), ["cx/new"])
