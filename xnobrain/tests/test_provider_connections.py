"""Regression coverage for Control-owned provider administration."""

import unittest

from xnobrain.integrations.llm_router import LLMRouterClient
from xnobrain.routes.providers import ROUTES
from xnobrain.services import providers as providers_module
from xnobrain.services.helpers import MemoryCache
from xnobrain.services.providers import ProvidersServiceMixin


class _Router:
    def __init__(self):
        self.requests: list[tuple[str, str]] = []

    async def list_models(self):
        self.requests.append(("GET", "/models?kind=llm"))
        return {
            "data": [
                {"id": "auto", "provider": "xnobrain"},
                {"id": "openai/auto", "provider": "openai"},
                {
                    "id": "openai/gpt-5",
                    "provider": "openai",
                    "reasoning_levels": ["low", "high"],
                    "assignments": [
                        {
                            "id": "llma_org",
                            "owner_type": "organization",
                            "organization_id": "acme",
                        }
                    ],
                },
            ]
        }


class _Service(ProvidersServiceMixin):
    def __init__(self):
        self.router = _Router()
        self._cache = MemoryCache()


class ProviderCatalogTests(unittest.IsolatedAsyncioTestCase):
    def test_runtime_has_no_provider_management_routes(self):
        paths = {route.path for route in ROUTES}

        self.assertTrue(any(path.endswith("/providers") for path in paths))
        self.assertTrue(any(path.endswith("/providers/{provider_id}/models") for path in paths))
        self.assertFalse(any("connections" in path for path in paths))
        self.assertFalse(any(path.endswith("/connect") for path in paths))
        self.assertFalse(any(path.endswith("/disconnect") for path in paths))
        self.assertFalse(any(path.endswith("/test") for path in paths))

    async def test_catalog_uses_only_workload_scoped_models(self):
        service = _Service()

        providers = await service.providers()
        openai = next(item for item in providers if item["id"] == "openai")

        self.assertTrue(openai["connected"])
        self.assertEqual(openai["connection_mode"], "managed")
        self.assertEqual(openai["available_models"], ["openai/auto", "openai/gpt-5"])
        self.assertEqual(
            openai["model_assignments"]["openai/gpt-5"][0]["id"],
            "llma_org",
        )
        self.assertEqual(service.router.requests, [("GET", "/models?kind=llm")])
        self.assertTrue(
            next(item for item in providers if item["id"] == "openai-like")["requires_base_url"]
        )

    async def test_provider_list_includes_model_catalog_in_one_router_call(self):
        service = _Service()

        providers = await service.providers()
        openai = next(item for item in providers if item["id"] == "openai")

        self.assertEqual(
            openai["models"],
            (await service.provider_models("openai"))["models"],
        )
        self.assertEqual(
            [(m["id"], m["reasoning"], m["default_reasoning"]) for m in openai["models"]],
            [("openai/auto", [], "auto"), ("openai/gpt-5", ["low", "high"], "high")],
        )
        self.assertEqual(
            next(item for item in providers if item["id"] == "anthropic")["models"], []
        )
        # providers() made one catalog call; provider_models() above made the second.
        self.assertEqual(len(service.router.requests), 2)

    async def test_provider_list_cache_expires_so_assignments_refresh(self):
        service = _Service()

        await service.providers()
        await service.providers()
        self.assertEqual(len(service.router.requests), 1)

        hit, (stored_at, value) = service._cache.get("providers")
        self.assertTrue(hit)
        service._cache.store(
            "providers",
            (stored_at - providers_module.PROVIDERS_CACHE_SECONDS - 1, value),
            service._cache.version("providers"),
        )
        await service.providers()
        self.assertEqual(len(service.router.requests), 2)

    async def test_catalog_maps_xnorouter_owned_models_by_public_prefix(self):
        class Router(LLMRouterClient):
            async def _request(self, *_args, **_kwargs):
                return {"data": [{"id": "ocz/gpt-5.6-luna", "owned_by": "xnorouter"}]}

        catalog = await Router().list_models()

        self.assertEqual(catalog["data"][0]["provider"], "opencode")

    async def test_catalog_preserves_upstream_auto_without_injecting_another(self):
        class Router(LLMRouterClient):
            async def _request(self, *_args, **_kwargs):
                return {
                    "data": [
                        {"id": "cc/auto", "owned_by": "xnorouter", "reasoning_levels": ["low"]},
                        {"id": "cc/claude", "owned_by": "xnorouter"},
                    ]
                }

        catalog = await Router().list_models()
        self.assertEqual([item["id"] for item in catalog["data"]], ["cc/auto", "cc/claude"])
        self.assertEqual(catalog["default_model"], "cc/auto")

    async def test_router_supported_reasoning_levels_reach_provider_and_run_catalogs(self):
        class Router(LLMRouterClient):
            async def _request(self, *_args, **_kwargs):
                return {
                    "data": [
                        {
                            "id": "cx/gpt-6-sol",
                            "owned_by": "xnorouter",
                            "supported_reasoning_levels": [
                                {"effort": level, "description": "Provider effort"}
                                for level in ["low", "medium", "high", "xhigh", "max", "ultra"]
                            ],
                        }
                    ]
                }

        service = _Service()
        service.router = Router()
        catalog = await service.router.list_models()
        model = catalog["data"][0]
        result = await service.provider_model_reasoning(model["provider"], model["id"])
        self.assertEqual(result["reasoning"], ["low", "medium", "high", "xhigh", "max"])
        run_metadata = await service.router.reasoning_for_model(model["id"])
        self.assertEqual(run_metadata["reasoning"], result["reasoning"])

    def test_explicit_empty_effort_catalog_does_not_infer_levels(self):
        self.assertEqual(
            LLMRouterClient._model_reasoning_levels(
                {
                    "supported_reasoning_levels": [],
                    "supportsThinking": True,
                }
            ),
            [],
        )

    async def test_reasoning_catalog_remains_read_only(self):
        service = _Service()

        result = await service.provider_models("openai")

        self.assertEqual(result["models"][1]["id"], "openai/gpt-5")
        self.assertEqual(result["models"][1]["reasoning"], ["low", "high"])
        self.assertEqual(result["models"][1]["assignments"][0]["organization_id"], "acme")
        self.assertEqual(service.router.requests, [("GET", "/models?kind=llm")])


if __name__ == "__main__":
    unittest.main()
