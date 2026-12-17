"""Safe public HTTP extraction fallback when using the zero-config ``ddgs`` search backend.

Hermes prioritizes configured/paid web backends (Tavily, Exa, Parallel, Firecrawl,
SearXNG, Brave) ahead of ``ddgs``. When none of those keys are configured, the bundled
``web-ddgs`` plugin provides ``web_search`` but marks ``supports_extract() == False``.
This module wraps the registered ``ddgs`` provider so ``web_extract`` can fetch
public HTML/text URLs safely while enforcing SSRF checks and reporting honest HTTP errors
(including 403/anti-bot blocks) without bypassing protections.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_DEFAULT_MAX_CHARS = 200_000
_DEFAULT_TIMEOUT_SECONDS = 15.0
_MAX_REDIRECTS = 3
# Tried one at a time: a blocked engine must not cost the answer of a working one.
_CLEAN_URL_DDGS_BACKENDS = "yahoo,bing,google,yandex"
_CLEAN_URL_FALLBACK_TIMEOUT_SECONDS = 35.0
_CLEAN_DDGS_WORKER_SCRIPT = """
import json
import sys
from urllib.parse import urlparse
from ddgs import DDGS

payload = json.load(sys.stdin)
query = str(payload.get("query") or "")
limit = max(1, int(payload.get("limit") or 5))
backends = str(payload.get("backends") or "google,bing,yandex")
results = []
for backend in backends.split(","):
    try:
        with DDGS(timeout=4) as client:
            hits = list(client.text(query, max_results=limit, backend=backend))
    except Exception:
        continue
    for hit in hits:
        url = str(hit.get("href") or hit.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            continue
        results.append(
            {
                "title": str(hit.get("title", "")),
                "url": url,
                "description": str(hit.get("body", "")),
                "position": len(results) + 1,
            }
        )
        if len(results) >= limit:
            break
    if results:
        break
print(json.dumps(results))
""".strip()
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe", "template"})
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)


class _HTMLTextExtractor(HTMLParser):
    """Extract readable page title and body text while skipping active/style tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0:
            if lower == "title":
                self._in_title = True
            if lower in _BLOCK_TAGS:
                self._text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth == 0:
            if lower == "title":
                self._in_title = False
            if lower in _BLOCK_TAGS:
                self._text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        self._text_parts.append(data)

    @property
    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._title_parts)).strip()

    @property
    def text(self) -> str:
        joined = "".join(self._text_parts)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in joined.splitlines()]
        collapsed = "\n".join(line for line in lines if line)
        return re.sub(r"\n{3,}", "\n\n", collapsed).strip()


async def _is_safe_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False
    try:
        from tools.web_tools import async_is_safe_url
    except ImportError:
        host = (parsed.hostname or "").lower()
        return host not in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
    return bool(await async_is_safe_url(url))


async def _read_bounded_text(response: httpx.Response, limit: int = _MAX_RESPONSE_BYTES) -> str:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        remaining = limit - total
        if remaining <= 0:
            break
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            break
        chunks.append(chunk)
        total += len(chunk)
    raw = b"".join(chunks)
    encoding = response.encoding or "utf-8"
    return raw.decode(encoding, errors="replace")


def _extract_document(url: str, body: str, content_type: str, max_chars: int) -> dict[str, Any]:
    lower_type = content_type.lower()
    if not lower_type or "html" in lower_type or "xhtml" in lower_type:
        parser = _HTMLTextExtractor()
        parser.feed(body)
        parser.close()
        title = parser.title
        text = parser.text
    else:
        title = ""
        text = body.strip()
    if len(text) > max_chars:
        text = text[:max_chars]
    return {
        "url": url,
        "title": title,
        "content": text,
        "raw_content": text,
    }


async def _fetch_public_url(
    url: str,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    max_redirects: int = _MAX_REDIRECTS,
    max_chars: int = _DEFAULT_MAX_CHARS,
    client_factory: Any = httpx.AsyncClient,
) -> dict[str, Any]:
    """Fetch a single public HTTP(S) URL safely without bypassing anti-bot protections."""
    target = str(url or "").strip()
    if not target:
        return {"url": "", "title": "", "content": "", "raw_content": "", "error": "Empty URL"}

    headers = {
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "vi,en-US;q=0.9,en;q=0.8",
        "User-Agent": "XNOBrainRuntime/1.0 (+https://xnobrain.io)",
    }

    try:
        async with client_factory(timeout=timeout, follow_redirects=False) as client:
            current_url = target
            for _ in range(max_redirects + 1):
                if not await _is_safe_url(current_url):
                    return {
                        "url": target,
                        "title": "",
                        "content": "",
                        "raw_content": "",
                        "error": "Blocked: URL targets a private or internal address",
                    }
                async with client.stream("GET", current_url, headers=headers) as response:
                    status = response.status_code
                    if status in _REDIRECT_STATUSES:
                        location = response.headers.get("location", "").strip()
                        if not location:
                            return {
                                "url": target,
                                "title": "",
                                "content": "",
                                "raw_content": "",
                                "error": f"HTTP {status}",
                            }
                        current_url = urljoin(current_url, location)
                        if not await _is_safe_url(current_url):
                            return {
                                "url": target,
                                "title": "",
                                "content": "",
                                "raw_content": "",
                                "error": "Blocked: redirect target is a private or internal address",
                            }
                        continue

                    if status >= 400:
                        return {
                            "url": current_url,
                            "title": "",
                            "content": "",
                            "raw_content": "",
                            "error": f"HTTP {status}",
                        }

                    body = await _read_bounded_text(response)
                    content_type = response.headers.get("content-type", "")
                    return _extract_document(
                        str(response.url or current_url),
                        body,
                        content_type,
                        max_chars,
                    )

            return {
                "url": target,
                "title": "",
                "content": "",
                "raw_content": "",
                "error": "Too many redirects",
            }
    except (httpx.HTTPError, OSError) as exc:
        return {
            "url": target,
            "title": "",
            "content": "",
            "raw_content": "",
            "error": f"Request failed: {type(exc).__name__}",
        }


def _is_http_url(url: Any) -> bool:
    """Return True when ``url`` is an absolute HTTP(S) URL with a network host."""
    raw = str(url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _run_clean_url_ddgs_fallback(query: str, limit: int) -> list[dict[str, Any]]:
    """Run ``ddgs`` in a bounded subprocess excluding engines that emit relative URLs."""
    try:
        safe_limit = max(1, int(limit))
    except (TypeError, ValueError):
        safe_limit = 5
    payload = json.dumps(
        {
            "query": query,
            "limit": safe_limit,
            "backends": _CLEAN_URL_DDGS_BACKENDS,
        }
    )
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _CLEAN_DDGS_WORKER_SCRIPT],
            input=payload,
            capture_output=True,
            text=True,
            timeout=_CLEAN_URL_FALLBACK_TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.SubprocessError, OSError, ValueError):
        return []

    if completed.returncode != 0 or not completed.stdout.strip():
        return []

    try:
        decoded = json.loads(completed.stdout)
    except ValueError:
        return []

    if not isinstance(decoded, list):
        return []

    cleaned: list[dict[str, Any]] = []
    for item in decoded:
        if not isinstance(item, dict) or not _is_http_url(item.get("url")):
            continue
        entry = dict(item)
        entry["url"] = str(entry["url"]).strip()
        entry["position"] = len(cleaned) + 1
        cleaned.append(entry)
    return cleaned


def _normalize_search_result(
    query: str,
    limit: int,
    result: dict[str, Any],
) -> dict[str, Any]:
    """Ensure ``ddgs`` search results contain extractable absolute HTTP(S) URLs."""
    if not result.get("success"):
        # One engine refusing this server (or having no hit) must not leave the
        # agent without web search: ask the other engines before giving up.
        fallback_hits = _run_clean_url_ddgs_fallback(query, limit)
        if fallback_hits:
            return {"success": True, "data": {"web": fallback_hits}}
        return result
    data = result.get("data")
    if not isinstance(data, dict):
        return result
    web_hits = data.get("web")
    if not isinstance(web_hits, list) or not web_hits:
        return result

    valid_hits: list[dict[str, Any]] = []
    for item in web_hits:
        if not isinstance(item, dict) or not _is_http_url(item.get("url")):
            continue
        entry = dict(item)
        entry["url"] = str(entry["url"]).strip()
        valid_hits.append(entry)

    if len(valid_hits) == len(web_hits):
        return result

    if valid_hits:
        for index, item in enumerate(valid_hits, start=1):
            item["position"] = index
        return {**result, "data": {**data, "web": valid_hits}}

    fallback_hits = _run_clean_url_ddgs_fallback(query, limit)
    if fallback_hits:
        return {**result, "data": {**data, "web": fallback_hits}}
    return result


def _build_wrapped_provider(inner: Any, base_class: type) -> Any:
    """Create a WebSearchProvider wrapper adding safe HTTP extraction to ``inner``."""

    class _DDGSWithHTTPExtractProvider(base_class):  # type: ignore[valid-type, misc]
        _xno_http_extract_wrapper = True

        def __init__(self, wrapped: Any) -> None:
            self._inner = wrapped

        @property
        def name(self) -> str:
            return str(self._inner.name)

        @property
        def display_name(self) -> str:
            return str(self._inner.display_name)

        def is_available(self) -> bool:
            return bool(self._inner.is_available())

        def supports_search(self) -> bool:
            return bool(self._inner.supports_search())

        def supports_extract(self) -> bool:
            return True

        def search(self, query: str, limit: int = 5) -> dict[str, Any]:
            return _normalize_search_result(query, limit, dict(self._inner.search(query, limit)))

        async def extract(self, urls: Iterable[str], **kwargs: Any) -> list[dict[str, Any]]:
            raw_limit = kwargs.get("max_chars") or _DEFAULT_MAX_CHARS
            try:
                max_chars = max(2000, min(int(raw_limit), 500_000))
            except (TypeError, ValueError):
                max_chars = _DEFAULT_MAX_CHARS
            targets = [str(item) for item in urls]
            return list(
                await asyncio.gather(
                    *(_fetch_public_url(target, max_chars=max_chars) for target in targets)
                )
            )

        def get_setup_schema(self) -> dict[str, Any]:
            return dict(self._inner.get_setup_schema())

    return _DDGSWithHTTPExtractProvider(inner)


def install_ddgs_extract_fallback(*, scope: str | None = None) -> bool:
    """Attach safe HTTP extraction to Hermes's ``ddgs`` provider when search-only."""
    try:
        from agent.web_search_provider import WebSearchProvider
        from agent.web_search_registry import get_provider, register_provider
    except ImportError:
        return False

    resolved_scope = scope
    if resolved_scope is None:
        try:
            from hermes_constants import hermes_home_key

            resolved_scope = hermes_home_key()
        except ImportError:
            resolved_scope = None

    try:
        existing = get_provider("ddgs", scope=resolved_scope)
    except TypeError:
        existing = get_provider("ddgs")
    if existing is None:
        return False
    if getattr(existing, "_xno_http_extract_wrapper", False) or existing.supports_extract():
        return False

    wrapped = _build_wrapped_provider(existing, WebSearchProvider)
    try:
        register_provider(wrapped, scope=resolved_scope)
    except TypeError:
        register_provider(wrapped)
    logger.debug(
        "Installed safe HTTP web_extract fallback on ddgs web provider (scope=%s)",
        resolved_scope,
    )
    return True
