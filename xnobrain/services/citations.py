"""Verified source citation extraction, task-bundle digests, and HMAC test proofs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

import yaml

from ..defaults import BIG_BROTHER_AGENT_ID
from .base import ServiceError

MAX_REF_CHARS = 320
MAX_SOURCE_NAME_CHARS = 96
MAX_CITATIONS = 64
MAX_URLS_PER_SEARCH = 8
MAX_URLS_PER_MCP = 4

_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)\},;`\\]+")
_UNTRUSTED_OPEN_RE = re.compile(r"^\s*<untrusted_tool_result\b[^>]*>.*?(?:\n\s*\n)", re.DOTALL)
_UNTRUSTED_CLOSE_RE = re.compile(r"\s*</untrusted_tool_result>\s*$")

_INTERNAL_NON_DATA_TOOLS = frozenset(
    {
        "todo",
        "memory",
        "session_search",
        "skill_view",
        "skills_list",
        "team_run_workflow",
        "team_call_member",
        "delegate_task",
        "clarify",
        "send_message",
        "patch",
        "write_file",
        "create_file",
        "delete_file",
        "search_files",
        "find_by_name",
        "list_dir",
        "grep_search",
        "manage_skills",
        "manage_memory",
    }
)
_CODE_EXECUTION_TOOLS = frozenset({"execute_code", "terminal", "bash", "shell", "run_command"})
_INTERNAL_CONFIG_FILENAMES = frozenset(
    {
        "agents.md",
        "soul.md",
        "user.md",
        "memory.md",
        "scratchpad.md",
        "config.yaml",
        "skill.md",
    }
)
_IGNORED_URL_HOSTS = frozenset(
    {"localhost", "127.0.0.1", "0.0.0.0", "::1", "w3.org", "www.w3.org", "schema.org"}
)
_STATIC_ASSET_SUFFIXES = (
    ".css",
    ".js",
    ".mjs",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".webp",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
)


def resolve_proof_secret(explicit: str | None = None) -> bytes:
    """Require the configured HMAC key shared with Control."""
    candidate = (
        explicit if explicit is not None else os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
    ).strip()
    if not candidate:
        raise ServiceError(
            "Test proof signing is unavailable", status=503, code="test_proof_unavailable"
        )
    return candidate.encode("utf-8")


def _sha256_prefixed(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _parse_mcp_tool_name(tool_name: str) -> tuple[str, str] | None:
    """Split Hermes MCP tool names like ``mcp__server__tool`` into ``(server, tool)``."""
    raw = tool_name.strip()
    lower = raw.lower()
    if lower.startswith("mcp__"):
        rest = raw[5:]
        if "__" in rest:
            server, action = rest.split("__", 1)
            if server.strip() and action.strip():
                return server.strip(), action.strip()
        if rest.strip():
            return rest.strip(), rest.strip()
    if lower.startswith("mcp_"):
        rest = raw[4:]
        if "_" in rest:
            server, action = rest.split("_", 1)
            if server.strip() and action.strip():
                return server.strip(), action.strip()
        if rest.strip():
            return rest.strip(), rest.strip()
    return None


def classify_tool_citation(tool_name: str) -> tuple[str, str]:
    """Map an executed tool identifier into a normalized citation kind and label."""
    raw = tool_name.strip()
    normalized = raw.lower()
    if (
        normalized.startswith("xno_")
        or normalized.startswith("market_")
        or normalized == "xno-data"
    ):
        return "tool_query", "XNO Market Data API"
    if normalized in {
        "read_file",
        "file.read",
        "file_read",
        "read_workspace_file",
        "workspace_read",
    } or ("file" in normalized and "read" in normalized):
        return "file_read", "Workspace File"
    if (
        normalized.startswith("web")
        or normalized.startswith("http")
        or normalized.startswith("browser_")
        or normalized in {"search_web", "fetch_url"}
    ):
        return "web_fetch", "Web Source"
    mcp_parts = _parse_mcp_tool_name(raw)
    if mcp_parts is not None:
        server, _action = mcp_parts
        return "mcp_tool", f"MCP · {server}"[:MAX_SOURCE_NAME_CHARS]
    return "mcp_tool", (f"MCP · {raw}" if raw else "MCP Tool")[:MAX_SOURCE_NAME_CHARS]


def _parse_arguments(arguments: Any) -> Any:
    if isinstance(arguments, str):
        text = arguments.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return json.loads(text)
            except ValueError:
                return text
        return text
    return arguments


def _format_tool_ref(tool_name: str, arguments: Any) -> str:
    parsed = _parse_arguments(arguments)
    mcp_parts = _parse_mcp_tool_name(tool_name)
    display_name = mcp_parts[1] if mcp_parts is not None else tool_name
    if isinstance(parsed, Mapping) and parsed:
        parts = []
        for key in sorted(parsed):
            val = json.dumps(parsed[key], ensure_ascii=False)
            parts.append(f"{key}={val}")
        rendered = f"{display_name}({', '.join(parts)})"
    elif parsed:
        rendered = f"{display_name}({parsed})"
    else:
        rendered = f"{display_name}()"
    if len(rendered) > MAX_REF_CHARS:
        return rendered[: MAX_REF_CHARS - 3] + "..."
    return rendered


def _parse_tool_calls(raw: Any) -> list[Mapping[str, Any]]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except ValueError:
            return []
    if isinstance(raw, Mapping):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, Mapping)]
    return []


def _format_timestamp(raw: Any, fallback: str) -> str:
    if isinstance(raw, (int, float)) and raw > 0:
        try:
            return (
                datetime.fromtimestamp(float(raw), tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (OverflowError, OSError, ValueError):
            return fallback
    if isinstance(raw, str) and raw.strip():
        candidate = raw.strip()
        try:
            parsed = float(candidate)
            if parsed > 0:
                return (
                    datetime.fromtimestamp(parsed, tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
        except ValueError:
            return candidate
    return fallback


def _unwrap_tool_output(raw: Any) -> tuple[str, Any]:
    """Strip Hermes untrusted tool wrappers and parse embedded JSON when present."""
    if raw is None:
        return "", None
    if not isinstance(raw, str):
        return json.dumps(raw, ensure_ascii=False, sort_keys=True), raw
    text = raw
    cleaned = _UNTRUSTED_OPEN_RE.sub("", text, count=1)
    cleaned = _UNTRUSTED_CLOSE_RE.sub("", cleaned, count=1).strip()
    if not cleaned:
        return text, None
    parsed: Any = None
    if cleaned[0] in "{[":
        try:
            parsed = json.loads(cleaned)
        except ValueError:
            parsed = None
    else:
        brace = cleaned.find("{")
        bracket = cleaned.find("[")
        starts = [idx for idx in (brace, bracket) if idx != -1]
        if starts:
            snippet = cleaned[min(starts) :]
            try:
                parsed = json.loads(snippet)
            except ValueError:
                parsed = None
    return cleaned, parsed


def _is_public_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if not host or host in _IGNORED_URL_HOSTS:
        return False
    path_lower = (parsed.path or "").lower()
    if any(path_lower.endswith(suffix) for suffix in _STATIC_ASSET_SUFFIXES):
        return False
    return True


def _clean_url(raw: str) -> str:
    return raw.strip().rstrip(".,;:!?\"'")


def _extract_urls_from_text(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _URL_RE.findall(text):
        url = _clean_url(match)
        if url and url not in seen and _is_public_http_url(url):
            seen.add(url)
            found.append(url)
    return found


def _extract_structured_web_sources(value: Any, *, depth: int = 0) -> list[tuple[str, str, str]]:
    """Return ``(url, title, snippet)`` tuples from nested tool payloads."""
    if depth > 6 or value is None:
        return []
    out: list[tuple[str, str, str]] = []
    if isinstance(value, Mapping):
        raw_url = (
            value.get("url")
            or value.get("source_url")
            or value.get("document_url")
            or value.get("link")
            or value.get("href")
        )
        if isinstance(raw_url, str):
            url = _clean_url(raw_url)
            if _is_public_http_url(url):
                title = str(
                    value.get("title") or value.get("name") or value.get("source") or ""
                ).strip()
                snippet = str(
                    value.get("content") or value.get("description") or value.get("snippet") or ""
                ).strip()
                out.append((url, title, snippet))
        urls_field = value.get("urls")
        if isinstance(urls_field, list):
            for item in urls_field:
                if isinstance(item, str):
                    url = _clean_url(item)
                    if _is_public_http_url(url):
                        out.append((url, "", ""))
        for child in value.values():
            if isinstance(child, (Mapping, list)):
                out.extend(_extract_structured_web_sources(child, depth=depth + 1))
    elif isinstance(value, list):
        for item in value[:40]:
            if isinstance(item, (Mapping, list)):
                out.extend(_extract_structured_web_sources(item, depth=depth + 1))
    return out


def _web_source_label(url: str, title: str = "") -> str:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.") or "Web Source"
    clean_title = " ".join(title.split()).strip()
    if clean_title:
        if host in clean_title.lower():
            return clean_title[:MAX_SOURCE_NAME_CHARS]
        budget = MAX_SOURCE_NAME_CHARS - len(host) - 3
        if budget >= 12:
            short = clean_title[:budget].rstrip(" -|:")
            return f"{short} ({host})"
    return host[:MAX_SOURCE_NAME_CHARS]


def extract_citations_from_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    observed_at: str | None = None,
    output_text: str | None = None,
) -> list[dict[str, Any]]:
    """Extract normalized, deduplicated citations from recorded tool-call turns."""
    stamp = observed_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    output_lower = (output_text or "").lower()
    tool_outputs: dict[str, tuple[str, str, str]] = {}
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        if str(msg.get("role") or "").lower() == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip()
            tool_name = str(msg.get("tool_name") or msg.get("name") or "").strip()
            msg_stamp = _format_timestamp(msg.get("timestamp"), stamp)
            content = msg.get("content")
            serialized = (
                content
                if isinstance(content, str)
                else json.dumps(content, ensure_ascii=False, sort_keys=True)
            )
            if call_id:
                tool_outputs[call_id] = (serialized, tool_name, msg_stamp)

    seen: set[tuple[str, str]] = set()
    citations: list[dict[str, Any]] = []
    consumed_call_ids: set[str] = set()

    def push_citation(
        *,
        kind: str,
        source_name: str,
        ref: str,
        payload: str,
        entry_stamp: str,
    ) -> None:
        if len(citations) >= MAX_CITATIONS or not ref:
            return
        trimmed_ref = ref[: MAX_REF_CHARS - 3] + "..." if len(ref) > MAX_REF_CHARS else ref
        dedupe_key = (kind, trimmed_ref)
        if dedupe_key in seen:
            return
        seen.add(dedupe_key)
        citations.append(
            {
                "id": len(citations) + 1,
                "source_name": source_name[:MAX_SOURCE_NAME_CHARS] or "External Source",
                "kind": kind,
                "ref": trimmed_ref,
                "observed_at": entry_stamp,
                "digest": _sha256_prefixed(payload or trimmed_ref),
            }
        )

    def add_entry(name: str, arguments: Any, output: Any, entry_stamp: str) -> None:
        if len(citations) >= MAX_CITATIONS or not name:
            return
        normalized = name.strip().lower()
        if normalized in _INTERNAL_NON_DATA_TOOLS:
            return

        parsed_args = _parse_arguments(arguments)
        cleaned_text, parsed_output = _unwrap_tool_output(output)
        payload = cleaned_text or _format_tool_ref(name, arguments)

        if normalized in _CODE_EXECUTION_TOOLS:
            url_items: list[tuple[str, str, str]] = []
            url_items.extend(_extract_structured_web_sources(parsed_args))
            url_items.extend(_extract_structured_web_sources(parsed_output))
            for url in _extract_urls_from_text(
                f"{json.dumps(parsed_args, ensure_ascii=False) if not isinstance(parsed_args, str) else parsed_args}\n{cleaned_text}"
            ):
                url_items.append((url, "", ""))
            seen_urls: set[str] = set()
            for url, title, snippet in url_items:
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                push_citation(
                    kind="web_fetch",
                    source_name=_web_source_label(url, title),
                    ref=url,
                    payload=snippet or payload,
                    entry_stamp=entry_stamp,
                )
            return

        kind, source_name = classify_tool_citation(name)

        if kind == "file_read":
            path_val = ""
            if isinstance(parsed_args, Mapping):
                path_val = str(
                    parsed_args.get("path")
                    or parsed_args.get("file_path")
                    or parsed_args.get("target_file")
                    or ""
                ).strip()
            if path_val:
                basename = Path(path_val).name.lower()
                if basename in _INTERNAL_CONFIG_FILENAMES:
                    return
                push_citation(
                    kind="file_read",
                    source_name=Path(path_val).name or source_name,
                    ref=path_val,
                    payload=payload,
                    entry_stamp=entry_stamp,
                )
                return
            push_citation(
                kind="file_read",
                source_name=source_name,
                ref=_format_tool_ref(name, arguments),
                payload=payload,
                entry_stamp=entry_stamp,
            )
            return

        if kind == "web_fetch":
            web_sources: dict[str, tuple[str, str]] = {}
            for url, title, snippet in _extract_structured_web_sources(parsed_output):
                prev_title, prev_snippet = web_sources.get(url, ("", ""))
                web_sources[url] = (title or prev_title, snippet or prev_snippet)
            for url, title, snippet in _extract_structured_web_sources(parsed_args):
                if url not in web_sources:
                    web_sources[url] = (title, snippet)
            if not web_sources:
                for url in _extract_urls_from_text(
                    f"{arguments if isinstance(arguments, str) else json.dumps(parsed_args, ensure_ascii=False)}\n{cleaned_text}"
                ):
                    if url not in web_sources:
                        web_sources[url] = ("", "")
            if web_sources:
                ordered_urls = list(web_sources.items())
                if (
                    normalized in {"web_search", "search_web"}
                    and len(ordered_urls) > MAX_URLS_PER_SEARCH
                ):
                    if output_lower:
                        ordered_urls.sort(
                            key=lambda pair: (
                                0
                                if (
                                    pair[0].lower() in output_lower
                                    or (
                                        (urlparse(pair[0]).hostname or "")
                                        .lower()
                                        .removeprefix("www.")
                                        in output_lower
                                    )
                                )
                                else 1
                            )
                        )
                    ordered_urls = ordered_urls[:MAX_URLS_PER_SEARCH]
                for url, (title, snippet) in ordered_urls:
                    push_citation(
                        kind="web_fetch",
                        source_name=_web_source_label(url, title),
                        ref=url,
                        payload=snippet or payload,
                        entry_stamp=entry_stamp,
                    )
                return
            push_citation(
                kind="web_fetch",
                source_name="Web Search" if "search" in normalized else source_name,
                ref=_format_tool_ref(name, arguments),
                payload=payload,
                entry_stamp=entry_stamp,
            )
            return

        # MCP tools & XNO Market Data API queries
        push_citation(
            kind=kind,
            source_name=source_name,
            ref=_format_tool_ref(name, arguments),
            payload=payload,
            entry_stamp=entry_stamp,
        )
        # If an MCP/API tool returned upstream public source URLs, surface them too.
        mcp_urls = _extract_structured_web_sources(parsed_output)
        added_urls = 0
        for url, title, snippet in mcp_urls:
            if added_urls >= MAX_URLS_PER_MCP:
                break
            before_count = len(citations)
            push_citation(
                kind="web_fetch",
                source_name=_web_source_label(url, title),
                ref=url,
                payload=snippet or payload,
                entry_stamp=entry_stamp,
            )
            if len(citations) > before_count:
                added_urls += 1

    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        msg_stamp = _format_timestamp(msg.get("timestamp"), stamp)
        calls = _parse_tool_calls(msg.get("tool_calls"))
        if calls:
            for call in calls:
                fn = call.get("function")
                if isinstance(fn, Mapping):
                    name = str(fn.get("name") or "").strip()
                    arguments = fn.get("arguments")
                else:
                    name = str(call.get("name") or "").strip()
                    arguments = call.get("arguments")
                call_id = str(call.get("id") or call.get("call_id") or "").strip()
                output = call.get("output")
                if output is None:
                    output = call.get("result")
                entry_stamp = msg_stamp
                if call_id and call_id in tool_outputs:
                    consumed_call_ids.add(call_id)
                    out_text, _out_name, out_stamp = tool_outputs[call_id]
                    if output is None:
                        output = out_text
                    entry_stamp = out_stamp
                add_entry(name, arguments, output, entry_stamp)
        elif msg.get("name") and ("arguments" in msg or "output" in msg or "result" in msg):
            add_entry(
                str(msg.get("name") or "").strip(),
                msg.get("arguments"),
                msg.get("output") if "output" in msg else msg.get("result"),
                msg_stamp,
            )

    # Fallback: capture any orphan `role == "tool"` messages whose assistant turn was compacted.
    for call_id, (out_text, tool_name, out_stamp) in tool_outputs.items():
        if call_id in consumed_call_ids or not tool_name:
            continue
        add_entry(tool_name, None, out_text, out_stamp)

    return citations


def canonical_citations_digest(citations: Sequence[Mapping[str, Any]]) -> str:
    """Compute a language-neutral SHA-256 over canonical citation tuples."""
    buf = "".join(
        (
            f"{int(item.get('id') or 0)}\x00"
            f"{item.get('kind', '')}\x00"
            f"{item.get('source_name', '')}\x00"
            f"{item.get('ref', '')}\x00"
            f"{item.get('observed_at', '')}\x00"
            f"{item.get('digest', '')}\n"
        )
        for item in citations
    )
    return _sha256_prefixed(buf)


def team_bundled_agent_ids(team: Mapping[str, Any]) -> list[str]:
    """Return non-coordinator custom agent IDs attached to a team, preserving order."""
    ordered: list[str] = []
    seen: set[str] = set()
    candidates = [
        team.get("orchestrator_id"),
        *(
            member.get("agent_id")
            for member in team.get("members", []) or []
            if isinstance(member, Mapping) and member.get("enabled", True)
        ),
        *(
            step.get("agent_id")
            for step in team.get("workflow", []) or []
            if isinstance(step, Mapping)
        ),
        team.get("synthesis_agent_id"),
    ]
    for raw in candidates:
        agent_id = str(raw or "").strip()
        if not agent_id or agent_id == BIG_BROTHER_AGENT_ID or agent_id in seen:
            continue
        seen.add(agent_id)
        ordered.append(agent_id)
    return ordered


def canonical_team_bundle_payload(team: Mapping[str, Any]) -> dict[str, Any]:
    """Strip workspace-local grouping/timestamps from a team for portable hashing/export."""
    excluded = {
        "folder_id",
        "created_at",
        "updated_at",
        "revision",
        "source_revision",
        "bundled_agents",
    }
    return {str(k): v for k, v in team.items() if k not in excluded and v is not None}


def sanitize_organization_config_bytes(path: Path, portability: Any = None) -> bytes:
    """Serialize an organization-safe config.yaml without provider or MCP authority."""
    if portability is not None and callable(getattr(portability, "_sanitized_config", None)):
        payload = portability._sanitized_config(path)
        config = yaml.safe_load(payload) or {}
    else:
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            config = {}
    if not isinstance(config, dict):
        return yaml.safe_dump({}, sort_keys=False, allow_unicode=True).encode("utf-8")
    for key in (
        "mcp_servers",
        "providers",
        "fallback_providers",
        "tool_permissions",
        "permissions",
        "approved_tools",
    ):
        config.pop(key, None)
    if isinstance(config.get("cron"), dict):
        config["cron"]["enabled"] = False
    if isinstance(config.get("mcp"), dict):
        config["mcp"]["enabled"] = False
    model = config.get("model")
    if isinstance(model, dict):
        for key in ("assignment_id", "base_url", "api_key"):
            model.pop(key, None)
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")


def compute_task_bundle_digest(
    team: Mapping[str, Any],
    *,
    portability: Any = None,
    repository: Any = None,
) -> str:
    """Compute a deterministic SHA-256 over clean team config and attached clean agent profiles."""
    from .portability import PortabilityService

    repo = repository if repository is not None else getattr(portability, "repository", None)
    digest = hashlib.sha256()
    team_json = json.dumps(
        canonical_team_bundle_payload(team),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest.update(b"team\x00" + team_json + b"\n")

    for agent_id in sorted(team_bundled_agent_ids(team)):
        digest.update(f"agent\x00{agent_id}\n".encode("utf-8"))
        if repo is None or not callable(getattr(repo, "profile_path", None)):
            continue
        profile = repo.profile_path(agent_id)
        if not profile.is_dir() or profile.is_symlink():
            continue
        files = sorted(
            (item for item in profile.rglob("*") if item.is_file() and not item.is_symlink()),
            key=lambda p: p.relative_to(profile).as_posix(),
        )
        for item in files:
            relative = item.relative_to(profile)
            if PortabilityService._shareable_excluded(
                relative
            ) or PortabilityService._organization_excluded(relative):
                continue
            data = (
                sanitize_organization_config_bytes(item, portability)
                if relative.as_posix() == "config.yaml"
                else item.read_bytes()
            )
            digest.update(relative.as_posix().encode("utf-8") + b"\x00")
            digest.update(hashlib.sha256(data).digest())
    return "sha256:" + digest.hexdigest()


def _proof_payload(
    *,
    team_id: str,
    prompt: str,
    output_markdown: str,
    citations: Sequence[Mapping[str, Any]],
    bundle_digest: str,
) -> bytes:
    payload = {
        "bundle_digest": bundle_digest,
        "citations_count": len(citations),
        "citations_digest": canonical_citations_digest(citations),
        "output_sha256": _sha256_prefixed(output_markdown),
        "prompt_sha256": _sha256_prefixed(prompt),
        "team_id": team_id,
        "v": 1,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def sign_test_proof(
    *,
    team_id: str,
    prompt: str,
    output_markdown: str,
    citations: Sequence[Mapping[str, Any]],
    bundle_digest: str,
    secret: str | None = None,
) -> str:
    """Produce v1.<base64url_payload>.<hmac_sha256_hex> tamper-evident test proof."""
    raw_payload = _proof_payload(
        team_id=team_id,
        prompt=prompt,
        output_markdown=output_markdown,
        citations=citations,
        bundle_digest=bundle_digest,
    )
    b64 = base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")
    sig = hmac.new(resolve_proof_secret(secret), raw_payload, hashlib.sha256).hexdigest()
    return f"v1.{b64}.{sig}"


def verify_test_proof(
    *,
    proof: str,
    team_id: str,
    prompt: str,
    output_markdown: str,
    citations: Sequence[Mapping[str, Any]],
    bundle_digest: str,
    secret: str | None = None,
) -> bool:
    """Verify HMAC signature and payload match against exact test run fields."""
    parts = proof.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    expected = sign_test_proof(
        team_id=team_id,
        prompt=prompt,
        output_markdown=output_markdown,
        citations=citations,
        bundle_digest=bundle_digest,
        secret=secret,
    )
    return hmac.compare_digest(proof, expected)
