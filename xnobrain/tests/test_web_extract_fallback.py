"""Tests for safe public HTTP web_extract fallback on the ddgs web provider."""

from __future__ import annotations

import sys
import types
import unittest
from collections.abc import AsyncIterator
from unittest.mock import patch

from xnobrain.integrations import web_extract_fallback as module


class _FakeStreamResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        url: str = "https://example.test/page",
    ) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {"content-type": "text/html; charset=utf-8"}
        self.encoding = "utf-8"
        self.url = url

    async def __aenter__(self) -> _FakeStreamResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        if self._body:
            yield self._body


class _FakeAsyncClient:
    def __init__(self, handler, **_kwargs) -> None:
        self._handler = handler

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def stream(self, method: str, url: str, headers: dict[str, str] | None = None):
        return self._handler(method, url, headers)


class WebExtractFallbackTests(unittest.IsolatedAsyncioTestCase):
    def test_html_extractor_strips_scripts_styles_and_keeps_title_and_text(self) -> None:
        html = (
            "<html><head><title>Gia   nha   dat</title>"
            "<style>.x { color: red; }</style></head>"
            "<body><script>window.secret = 1;</script>"
            "<h1>Ha Noi</h1><p>Can ho chung cu <b>72 trieu/m2</b>.</p>"
            "</body></html>"
        )
        parsed = module._extract_document("https://example.test/", html, "text/html", 10_000)
        self.assertEqual(parsed["title"], "Gia nha dat")
        self.assertIn("Ha Noi", parsed["content"])
        self.assertIn("72 trieu/m2", parsed["content"])
        self.assertNotIn("window.secret", parsed["content"])
        self.assertNotIn("color: red", parsed["content"])

    async def test_fetch_public_url_handles_200_403_and_unsafe_redirect(self) -> None:
        async def always_safe(url: str) -> bool:
            return not url.startswith("http://127.0.0.1") and not url.startswith("http://10.")

        def handler(_method: str, url: str, _headers: dict[str, str] | None):
            if url == "https://public.test/ok":
                return _FakeStreamResponse(
                    status_code=200,
                    url=url,
                    body=b"<html><title>CafeLand</title><body><p>Bao cao Q4.</p></body></html>",
                )
            if url == "https://blocked.test/403":
                return _FakeStreamResponse(status_code=403, url=url, body=b"Forbidden")
            if url == "https://redir.test/start":
                return _FakeStreamResponse(
                    status_code=302,
                    url=url,
                    headers={"location": "http://127.0.0.1/secret"},
                )
            raise AssertionError(f"unexpected url: {url}")

        with patch.object(module, "_is_safe_url", side_effect=always_safe):
            ok = await module._fetch_public_url(
                "https://public.test/ok",
                client_factory=lambda **kw: _FakeAsyncClient(handler, **kw),
            )
            self.assertEqual(ok["title"], "CafeLand")
            self.assertIn("Bao cao Q4.", ok["content"])
            self.assertNotIn("error", ok)

            forbidden = await module._fetch_public_url(
                "https://blocked.test/403",
                client_factory=lambda **kw: _FakeAsyncClient(handler, **kw),
            )
            self.assertEqual(forbidden["error"], "HTTP 403")
            self.assertEqual(forbidden["content"], "")

            ssrf = await module._fetch_public_url(
                "https://redir.test/start",
                client_factory=lambda **kw: _FakeAsyncClient(handler, **kw),
            )
            self.assertIn("Blocked: redirect target", ssrf["error"])

    async def test_install_ddgs_extract_fallback_wraps_search_only_provider(self) -> None:
        class FakeBaseProvider:
            pass

        class FakeDDGSProvider(FakeBaseProvider):
            @property
            def name(self) -> str:
                return "ddgs"

            @property
            def display_name(self) -> str:
                return "DuckDuckGo (ddgs)"

            def is_available(self) -> bool:
                return True

            def supports_search(self) -> bool:
                return True

            def supports_extract(self) -> bool:
                return False

            def search(self, query: str, limit: int = 5) -> dict:
                return {"success": True, "query": query, "limit": limit}

            def get_setup_schema(self) -> dict:
                return {"name": "DuckDuckGo (ddgs)"}

        scoped_registry: dict[str, dict[str, FakeBaseProvider]] = {
            "/profile/agent-1": {"ddgs": FakeDDGSProvider()}
        }
        recorded_scopes: list[str | None] = []

        fake_provider_mod = types.ModuleType("agent.web_search_provider")
        fake_provider_mod.WebSearchProvider = FakeBaseProvider  # type: ignore[attr-defined]
        fake_registry_mod = types.ModuleType("agent.web_search_registry")

        def get_provider(name: str, *, scope: str | None = None):
            return scoped_registry.get(scope or "", {}).get(name)

        def register_provider(provider: FakeBaseProvider, *, scope: str | None = None):
            recorded_scopes.append(scope)
            scoped_registry.setdefault(scope or "", {})[provider.name] = provider  # type: ignore[attr-defined]

        fake_registry_mod.get_provider = get_provider  # type: ignore[attr-defined]
        fake_registry_mod.register_provider = register_provider  # type: ignore[attr-defined]
        fake_agent_pkg = types.ModuleType("agent")
        fake_agent_pkg.web_search_provider = fake_provider_mod  # type: ignore[attr-defined]
        fake_agent_pkg.web_search_registry = fake_registry_mod  # type: ignore[attr-defined]

        with patch.dict(
            sys.modules,
            {
                "agent": fake_agent_pkg,
                "agent.web_search_provider": fake_provider_mod,
                "agent.web_search_registry": fake_registry_mod,
            },
        ):
            installed = module.install_ddgs_extract_fallback(scope="/profile/agent-1")
            self.assertTrue(installed)
            self.assertFalse(module.install_ddgs_extract_fallback(scope="/profile/agent-1"))

        self.assertEqual(recorded_scopes, ["/profile/agent-1"])
        wrapped = scoped_registry["/profile/agent-1"]["ddgs"]
        self.assertIsInstance(wrapped, FakeBaseProvider)
        self.assertTrue(wrapped.supports_search())
        self.assertTrue(wrapped.supports_extract())
        self.assertTrue(wrapped.is_available())
        self.assertEqual(
            wrapped.search("gia bds", 3), {"success": True, "query": "gia bds", "limit": 3}
        )

    def test_failed_search_asks_the_other_engines(self) -> None:
        failed = {"success": False, "error": "No results found."}
        hits = [{"title": "FPT", "url": "https://fpt.com", "description": "", "position": 1}]
        with patch.object(module, "_run_clean_url_ddgs_fallback", return_value=hits):
            self.assertEqual(
                module._normalize_search_result("fpt", 5, failed),
                {"success": True, "data": {"web": hits}},
            )
        with patch.object(module, "_run_clean_url_ddgs_fallback", return_value=[]):
            self.assertEqual(module._normalize_search_result("fpt", 5, failed), failed)

    def test_normalize_search_result_filters_and_falls_back_on_relative_urls(self) -> None:
        valid_result = {
            "success": True,
            "data": {
                "web": [
                    {"title": "CafeLand", "url": "https://cafeland.vn/", "position": 1},
                    {"title": "Docs", "url": "http://example.com/report", "position": 2},
                ]
            },
        }
        with patch.object(module, "_run_clean_url_ddgs_fallback") as fallback_mock:
            self.assertEqual(
                module._normalize_search_result("cafeland", 2, valid_result),
                valid_result,
            )
            fallback_mock.assert_not_called()

        mixed_result = {
            "success": True,
            "data": {
                "web": [
                    {"title": "Redirect", "url": "/go/v1/abc", "position": 1},
                    {"title": "CafeLand", "url": "https://cafeland.vn/", "position": 2},
                    {"title": "Bad", "url": "javascript:alert(1)", "position": 3},
                    {"title": "News", "url": "https://nhadat.cafeland.vn/", "position": 4},
                ]
            },
        }
        with patch.object(module, "_run_clean_url_ddgs_fallback") as fallback_mock:
            normalized = module._normalize_search_result("cafeland", 4, mixed_result)
            fallback_mock.assert_not_called()
        self.assertEqual(
            normalized["data"]["web"],
            [
                {"title": "CafeLand", "url": "https://cafeland.vn/", "position": 1},
                {"title": "News", "url": "https://nhadat.cafeland.vn/", "position": 2},
            ],
        )

        relative_only_result = {
            "success": True,
            "data": {
                "web": [
                    {
                        "title": "CafeLand",
                        "url": "/go/v1/AbC",
                        "description": "Snippet",
                        "position": 1,
                    },
                    {"title": "Other", "url": "/go/v1/XyZ", "description": "Other", "position": 2},
                ]
            },
        }
        clean_hits = [
            {
                "title": "CafeLand",
                "url": "https://cafeland.vn/",
                "description": "Real",
                "position": 1,
            }
        ]
        with patch.object(
            module, "_run_clean_url_ddgs_fallback", return_value=clean_hits
        ) as fallback_mock:
            replaced = module._normalize_search_result("cafeland", 2, relative_only_result)
            fallback_mock.assert_called_once_with("cafeland", 2)
        self.assertEqual(replaced["data"]["web"], clean_hits)

        with patch.object(module, "_run_clean_url_ddgs_fallback", return_value=[]) as fallback_mock:
            kept = module._normalize_search_result("cafeland", 2, relative_only_result)
            fallback_mock.assert_called_once_with("cafeland", 2)
        self.assertEqual(kept, relative_only_result)

        class FakeBase:
            pass

        class FakeInner(FakeBase):
            name = "ddgs"
            display_name = "DuckDuckGo (ddgs)"

            def is_available(self) -> bool:
                return True

            def supports_search(self) -> bool:
                return True

            def supports_extract(self) -> bool:
                return False

            def search(self, query: str, limit: int = 5) -> dict:
                return relative_only_result

            def get_setup_schema(self) -> dict:
                return {}

        wrapped = module._build_wrapped_provider(FakeInner(), FakeBase)
        with patch.object(
            module, "_run_clean_url_ddgs_fallback", return_value=clean_hits
        ) as fallback_mock:
            wrapped_res = wrapped.search("cafeland", 2)
            fallback_mock.assert_called_once_with("cafeland", 2)
        self.assertEqual(wrapped_res["data"]["web"], clean_hits)


if __name__ == "__main__":
    unittest.main()
