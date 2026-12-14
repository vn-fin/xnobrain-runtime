"""Read-only model catalog behavior for the centralized LLM router."""

from __future__ import annotations

import time
from typing import Any

from ..integrations import LLMRouterAPIError
from ..integrations.provider_models import default_reasoning_level
from .base import ServiceError
from .constants import PROVIDER_DEFINITIONS, SUPPORTED_PROVIDERS

PROVIDERS_CACHE_SECONDS = 30


def _catalog_entry(item: dict[str, Any]) -> dict[str, Any]:
    """One selectable model with its supported reasoning efforts."""

    reasoning = [level for level in item.get("reasoning_levels", []) if level != "ultra"]
    return {
        "id": item["id"],
        "reasoning": reasoning,
        "default_reasoning": default_reasoning_level(reasoning),
        "assignments": list(item.get("assignments", [])),
    }


class ProvidersServiceMixin:
    """Expose only the workload-scoped model catalog.

    Connections and credentials are administered by Control. The runtime's
    API key is intentionally never sent to router management APIs.
    """

    async def providers(self) -> list[dict[str, Any]]:
        # The list carries each provider's model catalog, so it must follow
        # assignment changes: reuse a router-backed result for a short window
        # only, never for the life of the process.
        cache = self._cache
        hit, value = cache.get("providers")
        if hit and time.monotonic() - value[0] < PROVIDERS_CACHE_SECONDS:
            return value[1]
        async with cache.async_lock("providers"):
            hit, value = cache.get("providers")
            if hit and time.monotonic() - value[0] < PROVIDERS_CACHE_SECONDS:
                return value[1]
            version = cache.version("providers")
            providers, router_available = await self._load_providers()
            if router_available:
                cache.store("providers", (time.monotonic(), providers), version)
            return providers

    async def _load_providers(self) -> tuple[list[dict[str, Any]], bool]:
        try:
            models = (await self.router.list_models())["data"]
            router_available = True
        except LLMRouterAPIError:
            models = []
            router_available = False

        result: list[dict[str, Any]] = []
        for provider in SUPPORTED_PROVIDERS:
            definition = PROVIDER_DEFINITIONS.get(provider, {})
            available_models = [item["id"] for item in models if item.get("provider") == provider]
            model_assignments = {
                str(item["id"]): list(item.get("assignments", []))
                for item in models
                if item.get("provider") == provider and item.get("assignments")
            }
            result.append(
                {
                    "id": provider,
                    "display_name": definition.get("display_name", provider.title()),
                    "provider_type": provider,
                    "description": definition.get(
                        "description", "Managed by your XNOBrain organization."
                    ),
                    "connection_mode": "managed",
                    "base_url": "",
                    "requires_base_url": provider == "openai-like",
                    "connected": bool(available_models),
                    "status": (
                        "unavailable"
                        if not router_available
                        else "connected"
                        if available_models
                        else "disconnected"
                    ),
                    "last_test_status": "unknown",
                    "default_model": available_models[0] if available_models else "",
                    "connection_count": 0,
                    "available_models": available_models,
                    "model_assignments": model_assignments,
                    # Same entries as GET /providers/{id}/models, so one call
                    # returns every connected provider's selectable models.
                    "models": [
                        _catalog_entry(item) for item in models if item.get("provider") == provider
                    ],
                }
            )
        return result, router_available

    async def provider_models(self, provider: str) -> dict[str, Any]:
        self._provider(provider)
        items = [
            item
            for item in (await self.router.list_models())["data"]
            if item.get("provider") == provider
        ]
        return {
            "provider_id": provider,
            "default_model": str(items[0]["id"] if items else ""),
            "models": [_catalog_entry(item) for item in items],
        }

    async def provider_model_reasoning(self, provider: str, model: str) -> dict[str, Any]:
        catalog = await self.provider_models(provider)
        current = next(
            (item for item in catalog["models"] if item["id"] == model),
            None,
        )
        if current is None:
            raise ServiceError("provider model not found", status=404, code="not_found")
        return {
            "provider_id": provider,
            "model": model,
            "reasoning": current["reasoning"],
            "default_reasoning": current["default_reasoning"],
        }

    async def provider_runtime_health(self) -> dict[str, Any]:
        try:
            models = (await self.router.list_models())["data"]
        except LLMRouterAPIError as exc:
            raise ServiceError(
                "Centralized LLM router is unavailable",
                status=503,
                code="provider_runtime_unavailable",
            ) from exc
        return {
            "status": "ok",
            "available": True,
            "model_count": len(models),
        }

    @staticmethod
    def _provider(provider: str) -> str:
        if provider not in SUPPORTED_PROVIDERS:
            raise ServiceError("provider not found", status=404, code="not_found")
        return provider
