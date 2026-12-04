"""Verified source citation extraction, task-bundle digests, and HMAC test proofs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from ..defaults import BIG_BROTHER_AGENT_ID

LOCAL_DEV_PROOF_SECRET = "xnobrain-local-dev-test-proof"
MAX_REF_CHARS = 240
MAX_CITATIONS = 64


def resolve_proof_secret(explicit: str | None = None) -> bytes:
    """Resolve the HMAC key shared with Control (falling back in local dev only)."""
    candidate = (
        explicit if explicit is not None else os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "")
    ).strip()
    if not candidate:
        candidate = LOCAL_DEV_PROOF_SECRET
    return candidate.encode("utf-8")


def _sha256_prefixed(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def classify_tool_citation(tool_name: str) -> tuple[str, str]:
    """Map an executed tool identifier into a normalized citation kind and label."""
    normalized = tool_name.strip().lower()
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
        "list_dir",
        "grep_search",
        "find_by_name",
    } or ("file" in normalized and "read" in normalized):
        return "file_read", "Workspace File"
    if (
        normalized.startswith("web")
        or normalized.startswith("http")
        or normalized in {"search_web", "fetch_url"}
    ):
        return "web_fetch", "Web Source"
    return "mcp_tool", tool_name.strip() or "MCP Tool"


def _format_tool_ref(tool_name: str, arguments: Any) -> str:
    parsed = arguments
    if isinstance(arguments, str):
        text = arguments.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = text
        else:
            parsed = text
    if isinstance(parsed, Mapping) and parsed:
        parts = []
        for key in sorted(parsed):
            val = json.dumps(parsed[key], ensure_ascii=False)
            parts.append(f"{key}={val}")
        rendered = f"{tool_name}({', '.join(parts)})"
    elif parsed:
        rendered = f"{tool_name}({parsed})"
    else:
        rendered = f"{tool_name}()"
    if len(rendered) > MAX_REF_CHARS:
        return rendered[: MAX_REF_CHARS - 3] + "..."
    return rendered


def extract_citations_from_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    observed_at: str | None = None,
) -> list[dict[str, Any]]:
    """Extract normalized, deduplicated citations from recorded tool-call turns."""
    stamp = observed_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    tool_outputs: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        if str(msg.get("role") or "").lower() == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip()
            if call_id:
                content = msg.get("content")
                tool_outputs[call_id] = (
                    content
                    if isinstance(content, str)
                    else json.dumps(content, ensure_ascii=False, sort_keys=True)
                )

    seen: set[tuple[str, str, str]] = set()
    citations: list[dict[str, Any]] = []

    def add_entry(name: str, arguments: Any, output: Any) -> None:
        if len(citations) >= MAX_CITATIONS or not name:
            return
        kind, source_name = classify_tool_citation(name)
        ref = _format_tool_ref(name, arguments)
        if output is None:
            payload = ref
        elif isinstance(output, str):
            payload = output
        else:
            payload = json.dumps(output, ensure_ascii=False, sort_keys=True)
        digest = _sha256_prefixed(payload)
        key = (kind, ref, digest)
        if key in seen:
            return
        seen.add(key)
        citations.append(
            {
                "id": len(citations) + 1,
                "source_name": source_name,
                "kind": kind,
                "ref": ref,
                "observed_at": stamp,
                "digest": digest,
            }
        )

    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        calls = msg.get("tool_calls")
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, Mapping):
                    continue
                fn = call.get("function")
                if isinstance(fn, Mapping):
                    name = str(fn.get("name") or "").strip()
                    arguments = fn.get("arguments")
                else:
                    name = str(call.get("name") or "").strip()
                    arguments = call.get("arguments")
                call_id = str(call.get("id") or "").strip()
                output = call.get("output")
                if output is None:
                    output = call.get("result")
                if output is None and call_id and call_id in tool_outputs:
                    output = tool_outputs[call_id]
                add_entry(name, arguments, output)
        elif msg.get("name") and ("arguments" in msg or "output" in msg or "result" in msg):
            add_entry(
                str(msg.get("name") or "").strip(),
                msg.get("arguments"),
                msg.get("output") if "output" in msg else msg.get("result"),
            )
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
    return {
        str(k): v
        for k, v in team.items()
        if k not in excluded and v is not None
    }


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
