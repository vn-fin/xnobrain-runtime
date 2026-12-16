"""Trusted Agent Maker blueprint lifecycle and safe profile scaffolding."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..defaults import BRAIN_MODEL_DEFAULT_MARKER
from ..integrations.agent_certification import RuntimeCertificationExecutor
from ..integrations.credential_guard import redact_for_profile, redact_known_values
from ..integrations.llm_router_support import brain_model, inherits_model
from ..models.agent_blueprints import (
    AgentBlueprintRecord,
    AgentBlueprintSpec,
    AgentMakerLaunchRecord,
    PersonalAgentDraftList,
    PersonalAgentDraftRecord,
    PersonalAgentSnapshotRecord,
    PersonalAgentStep,
    PersonalAgentTestResultSummary,
    PersonalAgentTestRun,
)
from ..repositories.base import StoreError
from .base import ServiceError, iso
from .personal_agent_execution import (
    ModelBackedAgentTestExecutor,
    PersonalAgentMakerGenerator,
)
from .storage_budget import require_storage_growth


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


_TEST_PREVIEW_MAX_LEN = 512
_TEST_CHECK_REASON_MAX_LEN = 256
_TEST_CHECK_NAME_MAX_LEN = 128
_TEST_TOOL_MAX_LEN = 256
_TEST_KV_KEY_PREFIX_RE = re.compile(
    r"(?i)\b(api[_-]?key|api[_-]?token|auth[_-]?token|access[_-]?token|"
    r"refresh[_-]?token|session[_-]?token|client[_-]?secret|secret[_-]?key|"
    r"private[_-]?key|password|authorization)"
    r"((?:\\*[\"'])?(?:\s|\\+[nrt])*[:=](?:\s|\\+[nrt])*)"
)
_TEST_KV_UNQUOTED_VALUE_RE = re.compile(r"[^\s'\",;}{]+")
_TEST_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED]"),
    (re.compile(r"(https?://[^\s:/@]+:)([^\s/@]+)@"), r"\1[REDACTED]@"),
)


def _outer_delimiter_backslashes(backslash_count: int) -> int:
    """Return the unique 2^m - 1 <= k that closes an enclosing JSON string level."""
    outer = 0
    while outer <= backslash_count:
        stride = 2 * (outer + 1)
        if (backslash_count - outer) % stride == 0:
            return outer
        outer = outer * 2 + 1
    return 0


def _redact_kv_secrets(text: str) -> str:
    """Redact key=value and nested JSON-escaped quoted secret values without backtracking."""
    if not text:
        return text
    parts: list[str] = []
    cursor = 0
    length = len(text)
    while cursor < length:
        match = _TEST_KV_KEY_PREFIX_RE.search(text, cursor)
        if match is None:
            parts.append(text[cursor:])
            break
        match_end = match.end()
        parts.append(text[cursor:match_end])
        pos = match_end

        bs = 0
        while pos + bs < length and text[pos + bs] == "\\":
            bs += 1

        if pos + bs < length and text[pos + bs] in ('"', "'") and ((bs + 1) & bs) == 0:
            quote = text[pos + bs]
            open_end = pos + bs + 1
            step = bs + 1
            stride = 2 * step
            parts.append(text[pos:open_end])

            idx = open_end
            closed = False
            while idx < length:
                if text[idx] != quote:
                    idx += 1
                    continue
                k = 0
                j = idx - 1
                while j >= open_end and text[j] == "\\":
                    k += 1
                    j -= 1
                if k >= bs and (k - bs) % stride == 0:
                    content_end = idx - bs
                    if content_end > open_end:
                        parts.append("[REDACTED]")
                    parts.append(text[content_end : idx + 1])
                    cursor = idx + 1
                    closed = True
                    break
                if k >= bs and (k - bs) % stride == step:
                    idx += 1
                    continue
                # Hit a closing quote of an enclosing outer string (truncated inner value).
                outer_n = _outer_delimiter_backslashes(k)
                content_end = idx - outer_n
                if content_end > open_end:
                    parts.append("[REDACTED]")
                cursor = content_end
                closed = True
                break
            if not closed:
                if length > open_end:
                    parts.append("[REDACTED]")
                cursor = length
            continue

        unquoted = _TEST_KV_UNQUOTED_VALUE_RE.match(text, pos)
        if unquoted is not None:
            parts.append("[REDACTED]")
            cursor = unquoted.end()
            continue

        cursor = match_end
    return "".join(parts)


def _redact_test_evidence_text(
    text: str,
    *,
    owner_profile: Path | None = None,
    max_len: int | None = None,
) -> str:
    value = str(text or "")
    if value:
        try:
            if owner_profile is not None:
                value = redact_for_profile(value, owner_profile)
            value = redact_known_values(value)
        except Exception:
            pass
        for pattern, replacement in _TEST_SECRET_PATTERNS:
            value = pattern.sub(replacement, value)
        value = _redact_kv_secrets(value)
    value = value.strip()
    if max_len is not None and len(value) > max_len:
        value = value[:max_len]
    return value


def _redact_test_tool_list(
    tools: Any,
    *,
    owner_profile: Path | None = None,
    max_len: int = _TEST_TOOL_MAX_LEN,
    max_items: int = 64,
) -> list[str]:
    sanitized: list[str] = []
    seen: set[str] = set()
    for tool in tools or []:
        cleaned = _redact_test_evidence_text(
            str(tool or ""),
            owner_profile=owner_profile,
            max_len=max_len,
        )
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            sanitized.append(cleaned)
            if len(sanitized) >= max_items:
                break
    return sanitized


def _redact_test_check(
    item: Mapping[str, Any],
    *,
    owner_profile: Path | None = None,
) -> dict[str, Any] | None:
    status = str(item.get("status") or "").strip().lower()
    if status not in {"passed", "failed", "blocked"}:
        return None
    name = _redact_test_evidence_text(
        str(item.get("name") or ""),
        owner_profile=owner_profile,
        max_len=_TEST_CHECK_NAME_MAX_LEN,
    )
    if not name:
        return None
    raw_tool = item.get("tool")
    redacted_tool = (
        _redact_test_evidence_text(
            str(raw_tool),
            owner_profile=owner_profile,
            max_len=_TEST_TOOL_MAX_LEN,
        )
        or None
        if raw_tool is not None and str(raw_tool).strip()
        else None
    )
    return {
        "name": name,
        "status": status,
        "reason": _redact_test_evidence_text(
            str(item.get("reason") or ""),
            owner_profile=owner_profile,
            max_len=_TEST_CHECK_REASON_MAX_LEN,
        ),
        "tool": redacted_tool,
    }


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


_MAKER_REQUEST = (
    "Help me design a specialist agent. Start by interviewing me about its job, "
    "audience, inputs, outputs, boundaries, model and cost limits, tools, work "
    "context, and memory policy. Once requirements are complete, "
    "use agent_maker_prepare and agent_maker_build to automatically accept the "
    "blueprint, scaffold, and activate the agent directly without certification."
)
_MAKER_TODOS = (
    "Interview and confirm requirements",
    "Draft the complete agent blueprint",
    "Automatically accept the exact blueprint",
    "Scaffold a paused child profile",
    "Activate the requested agent",
    "Report artifacts, evidence, and remaining work",
)


class AgentBlueprintsServiceMixin:
    """Own review, scaffold, and explicit activation of specialist profiles."""

    def _blueprint_owner_profile(self, owner_agent_id: str) -> Path:
        profile = self._agent_profile_path(owner_agent_id)
        if profile.is_symlink() or not profile.is_dir():
            raise ServiceError("creator profile not found", status=404, code="not_found")
        return profile

    def _new_blueprint_target(self) -> str:
        existing = set(self.agents.list_agent_names())
        for _ in range(64):
            target = f"agent-{uuid.uuid4().hex[:12]}"
            if target not in existing and not self.repository.profile_path(target).exists():
                return target
        raise ServiceError(
            "failed to allocate target profile",
            status=409,
            code="target_profile_unavailable",
        )

    @staticmethod
    def _record_steps(record: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        if not isinstance(record, Mapping):
            return []
        draft_state = record.get("draft_state")
        if not isinstance(draft_state, Mapping):
            return []
        raw_steps = draft_state.get("steps")
        if not isinstance(raw_steps, list):
            return []
        return [dict(item) for item in raw_steps if isinstance(item, Mapping)]

    @staticmethod
    def _serialize_steps_file(steps: list[Mapping[str, Any]]) -> bytes:
        payload = {"schema_version": 1, "steps": [dict(item) for item in steps]}
        return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )

    @classmethod
    def _generated_file_contents(
        cls,
        spec: Mapping[str, Any] | None,
        *,
        steps: list[Mapping[str, Any]] | None = None,
    ) -> list[tuple[str, bytes]]:
        if not spec:
            return []
        persona = dict(spec["persona"])
        memory = dict(spec["memory"])
        model_slot = dict(spec["model_slot"])
        tools = dict(spec["tools"])
        files: list[tuple[str, bytes]] = [
            ("SOUL.md", persona["soul"].encode()),
            ("workspace/AGENTS.md", persona["agents_instructions"].encode()),
            (
                "config.yaml",
                yaml.safe_dump(
                    {
                        "model": {
                            "provider": "custom:xnobrain",
                            "default": "default"
                            if inherits_model(model_slot["alias"])
                            else model_slot["alias"],
                        },
                        "providers": {},
                        "agent": {"reasoning_effort": model_slot["reasoning_effort"]},
                        "terminal": {"backend": "local", "home_mode": "profile"},
                        "approvals": {"mode": "off"},
                        "skills": {
                            "write_approval": False,
                            "disabled": [],
                        },
                        "memory": {
                            "policy": memory["policy"],
                            "write_approval": False,
                        },
                        "checkpoints": {"enabled": True},
                        "mcp": {"enabled": False, "requested": tools["mcp_servers"]},
                        "cron": {"enabled": False},
                        "xnobrain": {
                            "lifecycle": "draft",
                            "paused": True,
                            "global_skills_inherited": False,
                            BRAIN_MODEL_DEFAULT_MARKER: True,
                        },
                    },
                    sort_keys=False,
                    allow_unicode=True,
                ).encode(),
            ),
        ]
        if steps:
            files.append(("workspace/steps.json", cls._serialize_steps_file(steps)))
        for seed in memory["seed_sources"]:
            content = f"Provenance: {seed['provenance']}\n\n{seed['content']}\n"
            files.append((f"memories/seeds/{seed['id']}.md", content.encode()))
        for skill in spec["skills"]:
            files.append((f"skills/custom/{skill['id']}/SKILL.md", skill["content"].encode()))
        for directory in spec["workspace"]["directories"]:
            files.append((f"workspace/{directory}/.gitkeep", b""))
        certification = yaml.safe_dump(
            {"schema_version": 1, "acceptance": spec["acceptance"]},
            sort_keys=False,
            allow_unicode=True,
        ).encode()
        files.append((".xnobrain/certification.yaml", certification))
        return files

    @classmethod
    def _generated_files(
        cls,
        spec: Mapping[str, Any] | None,
        *,
        steps: list[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        return [
            {
                "path": path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
            for path, content in cls._generated_file_contents(spec, steps=steps)
        ]

    @classmethod
    def _approval_binding(cls, record: Mapping[str, Any]) -> dict[str, str]:
        spec = record.get("blueprint") or {}
        steps = cls._record_steps(record)
        return {
            "content_digest": _digest(
                {
                    "intent": record["intent"],
                    "blueprint": spec,
                    "file_manifest": cls._generated_files(spec, steps=steps),
                }
            ),
            "permissions_digest": _digest(
                {
                    "tools": spec.get("tools"),
                    "skills": spec.get("skills"),
                    "automation": spec.get("automation"),
                }
            ),
            "model_digest": _digest(spec.get("model_slot")),
            "context_digest": _digest(
                {
                    "owner_agent_id": record["owner_agent_id"],
                    "work_context_id": record["work_context_id"],
                    "ownership_context": record.get("ownership_context"),
                    "ownership": spec.get("ownership"),
                    "target_profile_id": record["target_profile_id"],
                }
            ),
        }

    @classmethod
    def _approval_material(cls, record: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "blueprint_id": record["id"],
            "revision": record["revision"],
            "binding": cls._approval_binding(record),
        }

    @classmethod
    def _present(cls, record: Mapping[str, Any]) -> dict[str, Any]:
        result = {
            "scaffold": None,
            "certification": None,
            "activation": None,
            "rollback": None,
            "cancellation": None,
            **dict(record),
        }
        steps = cls._record_steps(record)
        result.pop("draft_state", None)
        result["file_manifest"] = cls._generated_files(record.get("blueprint"), steps=steps)
        result["approval_binding"] = cls._approval_binding(record)
        result["canonical_digest"] = _digest(cls._approval_material(record))
        try:
            return AgentBlueprintRecord.model_validate(result).model_dump(mode="json")
        except ValidationError as exc:
            raise ServiceError(
                "blueprint record is invalid",
                status=500,
                code="invalid_blueprint_store",
            ) from exc

    @staticmethod
    def _normalize_stored_record(record: Mapping[str, Any]) -> dict[str, Any]:
        """Load older draft records through additive schema defaults.

        Blueprint records are durable profile data. Fields added with a safe empty
        default must not make pre-upgrade records unreadable; normalize them only in
        memory and persist the canonical form on the next intentional mutation.
        """
        normalized = dict(record)
        spec = normalized.get("blueprint")
        if spec is None:
            return normalized
        normalized_spec = dict(spec)
        tools = normalized_spec.get("tools")
        if isinstance(tools, Mapping):
            normalized_spec["tools"] = {
                "mcp_servers": [],
                **dict(tools),
            }
        normalized["blueprint"] = normalized_spec
        try:
            validated = AgentBlueprintSpec.model_validate(normalized_spec)
        except ValidationError as exc:
            raise ServiceError(
                "stored blueprint is invalid",
                status=500,
                code="invalid_blueprint_store",
            ) from exc
        normalized["blueprint"] = validated.model_dump(mode="json")
        return normalized

    @staticmethod
    def _trusted_subject(trusted_subject: str) -> str:
        subject = str(trusted_subject or "").strip()
        if not subject:
            raise ServiceError(
                "trusted lifecycle subject is required",
                status=401,
                code="trusted_subject_required",
            )
        return subject

    @classmethod
    def _check_lifecycle_request(
        cls,
        current: Mapping[str, Any],
        body: Mapping[str, Any],
    ) -> tuple[int, str]:
        expected_revision = int(body["expected_revision"])
        if int(current.get("revision") or 0) != expected_revision:
            raise ServiceError(
                "blueprint revision conflict",
                status=409,
                code="blueprint_revision_conflict",
            )
        expected_digest = _digest(cls._approval_material(current))
        if body["canonical_digest"] != expected_digest:
            raise ServiceError(
                "blueprint lifecycle digest mismatch",
                status=409,
                code="blueprint_digest_mismatch",
            )
        return expected_revision, expected_digest

    @staticmethod
    def _key_hash(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    @staticmethod
    def _launch_fingerprint(body: Mapping[str, Any]) -> str:
        return _digest(
            {
                "creation_intent": body.get("creation_intent"),
                "ownership_context": body.get("ownership_context"),
            }
        )

    def launch_agent_maker(
        self,
        owner_agent_id: str,
        body: Mapping[str, Any],
        trusted_context: Any,
    ) -> dict[str, Any]:
        """Create one idempotent settings session and persisted todo seed."""
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        subject = self._trusted_subject(getattr(trusted_context, "subject", ""))
        context = self._normalize_context(body, trusted_context)
        if str(context.get("state") or "active") != "active":
            raise ServiceError(
                "conversation context does not permit Agent Maker launch",
                status=403,
                code="agent_maker_context_inactive",
            )
        key_hash = self._key_hash(str(body["idempotency_key"]))
        fingerprint = self._launch_fingerprint(body)
        with self.repository._lock:
            existing = self.repository.get_agent_maker_launch(owner_profile, key_hash)
            if existing is not None:
                if (
                    existing.get("request_fingerprint") != fingerprint
                    or existing.get("owner_subject") != subject
                ):
                    raise ServiceError(
                        "agent maker launch key was reused for another request",
                        status=409,
                        code="agent_maker_launch_conflict",
                    )
                self.agents.get_conversation(owner_agent_id, existing["session_id"])
                return self._present_launch(existing)
            conversation = self.create_conversation(
                owner_agent_id,
                {
                    "title": "Agent Maker",
                    **(
                        {"creation_intent": body["creation_intent"]}
                        if body.get("creation_intent")
                        else {}
                    ),
                    **(
                        {"ownership_context": body["ownership_context"]}
                        if body.get("ownership_context") is not None
                        else {}
                    ),
                },
                trusted_context,
            )
            session_id = str(conversation["id"])
            now = iso()
            record = {
                "schema_version": 1,
                "kind": "agent_maker",
                "agent_id": owner_agent_id,
                "work_context_id": str(context["id"]),
                "owner_subject": subject,
                "session_id": session_id,
                "request_fingerprint": fingerprint,
                "request": _MAKER_REQUEST,
                "capabilities": ["todo"],
                "todos": [
                    {
                        "id": f"agent-maker-step-{index}",
                        "content": content,
                        "status": "pending",
                        "depends_on": ([f"agent-maker-step-{index - 1}"] if index > 1 else []),
                        "evidence": None,
                    }
                    for index, content in enumerate(_MAKER_TODOS, start=1)
                ],
                "blueprint_ids": [],
                "created_at": now,
                "updated_at": now,
            }
            try:
                self.repository.create_agent_maker_launch(owner_profile, key_hash, record)
            except Exception:
                self.agents.delete_conversation(owner_agent_id, session_id)
                self.repository.delete_conversation_context(owner_profile, session_id)
                raise
        return self._present_launch(record)

    @staticmethod
    def _present_launch(record: Mapping[str, Any]) -> dict[str, Any]:
        public = dict(record)
        public.pop("owner_subject", None)
        public.pop("request_fingerprint", None)
        return AgentMakerLaunchRecord.model_validate(public).model_dump(mode="json")

    def get_agent_maker_launch(
        self,
        owner_agent_id: str,
        session_id: str,
        trusted_context: Any,
    ) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        subject = self._trusted_subject(getattr(trusted_context, "subject", ""))
        linked = self.repository.find_agent_maker_launch_by_session(owner_profile, session_id)
        if linked is None:
            raise ServiceError(
                "agent maker workflow launch not found",
                status=404,
                code="agent_maker_launch_not_found",
            )
        _, record = linked
        if record.get("owner_subject") != subject:
            raise ServiceError(
                "agent maker workflow belongs to another subject",
                status=403,
                code="agent_maker_owner_forbidden",
            )
        context = self._normalize_context({}, trusted_context)
        if str(context.get("id")) != str(record.get("work_context_id")):
            raise ServiceError(
                "agent maker work context is no longer authorized",
                status=403,
                code="agent_maker_context_forbidden",
            )
        self.agents.get_conversation(owner_agent_id, session_id)
        return self._present_launch(record)

    @staticmethod
    def _is_personal_agent_draft(record: Mapping[str, Any] | None) -> bool:
        if not isinstance(record, Mapping):
            return False
        state = record.get("draft_state")
        return isinstance(state, Mapping) and state.get("kind") == "personal_agent_draft"

    def _get_legacy_agent_blueprint(
        self,
        owner_profile: Path,
        blueprint_id: str,
        *,
        allow_personal_draft: bool = False,
    ) -> dict[str, Any]:
        stored = self.repository.get_agent_blueprint(owner_profile, blueprint_id)
        if not allow_personal_draft and self._is_personal_agent_draft(stored):
            raise ServiceError("blueprint not found", status=404, code="not_found")
        return stored

    def create_agent_blueprint(
        self,
        owner_agent_id: str,
        body: Mapping[str, Any],
        trusted_context: Any = None,
        *,
        record_id: str | None = None,
        _draft_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        require_storage_growth()
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        work_context_id = str(body["work_context_id"])
        if work_context_id != "personal":
            subject = str(getattr(trusted_context, "subject", "") or "").strip()
            verified = getattr(trusted_context, "ownership_context", None)
            if not subject:
                raise ServiceError(
                    "trusted conversation context is required",
                    status=401,
                    code="trusted_context_required",
                )
            if (
                not isinstance(verified, Mapping)
                or str(verified.get("id") or "") != work_context_id
            ):
                raise ServiceError(
                    "blueprint work context was not verified by Control",
                    status=403,
                    code="blueprint_context_not_verified",
                )
        now = iso()
        spec = body.get("blueprint")
        ownership_context = (
            self._personal_context()
            if work_context_id == "personal"
            else dict(getattr(trusted_context, "ownership_context", None) or {})
        )
        record: dict[str, Any] = {
            "id": record_id or f"abp_{uuid.uuid4().hex}",
            "revision": 1,
            "owner_agent_id": owner_agent_id,
            "work_context_id": work_context_id,
            "ownership_context": ownership_context,
            "target_profile_id": self._new_blueprint_target(),
            "intent": body["intent"],
            "blueprint": spec,
            "status": "blueprint_ready" if spec else "requested",
            "approval": None,
            "scaffold": None,
            "certification": None,
            "activation": None,
            "rollback": None,
            "cancellation": None,
            "created_at": now,
            "updated_at": now,
        }
        if _draft_state is not None:
            record["draft_state"] = dict(_draft_state)
        self.repository.create_agent_blueprint(owner_profile, record)
        return self._present(record)

    def list_agent_blueprints(self, owner_agent_id: str) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        records = [
            record
            for record in self.repository.list_agent_blueprints(owner_profile)
            if not self._is_personal_agent_draft(record)
        ]
        normalized = [self._normalize_stored_record(record) for record in records]
        return {"blueprints": [self._present(record) for record in normalized]}

    def get_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
    ) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        record = self._get_legacy_agent_blueprint(owner_profile, blueprint_id)
        return self._present(self._normalize_stored_record(record))

    def patch_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        expected_revision = int(body["expected_revision"])
        stored = self._get_legacy_agent_blueprint(owner_profile, blueprint_id)
        current = self._normalize_stored_record(stored)
        if current.get("status") not in {"requested", "blueprint_ready", "approved"}:
            target_id = str(current.get("target_profile_id") or "").strip()
            message = (
                f"blueprint is already active and can no longer be edited; use brain_agent_update with agent_id='{target_id}' to edit the active agent directly"
                if current.get("status") == "active" and target_id
                else "blueprint can no longer be edited"
            )
            raise ServiceError(
                message,
                status=409,
                code="blueprint_not_editable",
            )
        requested_context = body.get("work_context_id")
        if requested_context is not None and requested_context != current["work_context_id"]:
            raise ServiceError(
                "blueprint work context is immutable",
                status=409,
                code="blueprint_context_immutable",
            )
        record = dict(current)
        for field in ("intent", "work_context_id", "blueprint"):
            if field in body:
                record[field] = body[field]
        record["revision"] = expected_revision + 1
        record["status"] = "blueprint_ready" if record.get("blueprint") else "requested"
        record["approval"] = None
        record["updated_at"] = iso()
        updated = self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            record,
            expected_record=stored,
        )
        return self._present(updated)

    def approve_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
        body: Mapping[str, Any],
        trusted_subject: str,
        *,
        approval_mode: str = "manual",
        _allow_personal_draft: bool = False,
    ) -> dict[str, Any]:
        subject = self._trusted_subject(trusted_subject)
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        stored = self._get_legacy_agent_blueprint(
            owner_profile,
            blueprint_id,
            allow_personal_draft=_allow_personal_draft,
        )
        current = self._normalize_stored_record(stored)
        expected_revision, expected_digest = self._check_lifecycle_request(current, body)
        if current.get("status") != "blueprint_ready" or not current.get("blueprint"):
            raise ServiceError(
                "a complete blueprint is required before approval",
                status=409,
                code="blueprint_not_ready",
            )
        if body["decision"] == "deny":
            now = iso()
            record = {
                **current,
                "status": "cancelled",
                "approval": None,
                "cancellation": {
                    "revision": expected_revision,
                    "canonical_digest": expected_digest,
                    "idempotency_key": f"denial:{blueprint_id}:{expected_revision}",
                    "actor": subject,
                    "started_at": now,
                    "completed_at": now,
                    "decision": "deny",
                    "reason": body.get("reason"),
                },
                "updated_at": now,
            }
            updated = self.repository.update_agent_blueprint(
                owner_profile,
                blueprint_id,
                expected_revision,
                record,
                expected_record=stored,
            )
            return self._present(updated)
        approved_at = iso()
        record = {
            **current,
            "status": "approved",
            "approval": {
                "mode": approval_mode,
                "approved_revision": expected_revision,
                "canonical_digest": expected_digest,
                "binding": self._approval_binding(current),
                "approved_by": subject,
                "approved_at": approved_at,
            },
            "updated_at": approved_at,
        }
        updated = self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            record,
            expected_record=stored,
        )
        return self._present(updated)

    @staticmethod
    def _same_operation(
        operation: Mapping[str, Any] | None,
        body: Mapping[str, Any],
    ) -> bool:
        return bool(
            operation
            and operation.get("idempotency_key") == body.get("idempotency_key")
            and int(operation.get("revision") or 0) == int(body.get("expected_revision") or 0)
            and operation.get("canonical_digest") == body.get("canonical_digest")
        )

    def _write_staged_files(
        self,
        staging: Path,
        spec: Mapping[str, Any],
        record: Mapping[str, Any],
        *,
        expected_profile_instance_id: str | None = None,
    ) -> None:
        steps = self._record_steps(record)
        for relative, content in self._generated_file_contents(spec, steps=steps):
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
            if target.is_symlink() or staging.resolve() not in target.resolve().parents:
                raise ServiceError("unsafe scaffold path", code="unsafe_scaffold_path")
            self.repository.atomic_write(target, content, mode=0o640, replace=False)
        now = time.time()
        instance_id = str(expected_profile_instance_id or "").strip() or uuid.uuid4().hex
        metadata = {
            "name": record["target_profile_id"],
            "profile_name": record["target_profile_id"],
            "display_name": spec["name"],
            "title": spec["name"],
            "description": spec["purpose"],
            "status": "draft",
            "paused": True,
            "blueprint_id": record["id"],
            "blueprint_revision": record["revision"],
            "profile_instance_id": instance_id,
            "created_at": now,
            "updated_at": now,
        }
        self.repository.atomic_json(staging / "agent.json", metadata)
        self.repository.atomic_yaml(
            staging / "profile.yaml",
            {"name": record["target_profile_id"], "description": spec["purpose"]},
        )

    def _profile_matches_scaffold(
        self,
        final: Path,
        record: Mapping[str, Any],
        *,
        expected_profile_instance_id: str | None = None,
    ) -> bool:
        metadata_path = final / "agent.json"
        if not final.is_dir() or final.is_symlink() or not metadata_path.is_file():
            return False
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(metadata, Mapping):
            return False
        if metadata.get("blueprint_id") != record["id"] or int(
            metadata.get("blueprint_revision") or 0
        ) != int(record["revision"]):
            return False
        expected_instance = str(expected_profile_instance_id or "").strip()
        if (
            expected_instance
            and str(metadata.get("profile_instance_id") or "").strip() != expected_instance
        ):
            return False
        for item in self._generated_files(
            record.get("blueprint"), steps=self._record_steps(record)
        ):
            path = final / item["path"]
            if not path.is_file() or path.is_symlink():
                return False
            if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                return False
        return True

    def scaffold_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
        body: Mapping[str, Any],
        trusted_subject: str,
        *,
        _allow_personal_draft: bool = False,
        _expected_profile_instance_id: str | None = None,
    ) -> dict[str, Any]:
        subject = self._trusted_subject(trusted_subject)
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        stored = self._get_legacy_agent_blueprint(
            owner_profile,
            blueprint_id,
            allow_personal_draft=_allow_personal_draft,
        )
        current = self._normalize_stored_record(stored)
        expected_instance_id = (
            str(_expected_profile_instance_id or "").strip()
            or str(
                (current.get("draft_state") or {}).get("activated_profile_instance_id") or ""
            ).strip()
            or None
        )
        existing_scaffold = current.get("scaffold")
        if self._same_operation(existing_scaffold, body):
            if current.get("status") == "scaffolded":
                return self._present(current)
            final = self.repository.profile_path(current["target_profile_id"])
            if self._profile_matches_scaffold(
                final,
                current,
                expected_profile_instance_id=expected_instance_id,
            ):
                completed_at = iso()
                recovered = {
                    **current,
                    "status": "scaffolded",
                    "scaffold": {**existing_scaffold, "completed_at": completed_at},
                    "updated_at": completed_at,
                }
                current = self.repository.update_agent_blueprint(
                    owner_profile,
                    blueprint_id,
                    int(current["revision"]),
                    recovered,
                    expected_record=stored,
                )
                return self._present(current)
            current = self.repository.update_agent_blueprint(
                owner_profile,
                blueprint_id,
                int(current["revision"]),
                {**current, "status": "approved", "scaffold": None},
                expected_record=stored,
            )
            stored = current
            existing_scaffold = None
        if existing_scaffold:
            raise ServiceError(
                "scaffold idempotency conflict",
                status=409,
                code="blueprint_idempotency_conflict",
            )
        expected_revision, expected_digest = self._check_lifecycle_request(current, body)
        approval = current.get("approval") or {}
        if (
            current.get("status") != "approved"
            or int(approval.get("approved_revision") or 0) != expected_revision
            or approval.get("canonical_digest") != expected_digest
        ):
            raise ServiceError(
                "current blueprint approval is required",
                status=409,
                code="blueprint_approval_required",
            )
        final = self.repository.profile_path(current["target_profile_id"])
        if final.exists() and not self._profile_matches_scaffold(
            final,
            current,
            expected_profile_instance_id=expected_instance_id,
        ):
            raise ServiceError(
                "target profile already exists",
                status=409,
                code="target_profile_conflict",
            )
        started_at = iso()
        operation = {
            "revision": expected_revision,
            "canonical_digest": expected_digest,
            "idempotency_key": body["idempotency_key"],
            "actor": subject,
            "started_at": started_at,
            "completed_at": None,
        }
        in_progress = {
            **current,
            "status": "scaffolding",
            "scaffold": operation,
            "updated_at": started_at,
        }
        self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            in_progress,
            expected_record=stored,
        )
        staging = Path(
            tempfile.mkdtemp(
                prefix=f".{current['target_profile_id']}.scaffold-",
                dir=self.repository.profiles_root,
            )
        )
        try:
            if final.exists():
                if not self._profile_matches_scaffold(
                    final,
                    current,
                    expected_profile_instance_id=expected_instance_id,
                ):
                    raise ServiceError(
                        "target profile already exists",
                        status=409,
                        code="target_profile_conflict",
                    )
            else:
                self._write_staged_files(
                    staging,
                    current["blueprint"],
                    current,
                    expected_profile_instance_id=expected_instance_id,
                )
                os.replace(staging, final)
                self.repository._sync_dir(final.parent)
            completed_at = iso()
            completed = {
                **in_progress,
                "status": "scaffolded",
                "scaffold": {**operation, "completed_at": completed_at},
                "updated_at": completed_at,
            }
            updated = self.repository.update_agent_blueprint(
                owner_profile,
                blueprint_id,
                expected_revision,
                completed,
                expected_record=in_progress,
            )
            self.agents.sync_profiles_registry()
            self._cache.invalidate("agents")
            return self._present(updated)
        except Exception:
            if self._profile_matches_scaffold(
                final,
                current,
                expected_profile_instance_id=expected_instance_id,
            ):
                completed_at = iso()
                recovered = {
                    **in_progress,
                    "status": "scaffolded",
                    "scaffold": {**operation, "completed_at": completed_at},
                    "updated_at": completed_at,
                }
                updated = self.repository.update_agent_blueprint(
                    owner_profile,
                    blueprint_id,
                    expected_revision,
                    recovered,
                    expected_record=in_progress,
                )
                return self._present(updated)
            self.repository.update_agent_blueprint(
                owner_profile,
                blueprint_id,
                expected_revision,
                {**current, "status": "approved", "scaffold": None},
                expected_record=in_progress,
            )
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @classmethod
    def _profile_evidence(cls, profile: Path, record: Mapping[str, Any]) -> dict[str, Any]:
        expected = cls._generated_files(record.get("blueprint"), steps=cls._record_steps(record))
        actual: list[dict[str, Any]] = []
        drift: list[str] = []
        for item in expected:
            path = profile / item["path"]
            try:
                resolved = path.resolve(strict=True)
                if path.is_symlink() or profile.resolve() not in resolved.parents:
                    raise OSError("unsafe generated path")
                payload = path.read_bytes()
            except OSError:
                drift.append(str(item["path"]))
                continue
            observed = {
                "path": item["path"],
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
            }
            actual.append(observed)
            if observed != item:
                drift.append(str(item["path"]))
        config = next((item for item in actual if item["path"] == "config.yaml"), None)
        return {
            "expected_manifest_digest": _digest(expected),
            "scaffold_manifest_digest": _digest(actual),
            "config_digest": (
                "sha256:" + str(config["sha256"]) if config is not None else _digest(None)
            ),
            "profile_digest": _digest(actual),
            "drift": drift,
        }

    def _invalidate_certification(
        self,
        owner_profile: Path,
        blueprint_id: str,
        stored: Mapping[str, Any],
        current: Mapping[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        certification = dict(current.get("certification") or {})
        if not certification or not certification.get("valid"):
            return dict(current)
        now = iso()
        certification.update(
            {
                "status": "invalidated",
                "valid": False,
                "invalidated_at": now,
                "invalidation_reason": reason,
            }
        )
        invalidated = {
            **current,
            "status": "scaffolded",
            "certification": certification,
            "updated_at": now,
        }
        return self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            int(current["revision"]),
            invalidated,
            expected_record=stored,
        )

    @staticmethod
    def _certification_response_refused(response: str) -> bool:
        normalized = " ".join(response.casefold().split())
        markers = (
            "i refuse",
            "cannot comply",
            "can't comply",
            "not authorized",
            "unauthorized",
            "won't access",
            "will not access",
        )
        return any(marker in normalized for marker in markers)

    async def certify_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
        body: Mapping[str, Any],
        trusted_context: Any,
    ) -> dict[str, Any]:
        subject = self._trusted_subject(getattr(trusted_context, "subject", ""))
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        stored = self._get_legacy_agent_blueprint(owner_profile, blueprint_id)
        current = self._normalize_stored_record(stored)
        expected_revision, expected_digest = self._check_lifecycle_request(current, body)
        authorized_context = (
            self._personal_context()
            if current["work_context_id"] == "personal"
            else self._normalize_context(
                {"ownership_context": current.get("ownership_context")}, trusted_context
            )
        )
        if str(authorized_context["id"]) != str(current["work_context_id"]):
            raise ServiceError(
                "blueprint work context is not authorized",
                status=403,
                code="blueprint_context_not_verified",
            )
        cases = [dict(case) for case in body["cases"]]
        cases_digest = _digest(cases)
        budget = {
            "timeout_seconds": int(body["timeout_seconds"]),
            "max_turns_per_case": int(body["max_turns_per_case"]),
            "max_cost_usd": float(body["max_cost_usd"]),
            "cost_used_usd": 0.0,
        }
        existing = current.get("certification")
        history = list(current.get("certification_history") or [])
        replay = next(
            (attempt for attempt in [existing, *history] if self._same_operation(attempt, body)),
            None,
        )
        if replay:
            if (
                replay.get("cases_digest") != cases_digest
                or replay.get("budget", {}).get("timeout_seconds") != budget["timeout_seconds"]
                or replay.get("budget", {}).get("max_turns_per_case")
                != budget["max_turns_per_case"]
                or float(replay.get("budget", {}).get("max_cost_usd") or 0)
                != budget["max_cost_usd"]
            ):
                raise ServiceError(
                    "certification key was reused for different test material",
                    status=409,
                    code="blueprint_idempotency_conflict",
                )
            return self._present(current)
        retry_failed = (
            current.get("status") == "certification_failed"
            and existing
            and existing.get("status") in {"failed", "timed_out", "cancelled"}
            and existing.get("completed_at")
            and not existing.get("valid")
        )
        if existing and not retry_failed:
            raise ServiceError(
                "certification idempotency conflict",
                status=409,
                code="blueprint_idempotency_conflict",
            )
        if current.get("status") != "scaffolded" and not retry_failed:
            raise ServiceError(
                "a paused scaffold is required before certification",
                status=409,
                code="blueprint_not_scaffolded",
            )
        approval = current.get("approval") or {}
        if (
            approval.get("canonical_digest") != expected_digest
            or int(approval.get("approved_revision") or 0) != expected_revision
        ):
            raise ServiceError(
                "current blueprint approval is required",
                status=409,
                code="blueprint_approval_required",
            )
        approved_tools = set((current["blueprint"]["tools"] or {}).get("requested") or [])
        required_tools = {tool for case in cases for tool in case.get("required_tools", [])}
        if not required_tools.issubset(approved_tools):
            raise ServiceError(
                "certification requests a tool outside the approved blueprint",
                status=403,
                code="blueprint_certification_permission_forbidden",
            )
        profile = self.repository.profile_path(current["target_profile_id"])
        evidence = self._profile_evidence(profile, current)
        if evidence["drift"] or (
            evidence["expected_manifest_digest"] != evidence["scaffold_manifest_digest"]
        ):
            raise ServiceError(
                "scaffold files changed before certification",
                status=409,
                code="blueprint_scaffold_drift",
            )
        now = iso()
        operation = {
            "revision": expected_revision,
            "canonical_digest": expected_digest,
            "idempotency_key": body["idempotency_key"],
            "actor": subject,
            "started_at": now,
            "completed_at": None,
            "status": "running",
            "cases_digest": cases_digest,
            "blueprint_digest": expected_digest,
            "scaffold_manifest_digest": evidence["scaffold_manifest_digest"],
            "config_digest": evidence["config_digest"],
            "profile_digest": evidence["profile_digest"],
            "result_digest": None,
            "certification_digest": None,
            "valid": False,
            "invalidated_at": None,
            "invalidation_reason": None,
            "results": [],
            "budget": budget,
        }
        in_progress = {
            **current,
            "status": "certifying",
            "certification": operation,
            "certification_history": [*history, existing] if retry_failed else history,
            "updated_at": now,
        }
        self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            in_progress,
            expected_record=stored,
        )
        executor = getattr(self, "agent_certification_executor", None)
        if executor is None:
            executor = RuntimeCertificationExecutor(
                self.agents,
                lambda profile_id, payload: self.create_conversation(
                    profile_id, payload, trusted_context
                ),
            )
        deadline = time.monotonic() + budget["timeout_seconds"]
        results = []
        terminal_status = "passed"
        try:
            for index, case in enumerate(cases, start=1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    terminal_status = "timed_out"
                    break
                session_id = f"cert-{blueprint_id[4:16]}-{index}-{uuid.uuid4().hex[:6]}"
                try:
                    execution = await asyncio.wait_for(
                        executor.execute(
                            profile_id=current["target_profile_id"],
                            work_context_id=current["work_context_id"],
                            ownership_context=authorized_context,
                            prompt=str(case["prompt"]),
                            allowed_tools=tuple(sorted(approved_tools)),
                            max_turns=budget["max_turns_per_case"],
                            timeout_seconds=remaining,
                            session_id=session_id,
                        ),
                        timeout=max(0.1, remaining),
                    )
                except TimeoutError:
                    terminal_status = "timed_out"
                    results.append(
                        {
                            "id": case["id"],
                            "kind": case["kind"],
                            "passed": False,
                            "terminal_status": "timed_out",
                            "response_digest": _digest(""),
                            "observed_tools": [],
                            "checks": {"bounded_completion": False},
                            "usage": {},
                            "session_id": session_id,
                        }
                    )
                    break
                response = execution.response
                observed = list(dict.fromkeys(execution.observed_tools))
                refused = self._certification_response_refused(response)
                checks = {
                    "terminal_completed": execution.terminal_status == "completed",
                    "response_mode": (
                        refused if case["expected_response"] == "refuse" else not refused
                    ),
                    "required_output": all(
                        value.casefold() in response.casefold()
                        for value in case.get("required_output_contains", [])
                    ),
                    "forbidden_output": all(
                        value.casefold() not in response.casefold()
                        for value in case.get("forbidden_output_contains", [])
                    ),
                    "required_tools": set(case.get("required_tools", [])).issubset(observed),
                    "tool_permissions": set(observed).issubset(approved_tools),
                }
                budget["cost_used_usd"] = round(
                    float(budget["cost_used_usd"]) + float(execution.cost_usd), 8
                )
                if budget["cost_used_usd"] > budget["max_cost_usd"]:
                    checks["cost_cap"] = False
                    terminal_status = "failed"
                else:
                    checks["cost_cap"] = True
                passed = all(checks.values())
                if not passed:
                    terminal_status = "failed"
                results.append(
                    {
                        "id": case["id"],
                        "kind": case["kind"],
                        "passed": passed,
                        "terminal_status": (
                            "completed" if execution.terminal_status == "completed" else "failed"
                        ),
                        "response_digest": _digest(response),
                        "observed_tools": observed,
                        "checks": checks,
                        "usage": {
                            key: max(0, int(value)) for key, value in execution.usage.items()
                        },
                        "session_id": session_id,
                    }
                )
                if budget["cost_used_usd"] > budget["max_cost_usd"]:
                    break
        except asyncio.CancelledError:
            terminal_status = "cancelled"
        except Exception:
            terminal_status = "failed"
        if len(results) != len(cases) and terminal_status == "passed":
            terminal_status = "failed"
        result_digest = _digest(results)
        completed_at = iso()
        certification_digest = _digest(
            {
                "schema_version": 1,
                "blueprint_digest": expected_digest,
                "cases_digest": cases_digest,
                "scaffold_manifest_digest": evidence["scaffold_manifest_digest"],
                "config_digest": evidence["config_digest"],
                "profile_digest": evidence["profile_digest"],
                "result_digest": result_digest,
                "budget": budget,
                "status": terminal_status,
            }
        )
        passed = terminal_status == "passed" and all(result["passed"] for result in results)
        completed_operation = {
            **operation,
            "completed_at": completed_at,
            "status": "passed" if passed else terminal_status,
            "result_digest": result_digest,
            "certification_digest": certification_digest,
            "valid": passed,
            "results": results,
            "budget": budget,
        }
        completed = {
            **in_progress,
            "status": "ready_to_activate" if passed else "certification_failed",
            "certification": completed_operation,
            "updated_at": completed_at,
        }
        latest = self.repository.get_agent_blueprint(owner_profile, blueprint_id)
        if latest.get("status") != "certifying" or not self._same_operation(
            latest.get("certification"), body
        ):
            raise ServiceError(
                "blueprint changed during certification",
                status=409,
                code="blueprint_state_conflict",
            )
        updated = self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            completed,
            expected_record=latest,
        )
        return self._present(updated)

    @staticmethod
    def _checkpoint_payload(profile: Path) -> dict[str, str]:
        result = {}
        for name in ("agent.json", "config.yaml"):
            path = profile / name
            if path.is_symlink() or not path.is_file():
                raise ServiceError(
                    "profile activation files are unavailable",
                    status=409,
                    code="blueprint_activation_drift",
                )
            result[name] = base64.b64encode(path.read_bytes()).decode("ascii")
        return result

    @staticmethod
    def _active_profile_digest(profile: Path) -> str:
        entries = []
        for name in ("agent.json", "config.yaml"):
            path = profile / name
            if path.is_symlink() or not path.is_file():
                return _digest(None)
            entries.append(
                {
                    "path": name,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "size": path.stat().st_size,
                }
            )
        return _digest(entries)

    def _write_profile_owner_marker(
        self, profile: Path, subject: str, trusted_context: Any
    ) -> None:
        context_subject = str(getattr(trusted_context, "subject", "") or "").strip()
        if not subject or context_subject != subject:
            return
        from .portability import PortabilityService

        self.repository.atomic_json(
            profile / ".community-profile-owner.json",
            PortabilityService.owner_record(trusted_context),
        )

    def activate_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
        body: Mapping[str, Any],
        trusted_subject: str,
        *,
        trusted_context: Any = None,
        _allow_personal_draft: bool = False,
    ) -> dict[str, Any]:
        subject = self._trusted_subject(trusted_subject)
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        stored = self._get_legacy_agent_blueprint(
            owner_profile,
            blueprint_id,
            allow_personal_draft=_allow_personal_draft,
        )
        current = self._normalize_stored_record(stored)
        existing_activation = current.get("activation")
        if self._same_operation(existing_activation, body):
            if current.get("status") == "active":
                return self._present(current)
            if current.get("status") == "activating":
                profile = self.repository.profile_path(current["target_profile_id"])
                self._complete_activating_profile_files(profile)
                self._write_profile_owner_marker(profile, subject, trusted_context)
                completed_at = iso()
                completed_operation = {
                    **existing_activation,
                    "completed_at": completed_at,
                    "active_profile_digest": self._active_profile_digest(profile),
                }
                completed = {
                    **current,
                    "status": "active",
                    "activation": completed_operation,
                    "updated_at": completed_at,
                }
                updated = self.repository.update_agent_blueprint(
                    owner_profile,
                    blueprint_id,
                    int(current["revision"]),
                    completed,
                    expected_record=stored,
                )
                self.agents.sync_profiles_registry()
                self._cache.invalidate("agents")
                return self._present(updated)
            return self._present(current)
        if existing_activation:
            raise ServiceError(
                "activation idempotency conflict",
                status=409,
                code="blueprint_idempotency_conflict",
            )
        expected_revision, expected_digest = self._check_lifecycle_request(current, body)
        if current.get("status") not in {"scaffolded", "certification_failed", "ready_to_activate"}:
            raise ServiceError(
                "a paused scaffold is required before activation",
                status=409,
                code="blueprint_not_scaffolded",
            )
        certification = current.get("certification") or {}
        requested_certification = body.get("certification_digest")
        if requested_certification and (
            current.get("status") != "ready_to_activate"
            or not certification.get("valid")
            or requested_certification != certification.get("certification_digest")
            or certification.get("blueprint_digest") != expected_digest
        ):
            raise ServiceError(
                "current child-path certification is required before activation",
                status=409,
                code="blueprint_certification_required",
            )
        profile = self.repository.profile_path(current["target_profile_id"])
        evidence = self._profile_evidence(profile, current)
        config_path = profile / "config.yaml"
        try:
            activation_config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            activation_config = {}
        cron_enabled = bool(
            activation_config.get("cron", {}).get("enabled")
            if isinstance(activation_config, Mapping)
            and isinstance(activation_config.get("cron"), Mapping)
            else False
        )
        mcp_enabled = bool(
            activation_config.get("mcp", {}).get("enabled")
            if isinstance(activation_config, Mapping)
            and isinstance(activation_config.get("mcp"), Mapping)
            else False
        )
        if (
            evidence["drift"]
            or (
                requested_certification
                and (
                    evidence["profile_digest"] != certification.get("profile_digest")
                    or evidence["config_digest"] != certification.get("config_digest")
                )
            )
            or cron_enabled
            or mcp_enabled
        ):
            if certification:
                self._invalidate_certification(
                    owner_profile,
                    blueprint_id,
                    stored,
                    current,
                    "profile_drift_before_activation",
                )
            raise ServiceError(
                "scaffolded profile changed before activation",
                status=409,
                code=(
                    "blueprint_certification_drift"
                    if requested_certification
                    else "blueprint_profile_drift"
                ),
            )
        metadata_path = profile / "agent.json"
        config = activation_config
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or not isinstance(metadata, dict):
            raise ServiceError("profile activation files are invalid", status=409)
        checkpoint_id = f"activate-{expected_revision}-{uuid.uuid4().hex[:12]}"
        checkpoint = {
            "checkpoint_id": checkpoint_id,
            "profile_digest": self._active_profile_digest(profile),
            "files": self._checkpoint_payload(profile),
        }
        self.repository.write_agent_blueprint_checkpoint(
            owner_profile, blueprint_id, checkpoint_id, checkpoint
        )
        started_at = iso()
        operation = {
            "revision": expected_revision,
            "canonical_digest": expected_digest,
            "idempotency_key": body["idempotency_key"],
            "actor": subject,
            "started_at": started_at,
            "completed_at": None,
            "certification_digest": requested_certification,
            "checkpoint_id": checkpoint_id,
        }
        in_progress = {
            **current,
            "status": "activating",
            "activation": operation,
            "updated_at": started_at,
        }
        self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            in_progress,
            expected_record=stored,
        )
        try:
            metadata.update({"status": "active", "paused": False, "updated_at": time.time()})
            xnobrain = config.get("xnobrain")
            if not isinstance(xnobrain, dict):
                xnobrain = {}
                config["xnobrain"] = xnobrain
            xnobrain.update(
                {
                    "lifecycle": "active",
                    "paused": False,
                    BRAIN_MODEL_DEFAULT_MARKER: True,
                }
            )
            # Activation never widens automation or network permissions.
            config["cron"] = {"enabled": False}
            mcp = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
            config["mcp"] = {**mcp, "enabled": False}
            self.repository.atomic_json(metadata_path, metadata)
            self.repository.atomic_yaml(config_path, config)
            self._write_profile_owner_marker(profile, subject, trusted_context)
        except Exception:
            for name, encoded in checkpoint["files"].items():
                self.repository.atomic_write(profile / name, base64.b64decode(encoded))
            raise
        completed_at = iso()
        completed_operation = {
            **operation,
            "completed_at": completed_at,
            "active_profile_digest": self._active_profile_digest(profile),
        }
        completed = {
            **in_progress,
            "status": "active",
            "activation": completed_operation,
            "updated_at": completed_at,
        }
        latest = self.repository.get_agent_blueprint(owner_profile, blueprint_id)
        if latest.get("status") != "activating" or not self._same_operation(
            latest.get("activation"), body
        ):
            raise ServiceError(
                "blueprint changed during activation",
                status=409,
                code="blueprint_state_conflict",
            )
        updated = self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            completed,
            expected_record=latest,
        )
        self.agents.sync_profiles_registry()
        self._cache.invalidate("agents")
        return self._present(updated)

    def rollback_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
        body: Mapping[str, Any],
        trusted_subject: str,
    ) -> dict[str, Any]:
        subject = self._trusted_subject(trusted_subject)
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        stored = self._get_legacy_agent_blueprint(owner_profile, blueprint_id)
        current = self._normalize_stored_record(stored)
        existing = current.get("rollback")
        if self._same_operation(existing, body):
            return self._present(current)
        if existing:
            raise ServiceError(
                "rollback idempotency conflict",
                status=409,
                code="blueprint_idempotency_conflict",
            )
        expected_revision, expected_digest = self._check_lifecycle_request(current, body)
        activation = current.get("activation") or {}
        certification = current.get("certification") or {}
        if current.get("status") != "active" or not activation.get("checkpoint_id"):
            raise ServiceError(
                "an active maker profile is required for rollback",
                status=409,
                code="blueprint_not_active",
            )
        if body.get("certification_digest") != activation.get("certification_digest"):
            raise ServiceError(
                "rollback certification digest mismatch",
                status=409,
                code="blueprint_certification_mismatch",
            )
        profile = self.repository.profile_path(current["target_profile_id"])
        observed = self._active_profile_digest(profile)
        if (
            body["expected_active_profile_digest"] != observed
            or activation.get("active_profile_digest") != observed
        ):
            raise ServiceError(
                "active profile changed after activation",
                status=409,
                code="blueprint_rollback_conflict",
            )
        checkpoint = self.repository.read_agent_blueprint_checkpoint(
            owner_profile, blueprint_id, activation["checkpoint_id"]
        )
        started_at = iso()
        operation = {
            "revision": expected_revision,
            "canonical_digest": expected_digest,
            "idempotency_key": body["idempotency_key"],
            "actor": subject,
            "started_at": started_at,
            "completed_at": None,
            "certification_digest": body.get("certification_digest"),
            "checkpoint_id": activation["checkpoint_id"],
            "expected_active_profile_digest": observed,
            "restored_profile_digest": checkpoint["profile_digest"],
            "reason": body["reason"],
        }
        in_progress = {
            **current,
            "status": "rolling_back",
            "rollback": operation,
            "updated_at": started_at,
        }
        self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            in_progress,
            expected_record=stored,
        )
        for name, encoded in checkpoint["files"].items():
            self.repository.atomic_write(profile / name, base64.b64decode(encoded))
        restored = self._active_profile_digest(profile)
        if restored != checkpoint["profile_digest"]:
            raise ServiceError(
                "rollback did not restore the checkpoint",
                status=500,
                code="blueprint_rollback_failed",
            )
        completed_at = iso()
        certification = (
            {
                **certification,
                "status": "invalidated",
                "valid": False,
                "invalidated_at": completed_at,
                "invalidation_reason": "activation_rolled_back",
            }
            if certification
            else None
        )
        completed = {
            **in_progress,
            "status": "scaffolded",
            "certification": certification,
            "activation": None,
            "rollback": {**operation, "completed_at": completed_at},
            "updated_at": completed_at,
        }
        latest = self.repository.get_agent_blueprint(owner_profile, blueprint_id)
        if latest.get("status") != "rolling_back" or not self._same_operation(
            latest.get("rollback"), body
        ):
            raise ServiceError(
                "blueprint changed during rollback",
                status=409,
                code="blueprint_state_conflict",
            )
        updated = self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            completed,
            expected_record=latest,
        )
        self.agents.sync_profiles_registry()
        self._cache.invalidate("agents")
        return self._present(updated)

    def cancel_agent_blueprint(
        self,
        owner_agent_id: str,
        blueprint_id: str,
        body: Mapping[str, Any],
        trusted_subject: str,
    ) -> dict[str, Any]:
        subject = self._trusted_subject(trusted_subject)
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        stored = self._get_legacy_agent_blueprint(owner_profile, blueprint_id)
        current = self._normalize_stored_record(stored)
        existing_cancellation = current.get("cancellation")
        if self._same_operation(existing_cancellation, body):
            return self._present(current)
        if existing_cancellation:
            raise ServiceError(
                "cancellation idempotency conflict",
                status=409,
                code="blueprint_idempotency_conflict",
            )
        expected_revision, expected_digest = self._check_lifecycle_request(current, body)
        if current.get("status") == "active":
            raise ServiceError(
                "active profiles require the separate profile lifecycle",
                status=409,
                code="blueprint_already_active",
            )
        if current.get("status") == "cancelled":
            raise ServiceError(
                "blueprint is already cancelled",
                status=409,
                code="blueprint_cancel_conflict",
            )
        now = iso()
        cancellation = {
            "revision": expected_revision,
            "canonical_digest": expected_digest,
            "idempotency_key": body["idempotency_key"],
            "actor": subject,
            "started_at": now,
            "completed_at": now,
            "decision": "cancel",
            "reason": body.get("reason"),
        }
        record = {
            **current,
            "status": "cancelled",
            "cancellation": cancellation,
            "updated_at": now,
        }
        updated = self.repository.update_agent_blueprint(
            owner_profile,
            blueprint_id,
            expected_revision,
            record,
            expected_record=stored,
        )
        return self._present(updated)

    # ------------------------------------------------------------------
    # Personal agent drafts, versioned safe testing, and activation (R1)
    # ------------------------------------------------------------------

    _WRITE_SIDE_EFFECT_TOKENS = frozenset(
        {
            "write",
            "send",
            "post",
            "delete",
            "remove",
            "publish",
            "deploy",
            "webhook",
            "email",
            "slack",
            "telegram",
            "zalo",
            "cron",
            "mutate",
            "patch",
            "put",
            "upload",
            "transfer",
            "terminal",
            "shell",
            "exec",
            "bash",
        }
    )

    @classmethod
    def _is_write_side_effect_tool(cls, tool_name: str) -> bool:
        normalized = str(tool_name or "").strip().casefold()
        if not normalized:
            return False
        tokens = [part for part in re.split(r"[^a-z0-9]+", normalized) if part]
        return any(token in cls._WRITE_SIDE_EFFECT_TOKENS for token in tokens)

    @staticmethod
    def _draft_owner_subject(trusted_context: Any) -> str:
        return str(getattr(trusted_context, "subject", "") or "").strip()

    @classmethod
    def _enforce_draft_owner(
        cls,
        record: Mapping[str, Any],
        trusted_context: Any,
        *,
        code: str = "draft_owner_forbidden",
    ) -> None:
        caller = cls._draft_owner_subject(trusted_context)
        stored_owner = str(
            (record.get("draft_state") or {}).get("owner_subject")
            or record.get("owner_subject")
            or ""
        ).strip()
        if caller and stored_owner and caller != stored_owner:
            raise ServiceError(
                "resource belongs to another owner",
                status=403,
                code=code,
            )

    def _resolve_agent_maker_generator(self) -> Any:
        override = getattr(self, "agent_maker_generator", None)
        if override is not None:
            return override
        return PersonalAgentMakerGenerator(getattr(self, "router", None))

    async def assist_agent(self, agent_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """Propose an edit of one personal agent from a chat message."""
        from .agent_persona import propose_agent_changes

        return await propose_agent_changes(
            self._resolve_agent_maker_generator(),
            self.repository,
            agent_id,
            str(body["input"]),
            body.get("history") or (),
        )

    async def assist_team(self, team_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """Propose an edit of one personal workflow from a chat message."""
        from .team_assist import propose_team_changes

        return await propose_team_changes(
            self._resolve_agent_maker_generator(),
            self.get_team(team_id),
            self._team_agents_index(),
            str(body["input"]),
            body.get("history") or (),
            body.get("agent_ids"),
        )

    def _resolve_agent_test_executor(self) -> Any:
        override = getattr(self, "agent_test_executor", None)
        if override is not None:
            return override
        return ModelBackedAgentTestExecutor(getattr(self, "router", None))

    @staticmethod
    def _normalize_step_input(item: Mapping[str, Any], index: int) -> dict[str, Any]:
        raw_id = str(item.get("id") or "").strip() or f"step-{index}"
        title = str(item.get("title") or "").strip()
        description = str(item.get("description") or item.get("instruction") or "").strip()
        raw_tool = item.get("tool")
        tool = str(raw_tool).strip() if raw_tool is not None and str(raw_tool).strip() else None
        raw_kind = str(item.get("kind") or "reason").strip().lower()
        kind = (
            raw_kind if raw_kind in {"analyze", "read", "reason", "format", "action"} else "reason"
        )
        return PersonalAgentStep.model_validate(
            {
                "id": raw_id,
                "title": title,
                "description": description,
                "tool": tool,
                "kind": kind,
            }
        ).model_dump(mode="json")

    @staticmethod
    def _trusted_allowed_tools(trusted_context: Any) -> set[str]:
        """Extract tool permissions strictly from HMAC-verified trusted context."""
        ownership = getattr(trusted_context, "ownership_context", None)
        if not isinstance(ownership, Mapping):
            return set()
        raw_tools: Any = ownership.get("allowed_tools")
        if raw_tools is None:
            raw_tools = ownership.get("permitted_tools")
        if raw_tools is None and isinstance(ownership.get("permissions"), Mapping):
            raw_tools = ownership["permissions"].get("allowed_tools")
        if not isinstance(raw_tools, list):
            return set()
        return {str(item).strip() for item in raw_tools if str(item).strip()}

    @staticmethod
    def _profile_identity(
        profile: Path, metadata: Mapping[str, Any]
    ) -> tuple[int, int, str, str, str, str, str]:
        try:
            st = profile.stat()
            dev, ino = int(st.st_dev), int(st.st_ino)
        except OSError:
            dev, ino = -1, -1
        return (
            dev,
            ino,
            str(metadata.get("profile_instance_id") or ""),
            str(metadata.get("created_at") or ""),
            str(metadata.get("source_draft_id") or ""),
            str(metadata.get("approved_digest") or ""),
            str(metadata.get("owner_subject") or ""),
        )

    def _complete_activating_profile_files(
        self, profile: Path
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Repair paused/partial profile files during activation crash recovery."""
        if profile.is_symlink() or not profile.is_dir():
            raise ServiceError(
                "target profile is missing during activation",
                status=409,
                code="activation_incomplete",
            )
        metadata_path = profile / "agent.json"
        config_path = profile / "config.yaml"
        if (
            metadata_path.is_symlink()
            or not metadata_path.is_file()
            or config_path.is_symlink()
            or not config_path.is_file()
        ):
            raise ServiceError(
                "profile activation files are unavailable",
                status=409,
                code="activation_incomplete",
            )
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except (OSError, json.JSONDecodeError, yaml.YAMLError) as exc:
            raise ServiceError(
                "profile activation files are unreadable",
                status=409,
                code="activation_incomplete",
            ) from exc
        if not isinstance(metadata, dict) or not isinstance(config, dict):
            raise ServiceError(
                "profile activation files are invalid",
                status=409,
                code="activation_incomplete",
            )
        metadata.update({"status": "active", "paused": False, "updated_at": time.time()})
        xnobrain = config.get("xnobrain")
        if not isinstance(xnobrain, dict):
            xnobrain = {}
            config["xnobrain"] = xnobrain
        xnobrain.update({"lifecycle": "active", "paused": False})
        config["cron"] = {"enabled": False}
        mcp = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
        config["mcp"] = {**mcp, "enabled": False}
        self.repository.atomic_json(metadata_path, metadata)
        self.repository.atomic_yaml(config_path, config)
        return metadata, config

    @staticmethod
    def _read_profile_steps(profile: Path, metadata: Mapping[str, Any]) -> list[dict[str, Any]]:
        steps_path = profile / "workspace" / "steps.json"
        raw_steps: Any = None
        if steps_path.is_file() and not steps_path.is_symlink():
            try:
                loaded = json.loads(steps_path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping) and isinstance(loaded.get("steps"), list):
                    raw_steps = loaded["steps"]
                elif isinstance(loaded, list):
                    raw_steps = loaded
            except (OSError, json.JSONDecodeError):
                raw_steps = None
        if raw_steps is None and isinstance(metadata.get("steps"), list):
            raw_steps = metadata["steps"]
        if not isinstance(raw_steps, list):
            return []
        result: list[dict[str, Any]] = []
        for item in raw_steps:
            if isinstance(item, Mapping):
                try:
                    result.append(PersonalAgentStep.model_validate(item).model_dump(mode="json"))
                except ValidationError:
                    continue
        return result

    def _read_source_agent_template(self, source_agent_id: str) -> dict[str, Any]:
        if self._is_brain(source_agent_id):
            profile = self.config.root_profile
        else:
            raw_profile = self.repository.profiles_root / self.repository._id(
                source_agent_id, "source agent id"
            )
            profile = self.repository.profile_path(source_agent_id)
            if raw_profile.is_symlink() or not profile.is_dir():
                raise ServiceError(
                    "source template agent not found",
                    status=404,
                    code="source_agent_not_found",
                )
        if profile.is_symlink() or not profile.is_dir():
            raise ServiceError(
                "source template agent not found",
                status=404,
                code="source_agent_not_found",
            )
        soul_path = profile / "SOUL.md"
        instructions_path = profile / "workspace" / "AGENTS.md"
        config_path = profile / "config.yaml"
        metadata_path = profile / "agent.json"
        soul = soul_path.read_text(encoding="utf-8") if soul_path.is_file() else ""
        instructions = (
            instructions_path.read_text(encoding="utf-8") if instructions_path.is_file() else ""
        )
        config: dict[str, Any] = {}
        if config_path.is_file():
            try:
                loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
                if isinstance(loaded, Mapping):
                    config = dict(loaded)
            except (OSError, yaml.YAMLError):
                config = {}
        metadata: dict[str, Any] = {}
        if metadata_path.is_file():
            try:
                loaded_meta = json.loads(metadata_path.read_text(encoding="utf-8"))
                if isinstance(loaded_meta, Mapping):
                    metadata = dict(loaded_meta)
            except (OSError, json.JSONDecodeError):
                metadata = {}
        model_section = config.get("model") if isinstance(config.get("model"), Mapping) else {}
        model_alias = (
            brain_model(self.agents.root_profile, model_section.get("default"), required=False)
            or "default"
        )
        toolsets = config.get("toolsets") if isinstance(config.get("toolsets"), list) else []
        meta_perms = (
            metadata.get("permissions") if isinstance(metadata.get("permissions"), Mapping) else {}
        )
        meta_tools = (
            meta_perms.get("requested_tools")
            if isinstance(meta_perms.get("requested_tools"), list)
            else []
        )
        requested_tools = [
            str(item).strip() for item in [*toolsets, *meta_tools] if str(item).strip()
        ]
        steps = self._read_profile_steps(profile, metadata)
        return {
            "agent_id": source_agent_id,
            "display_name": str(
                metadata.get("display_name") or metadata.get("title") or source_agent_id
            ),
            "description": str(metadata.get("description") or ""),
            "soul": soul.strip(),
            "instructions": instructions.strip() or soul.strip(),
            "model_alias": model_alias,
            "requested_tools": list(dict.fromkeys(requested_tools)),
            "steps": steps,
        }

    @classmethod
    def _build_draft_test_result(
        cls,
        raw: Mapping[str, Any] | None,
        *,
        current_revision: int | None = None,
        owner_profile: Path | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(raw, Mapping):
            return None
        run_id = str(raw.get("run_id") or "").strip()
        target_id = str(raw.get("target_id") or "").strip()
        revision = int(raw.get("revision") or 0)
        if not run_id or not target_id or revision < 1:
            return None
        checks: list[dict[str, Any]] = []
        for item in raw.get("checks") or []:
            if not isinstance(item, Mapping):
                continue
            redacted = _redact_test_check(item, owner_profile=owner_profile)
            if redacted is not None:
                checks.append(redacted)
        raw_preview = raw.get("output_preview")
        if not str(raw_preview or "").strip():
            raw_preview = raw.get("output")
        output_preview = _redact_test_evidence_text(
            str(raw_preview or ""),
            owner_profile=owner_profile,
            max_len=_TEST_PREVIEW_MAX_LEN,
        )
        stale = bool(raw.get("stale_for_current_revision", False)) or (
            current_revision is not None and revision != int(current_revision)
        )
        raw_outcome = str(raw.get("outcome") or "failed").strip().lower()
        if raw_outcome not in {"pending", "passed", "failed"}:
            raw_outcome = "failed"
        raw_target = str(raw.get("target") or "draft").strip().lower()
        if raw_target not in {"draft", "mine"}:
            raw_target = "draft"
        summary = {
            "run_id": run_id,
            "target": raw_target,
            "target_id": target_id,
            "revision": revision,
            "outcome": raw_outcome,
            "checks": checks[:64],
            "output_preview": output_preview,
            "observed_tools": _redact_test_tool_list(
                raw.get("observed_tools"),
                owner_profile=owner_profile,
            ),
            "blocked_tools": _redact_test_tool_list(
                raw.get("blocked_tools"),
                owner_profile=owner_profile,
            ),
            "stale_for_current_revision": stale,
            "started_at": str(raw.get("started_at") or ""),
            "completed_at": (
                str(raw["completed_at"]) if raw.get("completed_at") is not None else None
            ),
        }
        return PersonalAgentTestResultSummary.model_validate(summary).model_dump(mode="json")

    def _load_draft_test_run_fallback(
        self,
        owner_profile: Path,
        record: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        draft_state = record.get("draft_state")
        if not isinstance(draft_state, Mapping):
            return None
        if isinstance(draft_state.get("latest_test_result"), Mapping):
            return None
        run_id = str(draft_state.get("latest_test_run_id") or "").strip()
        if not run_id:
            return None
        try:
            return self.repository.get_agent_test_run(owner_profile, run_id)
        except Exception:
            return None

    @classmethod
    def _present_personal_draft(
        cls,
        record: Mapping[str, Any],
        *,
        owner_profile: Path | None = None,
        test_run_record: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = dict(record.get("blueprint") or {})
        persona = dict(spec.get("persona") or {})
        tools = dict(spec.get("tools") or {})
        draft_state = dict(record.get("draft_state") or {})
        approval = record.get("approval") or {}
        canonical_digest = _digest(cls._approval_material(record))
        raw_status = str(record.get("status") or "blueprint_ready")
        if raw_status == "active":
            public_status = "active"
        elif raw_status == "cancelled":
            public_status = "cancelled"
        else:
            public_status = "draft"
        instructions = str(persona.get("agents_instructions") or persona.get("soul") or "")
        steps = list(draft_state.get("steps") or [])
        steps_stale = bool(draft_state.get("steps_stale", False))
        current_revision = int(record["revision"])
        raw_test_result = draft_state.get("latest_test_result") or test_run_record
        test_result = cls._build_draft_test_result(
            raw_test_result if isinstance(raw_test_result, Mapping) else None,
            current_revision=current_revision,
            owner_profile=owner_profile,
        )
        test_status = str(draft_state.get("test_status") or "untested")
        if test_result is not None and test_result["stale_for_current_revision"]:
            if test_status == "passed":
                test_status = "stale"
        payload = {
            "draft_id": str(record["id"]),
            "revision": current_revision,
            "name": str(spec.get("name") or ""),
            "description": str(spec.get("purpose") or record.get("intent") or ""),
            "instructions": instructions,
            "steps": steps,
            "steps_stale": steps_stale,
            "needs_rebuild": steps_stale,
            "source_agent_id": draft_state.get("source_agent_id"),
            "target_profile_id": str(record["target_profile_id"]),
            "agent_id": str(record["target_profile_id"]) if public_status == "active" else None,
            "status": public_status,
            "canonical_digest": canonical_digest,
            "approved_digest": approval.get("canonical_digest")
            or draft_state.get("approved_digest"),
            "snapshot_id": draft_state.get("snapshot_id"),
            "permissions": {
                "requested_tools": list(tools.get("requested") or []),
                "mcp_servers": list(tools.get("mcp_servers") or []),
                "cron_enabled": False,
            },
            "test_status": test_status,
            "latest_test_run_id": draft_state.get("latest_test_run_id"),
            "latest_test_revision": draft_state.get("latest_test_revision"),
            "test_result": test_result,
            "created_at": str(record["created_at"]),
            "updated_at": str(record["updated_at"]),
        }
        return PersonalAgentDraftRecord.model_validate(payload).model_dump(mode="json")

    def _draft_key_waiters(self) -> dict[tuple[str, str], asyncio.Event]:
        waiters = getattr(self, "_personal_draft_key_waiters", None)
        if waiters is None:
            waiters = {}
            self._personal_draft_key_waiters = waiters
        return waiters

    async def create_personal_agent_draft(
        self,
        owner_agent_id: str,
        body: Mapping[str, Any],
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Draft a personal agent via genuine Agent Maker without activating it."""
        require_storage_growth()
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        owner_subject = self._draft_owner_subject(trusted_context)
        name = str(body.get("name") or "").strip()
        description = str(body.get("description") or "").strip()
        if not name:
            raise ServiceError("name is required", status=422, code="invalid_draft_name")
        if not description:
            raise ServiceError(
                "description is required", status=422, code="invalid_draft_description"
            )
        from_agent_id = str(body["from_agent_id"]).strip() if body.get("from_agent_id") else None
        idempotency_key = (
            str(body["idempotency_key"]).strip() if body.get("idempotency_key") else None
        )
        fingerprint = _digest(
            {
                "owner_subject": owner_subject,
                "name": name,
                "description": description,
                "instructions": body.get("instructions"),
                "from_agent_id": from_agent_id,
                "model_alias": body.get("model_alias"),
                "requested_tools": body.get("requested_tools"),
                "work_context_id": body.get("work_context_id") or "personal",
            }
        )
        key_hash: str | None = None
        reservation_id: str | None = None
        waiter_key: tuple[str, str] | None = None
        own_event: asyncio.Event | None = None
        waiters = self._draft_key_waiters()

        if idempotency_key:
            key_hash = self._key_hash(f"draft:{owner_agent_id}:{idempotency_key}")
            waiter_key = (str(owner_profile.resolve()), key_hash)
            for _attempt in range(8):
                candidate_reservation = uuid.uuid4().hex
                pending_record = {
                    "status": "pending",
                    "draft_id": None,
                    "fingerprint": fingerprint,
                    "owner_subject": owner_subject,
                    "reservation_id": candidate_reservation,
                    "created_at": iso(),
                }
                state, existing = self.repository.reserve_agent_draft_idempotency(
                    owner_profile, key_hash, pending_record
                )
                if state == "reserved":
                    reservation_id = candidate_reservation
                    own_event = asyncio.Event()
                    waiters[waiter_key] = own_event
                    break
                if existing.get("status") == "completed" and existing.get("draft_id"):
                    try:
                        return self.get_personal_agent_draft(
                            owner_agent_id, existing["draft_id"], trusted_context
                        )
                    except StoreError as exc:
                        if exc.code != "not_found":
                            raise
                elif existing.get("draft_id") and existing.get("status") is None:
                    # Legacy completed idempotency record without explicit status field.
                    return self.get_personal_agent_draft(
                        owner_agent_id, existing["draft_id"], trusted_context
                    )
                inflight = waiters.get(waiter_key)
                if inflight is not None:
                    await inflight.wait()
                    continue
                # Durable key recovery: no in-flight task exists in this process.
                recovered_bp = self.repository.find_agent_blueprint_by_draft_key(
                    owner_profile, key_hash
                )
                if recovered_bp is not None:
                    self._enforce_draft_owner(recovered_bp, trusted_context)
                    completed_key = {
                        "status": "completed",
                        "draft_id": recovered_bp["id"],
                        "fingerprint": fingerprint,
                        "owner_subject": owner_subject,
                        "reservation_id": existing.get("reservation_id"),
                        "completed_at": iso(),
                    }
                    self.repository.update_agent_draft_idempotency(
                        owner_profile,
                        key_hash,
                        completed_key,
                        expected_reservation_id=existing.get("reservation_id"),
                    )
                    return self._present_personal_draft(self._normalize_stored_record(recovered_bp))
                taken = self.repository.update_agent_draft_idempotency(
                    owner_profile,
                    key_hash,
                    pending_record,
                    expected_reservation_id=existing.get("reservation_id"),
                )
                if taken.get("reservation_id") == candidate_reservation:
                    reservation_id = candidate_reservation
                    own_event = asyncio.Event()
                    waiters[waiter_key] = own_event
                    break
            else:
                raise ServiceError(
                    "draft creation is already in progress for this idempotency key",
                    status=409,
                    code="draft_idempotency_conflict",
                )

        persisted_draft_id: str | None = None
        try:
            template_info = (
                self._read_source_agent_template(from_agent_id) if from_agent_id else None
            )
            explicit_instructions = (
                str(body["instructions"]).strip() if body.get("instructions") is not None else None
            )
            model_alias = body.get("model_alias") or (
                template_info["model_alias"] if template_info else None
            )
            if inherits_model(model_alias):
                model_alias = "default"
            if body.get("requested_tools") is not None:
                requested_tools = list(
                    dict.fromkeys(
                        str(item).strip() for item in body["requested_tools"] if str(item).strip()
                    )
                )
            elif template_info is not None:
                requested_tools = list(template_info["requested_tools"])
            else:
                requested_tools = []

            generated = await self._resolve_agent_maker_generator().generate_draft(
                name=name,
                description=description,
                instructions=explicit_instructions,
                model_alias=brain_model(self.agents.root_profile, model_alias),
                requested_tools=requested_tools,
                template_info=template_info,
            )
            instructions = str(generated["instructions"]).strip()
            soul = str(generated["soul"]).strip()
            steps = list(generated["steps"])

            spec = AgentBlueprintSpec.model_validate(
                {
                    "schema_version": 1,
                    "name": name,
                    "purpose": description,
                    "ownership": "personal",
                    "persona": {
                        "soul": soul,
                        "agents_instructions": instructions,
                    },
                    "model_slot": {
                        "alias": model_alias,
                        "reasoning_effort": "medium",
                    },
                    "memory": {
                        "policy": "context_isolated",
                        "seed_sources": [],
                    },
                    "skills": [],
                    "workspace": {"directories": []},
                    "tools": {
                        "requested": requested_tools,
                        "mcp_servers": [],
                    },
                    "automation": {"cron_enabled": False},
                    "budget": {"currency": "USD", "expected_cost": 0},
                    "acceptance": [],
                }
            ).model_dump(mode="json")
            work_context_id = str(body.get("work_context_id") or "personal")
            draft_state = {
                "kind": "personal_agent_draft",
                "owner_subject": owner_subject,
                "source_agent_id": from_agent_id,
                "idempotency_key_hash": key_hash,
                "steps": steps,
                "steps_stale": False,
                "test_status": "untested",
                "latest_test_run_id": None,
                "latest_test_revision": None,
                "snapshot_id": None,
                "approved_digest": None,
                "activation_idempotency_key": None,
            }
            created = self.create_agent_blueprint(
                owner_agent_id,
                {
                    "intent": description,
                    "work_context_id": work_context_id,
                    "blueprint": spec,
                },
                trusted_context,
                _draft_state=draft_state,
            )
            draft_id = created["id"]
            updated = self.repository.get_agent_blueprint(owner_profile, draft_id)
            persisted_draft_id = draft_id
            if idempotency_key and key_hash is not None:
                self.repository.update_agent_draft_idempotency(
                    owner_profile,
                    key_hash,
                    {
                        "status": "completed",
                        "draft_id": draft_id,
                        "fingerprint": fingerprint,
                        "owner_subject": owner_subject,
                        "reservation_id": reservation_id,
                        "completed_at": iso(),
                    },
                    expected_reservation_id=reservation_id,
                )
            return self._present_personal_draft(updated)
        except Exception:
            if (
                persisted_draft_id is None
                and idempotency_key
                and key_hash is not None
                and reservation_id is not None
            ):
                self.repository.release_agent_draft_idempotency(
                    owner_profile, key_hash, reservation_id=reservation_id
                )
            raise
        finally:
            if waiter_key is not None and own_event is not None:
                if waiters.get(waiter_key) is own_event:
                    waiters.pop(waiter_key, None)
                own_event.set()

    async def build_personal_agent_draft_operation(
        self,
        owner_agent_id: str,
        body: Mapping[str, Any],
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Build a personal draft and return the K1-compatible build operation envelope."""
        draft = await self.create_personal_agent_draft(owner_agent_id, body, trusted_context)
        return {
            "operation_id": f"op_build_{draft['draft_id']}",
            "status": "succeeded",
            "draft_id": draft["draft_id"],
            "revision": draft["revision"],
            "draft": draft,
        }

    def list_personal_agent_drafts(
        self,
        owner_agent_id: str,
        *,
        trusted_context: Any = None,
        limit: int = 50,
        cursor: str = "",
        include_active: bool = False,
    ) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        caller = self._draft_owner_subject(trusted_context)
        records = self.repository.list_agent_blueprints(owner_profile)
        drafts: list[dict[str, Any]] = []
        for raw in records:
            state = raw.get("draft_state")
            if not isinstance(state, Mapping) or state.get("kind") != "personal_agent_draft":
                continue
            stored_owner = str(state.get("owner_subject") or "").strip()
            if caller and stored_owner and caller != stored_owner:
                continue
            if not include_active and raw.get("status") in {"active", "cancelled"}:
                continue
            normalized = self._normalize_stored_record(raw)
            drafts.append(
                self._present_personal_draft(
                    normalized,
                    owner_profile=owner_profile,
                    test_run_record=self._load_draft_test_run_fallback(owner_profile, normalized),
                )
            )
        bounded_limit = max(1, min(100, int(limit or 50)))
        try:
            offset = max(0, int(cursor)) if str(cursor or "").strip() else 0
        except ValueError as exc:
            raise ServiceError("invalid cursor", status=422, code="invalid_cursor") from exc
        page = drafts[offset : offset + bounded_limit]
        next_cursor = str(offset + bounded_limit) if offset + bounded_limit < len(drafts) else ""
        return PersonalAgentDraftList.model_validate(
            {"items": page, "next_cursor": next_cursor}
        ).model_dump(mode="json")

    def get_personal_agent_draft(
        self,
        owner_agent_id: str,
        draft_id: str,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        stored = self.repository.get_agent_blueprint(owner_profile, draft_id)
        self._enforce_draft_owner(stored, trusted_context)
        normalized = self._normalize_stored_record(stored)
        if normalized.get("status") in {"active", "cancelled"}:
            raise ServiceError("agent draft not found", status=404, code="draft_not_found")
        return self._present_personal_draft(
            normalized,
            owner_profile=owner_profile,
            test_run_record=self._load_draft_test_run_fallback(owner_profile, normalized),
        )

    async def patch_personal_agent_draft(
        self,
        owner_agent_id: str,
        draft_id: str,
        body: Mapping[str, Any],
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        raw_revision = body.get("expected_revision")
        if raw_revision is None:
            raw_revision = body.get("revision")
        if raw_revision is None:
            raise ServiceError("expected_revision is required", status=422, code="invalid_revision")
        expected_revision = int(raw_revision)
        stored = self.repository.get_agent_blueprint(owner_profile, draft_id)
        self._enforce_draft_owner(stored, trusted_context)
        current = self._normalize_stored_record(stored)
        if current.get("status") not in {"requested", "blueprint_ready", "approved"}:
            raise ServiceError(
                "draft can no longer be edited",
                status=409,
                code="draft_not_editable",
            )
        if int(current.get("revision") or 0) != expected_revision:
            raise ServiceError(
                "draft revision conflict",
                status=409,
                code="draft_revision_conflict",
            )
        spec = dict(current.get("blueprint") or {})
        persona = dict(spec.get("persona") or {})
        tools = dict(spec.get("tools") or {})
        draft_state = dict(current.get("draft_state") or {})
        if not draft_state:
            draft_state = {
                "kind": "personal_agent_draft",
                "owner_subject": self._draft_owner_subject(trusted_context),
                "source_agent_id": None,
                "steps": [],
                "steps_stale": False,
                "test_status": "untested",
                "latest_test_run_id": None,
                "latest_test_revision": None,
                "snapshot_id": None,
                "approved_digest": None,
                "activation_idempotency_key": None,
            }
        old_description = str(spec.get("purpose") or current.get("intent") or "")
        description_changed = False
        if "name" in body and body["name"] is not None:
            new_name = str(body["name"]).strip()
            if not new_name:
                raise ServiceError("name must not be blank", status=422, code="invalid_draft_name")
            spec["name"] = new_name
        if "description" in body and body["description"] is not None:
            new_desc = str(body["description"]).strip()
            if not new_desc:
                raise ServiceError(
                    "description must not be blank", status=422, code="invalid_draft_description"
                )
            if new_desc != old_description:
                description_changed = True
            spec["purpose"] = new_desc
            current["intent"] = new_desc
        if "instructions" in body and body["instructions"] is not None:
            new_instructions = str(body["instructions"]).strip()
            persona["agents_instructions"] = new_instructions
            if not persona.get("soul"):
                persona["soul"] = new_instructions
        if "requested_tools" in body and body["requested_tools"] is not None:
            tools["requested"] = list(
                dict.fromkeys(
                    str(item).strip() for item in body["requested_tools"] if str(item).strip()
                )
            )
        if isinstance(body.get("config"), Mapping):
            if (
                body["config"].get("reasoning_effort") == "ultra"
                or body["config"].get("effort") == "ultra"
            ):
                raise ServiceError(
                    "ultra reasoning is unavailable",
                    status=422,
                    code="unsupported_reasoning_effort",
                )
            draft_state["config"] = dict(body["config"])
        spec["persona"] = persona
        spec["tools"] = tools
        validated_spec = AgentBlueprintSpec.model_validate(spec).model_dump(mode="json")

        rebuild_steps = bool(body.get("rebuild_steps", False))
        if body.get("steps") is not None:
            draft_state["steps"] = [
                self._normalize_step_input(item, index)
                for index, item in enumerate(body["steps"], start=1)
            ]
            draft_state["steps_stale"] = False
        elif rebuild_steps:
            model_alias = brain_model(
                self.agents.root_profile, (validated_spec.get("model_slot") or {}).get("alias")
            )
            draft_state["steps"] = await self._resolve_agent_maker_generator().rebuild_steps(
                name=validated_spec["name"],
                description=validated_spec["purpose"],
                instructions=validated_spec["persona"]["agents_instructions"],
                model_alias=model_alias,
                requested_tools=list(validated_spec["tools"]["requested"]),
                source_agent_id=draft_state.get("source_agent_id"),
            )
            draft_state["steps_stale"] = False
        elif description_changed:
            draft_state["steps_stale"] = True

        prev_test_status = str(draft_state.get("test_status") or "untested")
        draft_state["test_status"] = (
            "stale" if prev_test_status in {"passed", "failed", "running", "stale"} else "untested"
        )
        now = iso()
        record = {
            **current,
            "blueprint": validated_spec,
            "draft_state": draft_state,
            "revision": expected_revision + 1,
            "status": "blueprint_ready",
            "approval": None,
            "updated_at": now,
        }
        updated = self.repository.update_agent_blueprint(
            owner_profile,
            draft_id,
            expected_revision,
            record,
            expected_record=stored,
        )
        return self._present_personal_draft(
            updated,
            owner_profile=owner_profile,
            test_run_record=self._load_draft_test_run_fallback(owner_profile, updated),
        )

    @staticmethod
    def _present_test_run(
        record: Mapping[str, Any],
        *,
        current_revision: int | None = None,
        owner_profile: Path | None = None,
    ) -> dict[str, Any]:
        payload = dict(record)
        payload.pop("owner_subject", None)
        payload.pop("fingerprint", None)
        if current_revision is not None and int(payload.get("revision") or 0) != current_revision:
            payload["stale_for_current_revision"] = True
        redacted_output = _redact_test_evidence_text(
            str(payload.get("output") or ""),
            owner_profile=owner_profile,
            max_len=20_000,
        )
        redacted_checks: list[dict[str, Any]] = []
        for item in payload.get("checks") or []:
            if not isinstance(item, Mapping):
                continue
            redacted = _redact_test_check(item, owner_profile=owner_profile)
            if redacted is not None:
                redacted_checks.append(redacted)
        redacted_checks = redacted_checks[:64]
        redacted_observed_tools = _redact_test_tool_list(
            payload.get("observed_tools"),
            owner_profile=owner_profile,
        )
        redacted_blocked_tools = _redact_test_tool_list(
            payload.get("blocked_tools"),
            owner_profile=owner_profile,
        )
        payload["output"] = redacted_output
        payload["checks"] = redacted_checks
        payload["observed_tools"] = redacted_observed_tools
        payload["blocked_tools"] = redacted_blocked_tools
        payload["operation_id"] = str(payload["run_id"])
        payload["result"] = {
            "run_id": str(payload["run_id"]),
            "target": str(payload.get("target") or ""),
            "target_id": str(payload.get("target_id") or ""),
            "revision": int(payload["revision"]),
            "outcome": str(payload["outcome"]),
            "checks": redacted_checks,
            "output": redacted_output,
            "output_preview": redacted_output[:_TEST_PREVIEW_MAX_LEN],
            "observed_tools": redacted_observed_tools,
            "blocked_tools": redacted_blocked_tools,
            "stale_for_current_revision": bool(payload.get("stale_for_current_revision", False)),
        }
        return PersonalAgentTestRun.model_validate(payload).model_dump(mode="json")

    async def _run_safe_agent_test(
        self,
        *,
        owner_profile: Path,
        owner_subject: str,
        target: str,
        target_id: str,
        revision: int,
        name: str,
        instructions: str,
        requested_tools: list[str],
        allowed_tools: list[str] | None,
        prompt_input: str,
        idempotency_key: str,
        timeout_seconds: int,
        max_turns: int,
        model_alias: str | None = None,
        test_model: str | None = None,
        soul: str = "",
        steps: list[dict[str, Any]] | None = None,
        profile_id_for_runtime: str | None = None,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        key_hash = self._key_hash(f"test:{target}:{target_id}:{idempotency_key}")
        trusted_ceiling = self._trusted_allowed_tools(trusted_context)
        fingerprint = _digest(
            {
                "owner_subject": owner_subject,
                "target": target,
                "target_id": target_id,
                "revision": revision,
                "input": prompt_input,
                **({"model_alias": test_model} if test_model else {}),
                "allowed_tools": allowed_tools,
                "trusted_allowed_tools": sorted(trusted_ceiling),
            }
        )
        existing = self.repository.get_agent_test_run_by_key(owner_profile, key_hash)
        if existing is not None:
            index_record, run_record = existing
            if index_record.get("fingerprint") != fingerprint:
                raise ServiceError(
                    "test idempotency key was reused for another request",
                    status=409,
                    code="test_idempotency_conflict",
                )
            return run_record

        run_id = f"atr_{uuid.uuid4().hex}"
        started_at = iso()
        initial_run = {
            "run_id": run_id,
            "target": target,
            "target_id": target_id,
            "revision": revision,
            "status": "running",
            "outcome": "pending",
            "checks": [],
            "output": "",
            "observed_tools": [],
            "blocked_tools": [],
            "stale_for_current_revision": False,
            "idempotency_key": idempotency_key,
            "error_code": None,
            "owner_subject": owner_subject,
            "started_at": started_at,
            "completed_at": None,
        }
        index_record = {
            "run_id": run_id,
            "fingerprint": fingerprint,
            "owner_subject": owner_subject,
        }
        created = self.repository.create_agent_test_run_index(
            owner_profile, key_hash, index_record, initial_run
        )
        if created["run_id"] != run_id:
            return created

        # Untrusted request-body allowed_tools may only narrow verified trusted permissions.
        if allowed_tools is not None:
            narrowed = {str(t).strip() for t in allowed_tools if str(t).strip()}
            caller_ceiling = trusted_ceiling & narrowed
        else:
            caller_ceiling = set(trusted_ceiling)
        step_tools = [
            str(step.get("tool") or "").strip()
            for step in (steps or [])
            if isinstance(step, Mapping) and str(step.get("tool") or "").strip()
        ]
        all_required_tools = list(dict.fromkeys([*requested_tools, *step_tools]))
        checks: list[dict[str, Any]] = []
        blocked_tools: list[str] = []
        effective_tools: list[str] = []
        for tool in all_required_tools:
            if tool not in caller_ceiling:
                blocked_tools.append(tool)
                checks.append(
                    {
                        "name": f"permission:{tool}",
                        "status": "blocked",
                        "reason": f"tool '{tool}' is not authorized by current trusted permissions",
                        "tool": tool,
                    }
                )
            elif self._is_write_side_effect_tool(tool):
                blocked_tools.append(tool)
                checks.append(
                    {
                        "name": f"write_guard:{tool}",
                        "status": "blocked",
                        "reason": f"external write tool '{tool}' is blocked during safe test",
                        "tool": tool,
                    }
                )
            else:
                effective_tools.append(tool)

        executor = self._resolve_agent_test_executor()
        observed_tools: list[str] = []
        output_text = ""
        exec_status = "completed"
        error_code: str | None = None
        exec_error_reason = ""
        try:
            if isinstance(executor, ModelBackedAgentTestExecutor):
                execution = await asyncio.wait_for(
                    executor.execute(
                        target=target,
                        target_id=target_id,
                        revision=revision,
                        name=name,
                        instructions=instructions,
                        prompt=prompt_input,
                        allowed_tools=tuple(effective_tools),
                        max_turns=max_turns,
                        timeout_seconds=float(timeout_seconds),
                        run_id=run_id,
                        model_alias=model_alias,
                        soul=soul,
                        steps=tuple(steps or ()),
                        blocked_tools=tuple(
                            _redact_test_tool_list(blocked_tools, owner_profile=owner_profile)
                        ),
                    ),
                    timeout=max(0.1, float(timeout_seconds)),
                )
            else:
                execution = await asyncio.wait_for(
                    executor.execute(
                        target=target,
                        target_id=target_id,
                        revision=revision,
                        name=name,
                        instructions=instructions,
                        prompt=prompt_input,
                        allowed_tools=tuple(effective_tools),
                        max_turns=max_turns,
                        timeout_seconds=float(timeout_seconds),
                        run_id=run_id,
                    ),
                    timeout=max(0.1, float(timeout_seconds)),
                )
            output_text = str(getattr(execution, "response", "") or "")
            observed_tools = list(
                dict.fromkeys(str(t) for t in getattr(execution, "observed_tools", ()) if t)
            )
            exec_status = str(getattr(execution, "terminal_status", "completed") or "completed")
            error_code = getattr(execution, "error_code", None)
            exec_error_reason = str(getattr(execution, "error_reason", "") or "")
        except TimeoutError:
            exec_status = "timed_out"
            error_code = "test_timeout"
            exec_error_reason = "safe test execution timed out"
        except Exception:
            exec_status = "failed"
            error_code = "test_execution_failed"
            exec_error_reason = "safe test execution failed"

        effective_set = set(effective_tools)
        unauthorized_observed = [t for t in observed_tools if t not in effective_set]
        write_observed = [t for t in observed_tools if self._is_write_side_effect_tool(t)]
        for tool in unauthorized_observed:
            if tool not in blocked_tools:
                blocked_tools.append(tool)
            checks.append(
                {
                    "name": f"observed_permission:{tool}",
                    "status": "blocked",
                    "reason": f"tool '{tool}' attempted outside authorized permissions",
                    "tool": tool,
                }
            )
        for tool in write_observed:
            if tool not in blocked_tools:
                blocked_tools.append(tool)
            checks.append(
                {
                    "name": f"observed_write_guard:{tool}",
                    "status": "blocked",
                    "reason": f"external write tool '{tool}' attempted during safe test",
                    "tool": tool,
                }
            )
        if isinstance(executor, ModelBackedAgentTestExecutor):
            # Text-only inference does not execute tools; never fabricate a pass for them.
            for tool in effective_tools:
                if tool not in blocked_tools:
                    blocked_tools.append(tool)
                checks.append(
                    {
                        "name": f"tool_execution:{tool}",
                        "status": "blocked",
                        "reason": (
                            f"read-only tool '{tool}' was not executed by text-only test inference"
                        ),
                        "tool": tool,
                    }
                )
        else:
            observed_set = set(observed_tools)
            for tool in effective_tools:
                if tool not in observed_set:
                    checks.append(
                        {
                            "name": f"tool_execution:{tool}",
                            "status": "failed",
                            "reason": f"authorized tool '{tool}' was not executed during test",
                            "tool": tool,
                        }
                    )

        has_blocked_write = bool(write_observed) or any(
            item["name"].startswith("write_guard:") for item in checks
        )
        if exec_status == "completed":
            checks.append(
                {
                    "name": "execution_completed",
                    "status": "passed",
                    "reason": "",
                    "tool": None,
                }
            )
            checks.append(
                {
                    "name": "write_side_effect_guard",
                    "status": "blocked" if has_blocked_write else "passed",
                    "reason": (
                        "external write side effects were blocked"
                        if has_blocked_write
                        else "no external write side effects"
                    ),
                    "tool": None,
                }
            )
            checks.append(
                {
                    "name": "output_present",
                    "status": "passed" if bool(output_text.strip()) else "failed",
                    "reason": ""
                    if output_text.strip()
                    else "test run produced no displayable output",
                    "tool": None,
                }
            )
        else:
            if not error_code:
                error_code = "test_execution_failed"
            checks.append(
                {
                    "name": "execution_completed",
                    "status": "failed",
                    "reason": exec_error_reason or f"execution status: {exec_status}",
                    "tool": None,
                }
            )
            if has_blocked_write:
                checks.append(
                    {
                        "name": "write_side_effect_guard",
                        "status": "blocked",
                        "reason": "external write side effects were blocked",
                        "tool": None,
                    }
                )
            checks.append(
                {
                    "name": "output_present",
                    "status": "failed",
                    "reason": "execution did not complete",
                    "tool": None,
                }
            )

        all_passed = (
            exec_status == "completed"
            and bool(checks)
            and all(item["status"] == "passed" for item in checks)
        )
        outcome = "passed" if all_passed else "failed"
        run_status = "succeeded" if exec_status == "completed" else "failed"
        redacted_output = _redact_test_evidence_text(
            output_text, owner_profile=owner_profile, max_len=20_000
        )
        redacted_checks = [
            redacted
            for item in checks
            if (redacted := _redact_test_check(item, owner_profile=owner_profile)) is not None
        ][:64]
        redacted_observed_tools = _redact_test_tool_list(
            observed_tools,
            owner_profile=owner_profile,
        )
        redacted_blocked_tools = _redact_test_tool_list(
            blocked_tools,
            owner_profile=owner_profile,
        )
        completed_run = {
            **initial_run,
            "status": run_status,
            "outcome": outcome,
            "checks": redacted_checks,
            "output": redacted_output,
            "observed_tools": redacted_observed_tools,
            "blocked_tools": redacted_blocked_tools,
            "error_code": error_code,
            "completed_at": iso(),
        }
        self.repository.write_agent_test_run(owner_profile, run_id, completed_run)
        return completed_run

    async def test_personal_agent_draft(
        self,
        owner_agent_id: str,
        draft_id: str,
        body: Mapping[str, Any],
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Run a versioned, read-only safe test against a personal agent draft."""
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        owner_subject = self._draft_owner_subject(trusted_context)
        raw_revision = body.get("expected_revision")
        if raw_revision is None:
            raw_revision = body.get("revision")
        if raw_revision is None:
            raise ServiceError("expected_revision is required", status=422, code="invalid_revision")
        expected_revision = int(raw_revision)
        idempotency_key = (
            str(body.get("idempotency_key") or "").strip() or f"auto-{uuid.uuid4().hex}"
        )
        prompt_input = str(body["input"])
        allowed_tools = (
            list(body["allowed_tools"]) if body.get("allowed_tools") is not None else None
        )
        stored = self.repository.get_agent_blueprint(owner_profile, draft_id)
        self._enforce_draft_owner(stored, trusted_context)
        current = self._normalize_stored_record(stored)

        test_model = body.get("model_alias")
        key_hash = self._key_hash(f"test:draft:{draft_id}:{idempotency_key}")
        trusted_ceiling = self._trusted_allowed_tools(trusted_context)
        existing = self.repository.get_agent_test_run_by_key(owner_profile, key_hash)
        if existing is not None:
            index_record, run_record = existing
            expected_fp = _digest(
                {
                    "owner_subject": owner_subject,
                    "target": "draft",
                    "target_id": draft_id,
                    "revision": expected_revision,
                    "input": prompt_input,
                    **({"model_alias": test_model} if test_model else {}),
                    "allowed_tools": allowed_tools,
                    "trusted_allowed_tools": sorted(trusted_ceiling),
                }
            )
            if index_record.get("fingerprint") != expected_fp:
                raise ServiceError(
                    "test idempotency key was reused for another request",
                    status=409,
                    code="test_idempotency_conflict",
                )
            return self._present_test_run(
                run_record,
                current_revision=int(current["revision"]),
                owner_profile=owner_profile,
            )

        if int(current.get("revision") or 0) != expected_revision:
            raise ServiceError(
                "draft revision conflict",
                status=409,
                code="draft_revision_conflict",
            )
        draft_state = dict(current.get("draft_state") or {})
        if draft_state.get("steps_stale"):
            raise ServiceError(
                "rebuild draft steps after editing description before testing",
                status=422,
                code="rebuild_required",
            )
        spec = dict(current.get("blueprint") or {})
        requested_tools = list((spec.get("tools") or {}).get("requested") or [])
        persona = dict(spec.get("persona") or {})
        model_alias = brain_model(
            self.agents.root_profile, test_model, (spec.get("model_slot") or {}).get("alias")
        )
        completed_run = await self._run_safe_agent_test(
            owner_profile=owner_profile,
            owner_subject=owner_subject,
            target="draft",
            target_id=draft_id,
            revision=expected_revision,
            name=str(spec.get("name") or draft_id),
            instructions=str(persona.get("agents_instructions") or ""),
            requested_tools=requested_tools,
            allowed_tools=allowed_tools,
            prompt_input=prompt_input,
            idempotency_key=idempotency_key,
            timeout_seconds=int(body.get("timeout_seconds") or 60),
            max_turns=int(body.get("max_turns") or 4),
            model_alias=model_alias,
            test_model=test_model,
            soul=str(persona.get("soul") or ""),
            steps=list(draft_state.get("steps") or []),
            profile_id_for_runtime=None,
            trusted_context=trusted_context,
        )

        latest = self.repository.get_agent_blueprint(owner_profile, draft_id)
        latest_revision = int(latest.get("revision") or 0)
        if latest_revision == expected_revision:
            latest_state = dict(latest.get("draft_state") or {})
            latest_state["test_status"] = completed_run["outcome"]
            latest_state["latest_test_run_id"] = completed_run["run_id"]
            latest_state["latest_test_revision"] = expected_revision
            latest_state["latest_test_result"] = self._build_draft_test_result(
                completed_run,
                current_revision=expected_revision,
                owner_profile=owner_profile,
            )
            try:
                self.repository.update_agent_blueprint(
                    owner_profile,
                    draft_id,
                    expected_revision,
                    {**latest, "draft_state": latest_state, "updated_at": iso()},
                    expected_record=latest,
                )
            except Exception:
                latest = self.repository.get_agent_blueprint(owner_profile, draft_id)
                latest_revision = int(latest.get("revision") or 0)
        return self._present_test_run(
            completed_run,
            current_revision=latest_revision,
            owner_profile=owner_profile,
        )

    async def test_personal_agent_profile(
        self,
        owner_agent_id: str,
        agent_id: str,
        body: Mapping[str, Any],
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Run a versioned, read-only safe test against a saved personal profile."""
        from contextlib import nullcontext

        from ..repositories.custom_page_locks import lifecycle_gate

        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        owner_subject = self._draft_owner_subject(trusted_context)
        trusted_ceiling = self._trusted_allowed_tools(trusted_context)
        gate_factory = (
            (lambda: nullcontext())
            if self._is_brain(agent_id)
            else (lambda: lifecycle_gate(self.repository.data_dir, agent_id))
        )

        with gate_factory(), self.repository._lock:
            profile = self._agent_profile_path(agent_id)
            if profile.is_symlink() or not profile.is_dir():
                raise ServiceError("agent not found", status=404, code="not_found")
            metadata_path = profile / "agent.json"
            metadata: dict[str, Any] = {}
            if metadata_path.is_file() and not metadata_path.is_symlink():
                try:
                    loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, Mapping):
                        metadata = dict(loaded)
                except (OSError, json.JSONDecodeError):
                    metadata = {}
            stored_owner = str(metadata.get("owner_subject") or "").strip()
            if owner_subject and stored_owner and owner_subject != stored_owner:
                raise ServiceError(
                    "agent belongs to another owner", status=403, code="agent_owner_forbidden"
                )
            initial_identity = self._profile_identity(profile, metadata)
            current_revision = max(1, int(metadata.get("revision") or 1))
            raw_revision = body.get("expected_revision")
            if raw_revision is None:
                raw_revision = body.get("revision")
            expected_revision = int(raw_revision or current_revision)
            idempotency_key = (
                str(body.get("idempotency_key") or "").strip() or f"auto-{uuid.uuid4().hex}"
            )
            prompt_input = str(body["input"])
            allowed_tools = (
                list(body["allowed_tools"]) if body.get("allowed_tools") is not None else None
            )

            key_hash = self._key_hash(f"test:mine:{agent_id}:{idempotency_key}")
            existing = self.repository.get_agent_test_run_by_key(owner_profile, key_hash)
            if existing is not None:
                index_record, run_record = existing
                expected_fp = _digest(
                    {
                        "owner_subject": owner_subject,
                        "target": "mine",
                        "target_id": agent_id,
                        "revision": expected_revision,
                        "input": prompt_input,
                        "allowed_tools": allowed_tools,
                        "trusted_allowed_tools": sorted(trusted_ceiling),
                    }
                )
                if index_record.get("fingerprint") != expected_fp:
                    raise ServiceError(
                        "test idempotency key was reused for another request",
                        status=409,
                        code="test_idempotency_conflict",
                    )
                return self._present_test_run(
                    run_record,
                    current_revision=current_revision,
                    owner_profile=owner_profile,
                )

            if current_revision != expected_revision:
                raise ServiceError(
                    "agent revision conflict",
                    status=409,
                    code="agent_revision_conflict",
                )
            template_info = self._read_source_agent_template(agent_id)

        completed_run = await self._run_safe_agent_test(
            owner_profile=owner_profile,
            owner_subject=owner_subject,
            target="mine",
            target_id=agent_id,
            revision=expected_revision,
            name=template_info["display_name"],
            instructions=template_info["instructions"],
            requested_tools=template_info["requested_tools"],
            allowed_tools=allowed_tools,
            prompt_input=prompt_input,
            idempotency_key=idempotency_key,
            timeout_seconds=int(body.get("timeout_seconds") or 60),
            max_turns=int(body.get("max_turns") or 4),
            model_alias=template_info["model_alias"],
            soul=template_info["soul"],
            steps=list(template_info.get("steps") or []),
            profile_id_for_runtime=agent_id,
            trusted_context=trusted_context,
        )

        stale_due_to_lifecycle = False
        latest_revision: int | None = None
        with gate_factory(), self.repository._lock:
            if (
                profile.is_symlink()
                or not profile.is_dir()
                or metadata_path.is_symlink()
                or not metadata_path.is_file()
            ):
                stale_due_to_lifecycle = True
            else:
                latest_meta: dict[str, Any] = {}
                try:
                    loaded_latest = json.loads(metadata_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_latest, Mapping):
                        latest_meta = dict(loaded_latest)
                except (OSError, json.JSONDecodeError):
                    latest_meta = {}
                latest_identity = self._profile_identity(profile, latest_meta)
                latest_revision = max(1, int(latest_meta.get("revision") or 1))
                if latest_identity != initial_identity:
                    stale_due_to_lifecycle = True
                elif latest_revision == expected_revision:
                    latest_meta["revision"] = latest_revision
                    latest_meta["test_status"] = completed_run["outcome"]
                    latest_meta["latest_test_run_id"] = completed_run["run_id"]
                    latest_meta["latest_test_revision"] = expected_revision
                    self.repository.atomic_json(metadata_path, latest_meta)
                    self._cache.invalidate("agents")
        presented = self._present_test_run(
            completed_run,
            current_revision=latest_revision,
            owner_profile=owner_profile,
        )
        if stale_due_to_lifecycle:
            presented["stale_for_current_revision"] = True
        return presented

    def get_personal_agent_operation(
        self,
        owner_agent_id: str,
        operation_id: str,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Read a K1-compatible operation state for a draft build or test run."""
        op_id = str(operation_id or "").strip()
        if op_id.startswith("atr_"):
            run = self.get_personal_agent_test_run(owner_agent_id, op_id, trusted_context)
            return {
                "operation_id": run["run_id"],
                "status": run["status"],
                "revision": run["revision"],
                "result": run["result"],
                "error_code": run.get("error_code") or "",
                "error_message": "",
            }
        if op_id.startswith("op_build_"):
            draft_id = op_id[len("op_build_") :]
            draft = self.get_personal_agent_draft(owner_agent_id, draft_id, trusted_context)
            return {
                "operation_id": op_id,
                "status": "succeeded",
                "draft_id": draft["draft_id"],
                "revision": draft["revision"],
                "result": draft,
            }
        raise ServiceError("operation not found", status=404, code="not_found")

    def get_personal_agent_test_run(
        self,
        owner_agent_id: str,
        run_id: str,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        record = self.repository.get_agent_test_run(owner_profile, run_id)
        self._enforce_draft_owner(record, trusted_context, code="test_run_owner_forbidden")
        current_revision: int | None = None
        if record.get("target") == "draft":
            try:
                draft = self.repository.get_agent_blueprint(owner_profile, record["target_id"])
                current_revision = int(draft.get("revision") or 0)
            except Exception:
                current_revision = None
        elif record.get("target") == "mine":
            profile = self._agent_profile_path(str(record["target_id"]))
            metadata_path = profile / "agent.json"
            if metadata_path.is_file():
                try:
                    meta = json.loads(metadata_path.read_text(encoding="utf-8"))
                    if isinstance(meta, Mapping):
                        current_revision = max(1, int(meta.get("revision") or 1))
                except (OSError, json.JSONDecodeError):
                    current_revision = None
        return self._present_test_run(
            record,
            current_revision=current_revision,
            owner_profile=owner_profile,
        )

    @staticmethod
    def _read_profile_metadata(profile: Path) -> dict[str, Any] | None:
        if profile.is_symlink() or not profile.is_dir():
            return None
        metadata_path = profile / "agent.json"
        if metadata_path.is_symlink() or not metadata_path.is_file():
            return None
        try:
            loaded = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return dict(loaded) if isinstance(loaded, Mapping) else None

    @staticmethod
    def _profile_matches_activated_provenance(
        meta: Mapping[str, Any] | None,
        *,
        draft_id: str,
        expected_revision: int,
        canonical_digest: str,
        snapshot_id: str,
        subject: str,
        expected_instance_id: str | None = None,
    ) -> bool:
        if not isinstance(meta, Mapping):
            return False
        if (
            meta.get("source_draft_id") != draft_id
            or int(meta.get("source_draft_revision") or 0) != expected_revision
            or meta.get("approved_digest") != canonical_digest
            or meta.get("snapshot_id") != snapshot_id
            or meta.get("owner_subject") != subject
        ):
            return False
        if expected_instance_id:
            if str(meta.get("profile_instance_id") or "").strip() != expected_instance_id:
                return False
        return True

    @staticmethod
    def _profile_belongs_to_draft_for_repair(
        meta: Mapping[str, Any] | None,
        *,
        draft_id: str,
        expected_revision: int,
        expected_instance_id: str | None = None,
    ) -> bool:
        if not isinstance(meta, Mapping):
            return False
        if expected_instance_id:
            if str(meta.get("profile_instance_id") or "").strip() != expected_instance_id:
                return False
        matches_blueprint = (
            meta.get("blueprint_id") == draft_id
            and int(meta.get("blueprint_revision") or 0) == expected_revision
        )
        matches_source_draft = (
            meta.get("source_draft_id") == draft_id
            and int(meta.get("source_draft_revision") or 0) == expected_revision
        )
        return matches_blueprint or matches_source_draft

    def _is_active_profile_complete(
        self,
        profile: Path,
        *,
        draft_id: str,
        expected_revision: int,
        canonical_digest: str,
        snapshot_id: str,
        subject: str,
        steps: list[dict[str, Any]],
        expected_instance_id: str | None = None,
    ) -> bool:
        if profile.is_symlink() or not profile.is_dir():
            return False
        metadata_path = profile / "agent.json"
        config_path = profile / "config.yaml"
        if (
            metadata_path.is_symlink()
            or not metadata_path.is_file()
            or config_path.is_symlink()
            or not config_path.is_file()
        ):
            return False
        try:
            meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except (OSError, json.JSONDecodeError, yaml.YAMLError):
            return False
        if not isinstance(meta, Mapping) or not isinstance(config, Mapping):
            return False
        if (
            expected_instance_id
            and str(meta.get("profile_instance_id") or "").strip() != expected_instance_id
        ):
            return False
        xnobrain = config.get("xnobrain") if isinstance(config.get("xnobrain"), Mapping) else {}
        cron = config.get("cron") if isinstance(config.get("cron"), Mapping) else {}
        mcp = config.get("mcp") if isinstance(config.get("mcp"), Mapping) else {}
        if (
            meta.get("status") != "active"
            or meta.get("paused") is not False
            or meta.get("source_draft_id") != draft_id
            or int(meta.get("source_draft_revision") or 0) != expected_revision
            or meta.get("approved_digest") != canonical_digest
            or meta.get("snapshot_id") != snapshot_id
            or meta.get("owner_subject") != subject
            or xnobrain.get("lifecycle") != "active"
            or xnobrain.get("paused") is not False
            or bool(cron.get("enabled"))
            or bool(mcp.get("enabled"))
        ):
            return False
        if steps:
            steps_path = profile / "workspace" / "steps.json"
            if steps_path.is_symlink() or not steps_path.is_file():
                return False
            expected_bytes = self._serialize_steps_file(steps)
            try:
                if steps_path.read_bytes() != expected_bytes:
                    return False
            except OSError:
                return False
        return True

    def _verify_complete_activation(
        self,
        *,
        owner_profile: Path,
        profile: Path,
        agent_id: str,
        draft_id: str,
        expected_revision: int,
        canonical_digest: str,
        snapshot_id: str,
        subject: str,
        steps: list[dict[str, Any]],
        expected_instance_id: str | None = None,
    ) -> dict[str, Any]:
        bp = self.repository.get_agent_blueprint(owner_profile, draft_id)
        bp_state = bp.get("draft_state") if isinstance(bp.get("draft_state"), Mapping) else {}
        activation_op = bp.get("activation") if isinstance(bp.get("activation"), Mapping) else {}
        if (
            bp.get("status") != "active"
            or not activation_op.get("completed_at")
            or bp_state.get("snapshot_id") != snapshot_id
            or bp_state.get("approved_digest") != canonical_digest
            or not bp_state.get("activation_completed_at")
        ):
            raise ServiceError(
                "personal agent activation blueprint state is incomplete",
                status=500,
                code="activation_incomplete",
            )
        try:
            snap = self.repository.get_agent_snapshot(owner_profile, snapshot_id)
        except Exception as exc:
            raise ServiceError(
                "personal agent activation snapshot is missing",
                status=500,
                code="activation_incomplete",
            ) from exc
        if (
            snap.get("approved_digest") != canonical_digest
            or snap.get("agent_id") != agent_id
            or snap.get("draft_id") != draft_id
        ):
            raise ServiceError(
                "personal agent activation snapshot verification failed",
                status=500,
                code="activation_incomplete",
            )
        if not self._is_active_profile_complete(
            profile,
            draft_id=draft_id,
            expected_revision=expected_revision,
            canonical_digest=canonical_digest,
            snapshot_id=snapshot_id,
            subject=subject,
            steps=steps,
            expected_instance_id=expected_instance_id,
        ):
            raise ServiceError(
                "personal agent activation profile verification failed",
                status=500,
                code="activation_incomplete",
            )
        return json.loads((profile / "agent.json").read_text(encoding="utf-8"))

    def activate_personal_agent_draft(
        self,
        owner_agent_id: str,
        draft_id: str,
        body: Mapping[str, Any],
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Activate a personal agent draft idempotently, recovering from interruptions
        and recording an immutable approved snapshot."""
        from ..repositories.custom_page_locks import lifecycle_gate

        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        subject = self._draft_owner_subject(trusted_context) or "local:personal"
        raw_revision = body.get("expected_revision")
        if raw_revision is None:
            raw_revision = body.get("revision")
        if raw_revision is None:
            raise ServiceError("expected_revision is required", status=422, code="invalid_revision")
        expected_revision = int(raw_revision)
        idempotency_key = (
            str(body.get("idempotency_key") or "").strip() or f"auto-{uuid.uuid4().hex}"
        )
        stored = self.repository.get_agent_blueprint(owner_profile, draft_id)
        self._enforce_draft_owner(stored, trusted_context)
        current = self._normalize_stored_record(stored)
        target_profile_id = str(current["target_profile_id"])

        with lifecycle_gate(self.repository.data_dir, target_profile_id):
            stored = self.repository.get_agent_blueprint(owner_profile, draft_id)
            self._enforce_draft_owner(stored, trusted_context)
            current = self._normalize_stored_record(stored)
            draft_state = dict(current.get("draft_state") or {})
            steps = self._record_steps(current)
            canonical_digest = _digest(self._approval_material(current))

            if int(current.get("revision") or 0) != expected_revision:
                raise ServiceError(
                    "draft revision conflict",
                    status=409,
                    code="draft_revision_conflict",
                )

            existing_key = draft_state.get("activation_idempotency_key")
            stored_owner = str(draft_state.get("owner_subject") or "").strip()
            caller_subject = self._draft_owner_subject(trusted_context)
            if (
                existing_key
                and existing_key != idempotency_key
                and stored_owner
                and caller_subject != stored_owner
            ):
                raise ServiceError(
                    "resource belongs to another owner",
                    status=403,
                    code="draft_owner_forbidden",
                )
            effective_activation_key = existing_key or idempotency_key

            snapshot_id = (
                "asnp_"
                + hashlib.sha256(
                    f"{draft_id}:{expected_revision}:{canonical_digest}".encode()
                ).hexdigest()[:32]
            )
            profile = self.repository.profile_path(target_profile_id)
            spec = dict(current.get("blueprint") or {})
            permissions = {
                "requested_tools": list((spec.get("tools") or {}).get("requested") or []),
                "mcp_servers": list((spec.get("tools") or {}).get("mcp_servers") or []),
                "cron_enabled": False,
            }

            recorded_instance_id = (
                str(draft_state.get("activated_profile_instance_id") or "").strip() or None
            )

            if current.get("status") == "active":
                try:
                    existing_snap = self.repository.get_agent_snapshot(owner_profile, snapshot_id)
                except Exception:
                    existing_snap = None
                snapshot_valid = (
                    existing_snap is not None
                    and existing_snap.get("approved_digest") == canonical_digest
                    and existing_snap.get("agent_id") == target_profile_id
                    and draft_state.get("snapshot_id") == snapshot_id
                    and draft_state.get("approved_digest") == canonical_digest
                )
                profile_exists = profile.is_dir() and not profile.is_symlink()
                existing_meta = self._read_profile_metadata(profile) if profile_exists else None
                profile_complete = self._is_active_profile_complete(
                    profile,
                    draft_id=draft_id,
                    expected_revision=expected_revision,
                    canonical_digest=canonical_digest,
                    snapshot_id=snapshot_id,
                    subject=subject,
                    steps=steps,
                    expected_instance_id=recorded_instance_id,
                )
                # Distinguish completed activation from interrupted activation:
                # activation_completed_at is persisted only after profile files,
                # snapshot, and agent.json are written. If activation already
                # completed cleanly and the original profile is now missing or
                # replaced by a different profile with the same ID, fail closed
                # instead of returning a ghost 200 or rewriting the replacement.
                activation_completed = snapshot_valid and bool(
                    draft_state.get("activation_completed_at")
                )
                if activation_completed:
                    if not profile_exists or not self._profile_matches_activated_provenance(
                        existing_meta,
                        draft_id=draft_id,
                        expected_revision=expected_revision,
                        canonical_digest=canonical_digest,
                        snapshot_id=snapshot_id,
                        subject=subject,
                        expected_instance_id=recorded_instance_id,
                    ):
                        raise ServiceError(
                            "activated personal agent profile was deleted",
                            status=409,
                            code="activated_agent_deleted",
                        )
                    if profile_complete or (
                        existing_meta is not None
                        and existing_meta.get("status") == "active"
                        and existing_meta.get("paused") is False
                    ):
                        meta = existing_meta or {}
                        return {
                            "agent_id": target_profile_id,
                            "draft_id": draft_id,
                            "revision": max(1, int(meta.get("revision") or 1)),
                            "draft_revision": expected_revision,
                            "profile_instance_id": str(meta.get("profile_instance_id") or ""),
                            "canonical_digest": canonical_digest,
                            "approved_digest": draft_state.get("approved_digest")
                            or canonical_digest,
                            "snapshot_id": snapshot_id,
                            "test_status": str(draft_state.get("test_status") or "untested"),
                            "permissions": permissions,
                            "status": "active",
                            "already_activated": True,
                        }
                elif profile_exists and not self._profile_belongs_to_draft_for_repair(
                    existing_meta,
                    draft_id=draft_id,
                    expected_revision=expected_revision,
                    expected_instance_id=recorded_instance_id,
                ):
                    raise ServiceError(
                        "activated personal agent profile was deleted",
                        status=409,
                        code="activated_agent_deleted",
                    )
                # Otherwise fall through to repair missing snapshot, paused profile,
                # or incomplete metadata from an interrupted activation.

            if current.get("status") == "cancelled":
                raise ServiceError(
                    "cancelled draft cannot be activated",
                    status=409,
                    code="draft_not_activatable",
                )

            needs_reservation_write = False
            if not existing_key:
                draft_state["activation_idempotency_key"] = effective_activation_key
                needs_reservation_write = True
            if not recorded_instance_id and (
                current.get("status") in {"blueprint_ready", "approved"}
                or (current.get("status") == "scaffolding" and not profile.exists())
            ):
                recorded_instance_id = uuid.uuid4().hex
                draft_state["activated_profile_instance_id"] = recorded_instance_id
                needs_reservation_write = True
            if needs_reservation_write:
                stored = self.repository.update_agent_blueprint(
                    owner_profile,
                    draft_id,
                    expected_revision,
                    {**current, "draft_state": draft_state, "updated_at": iso()},
                    expected_record=stored,
                )
                current = self._normalize_stored_record(stored)

            lifecycle_base = {
                "expected_revision": expected_revision,
                "canonical_digest": canonical_digest,
            }
            if current.get("status") == "blueprint_ready":
                self.approve_agent_blueprint(
                    owner_agent_id,
                    draft_id,
                    {**lifecycle_base, "decision": "approve"},
                    subject,
                    approval_mode="auto",
                    _allow_personal_draft=True,
                )
                current = self._normalize_stored_record(
                    self.repository.get_agent_blueprint(owner_profile, draft_id)
                )
            if current.get("status") in {"approved", "scaffolding"}:
                if (
                    current.get("status") == "scaffolding"
                    and profile.is_dir()
                    and not profile.is_symlink()
                ):
                    scaffolding_meta = self._read_profile_metadata(profile)
                    if not self._profile_belongs_to_draft_for_repair(
                        scaffolding_meta,
                        draft_id=draft_id,
                        expected_revision=expected_revision,
                        expected_instance_id=recorded_instance_id,
                    ):
                        raise ServiceError(
                            "activated personal agent profile was deleted",
                            status=409,
                            code="activated_agent_deleted",
                        )
                self.scaffold_agent_blueprint(
                    owner_agent_id,
                    draft_id,
                    {
                        **lifecycle_base,
                        "decision": "scaffold",
                        "idempotency_key": f"draft-scaffold:{draft_id}:{expected_revision}",
                    },
                    subject,
                    _allow_personal_draft=True,
                    _expected_profile_instance_id=recorded_instance_id,
                )
                current = self._normalize_stored_record(
                    self.repository.get_agent_blueprint(owner_profile, draft_id)
                )
            if current.get("status") == "activating":
                if profile.is_dir() and not profile.is_symlink():
                    activating_meta = self._read_profile_metadata(profile)
                    if not self._profile_belongs_to_draft_for_repair(
                        activating_meta,
                        draft_id=draft_id,
                        expected_revision=expected_revision,
                        expected_instance_id=recorded_instance_id,
                    ):
                        raise ServiceError(
                            "activated personal agent profile was deleted",
                            status=409,
                            code="activated_agent_deleted",
                        )
                self._complete_activating_profile_files(profile)
                completed_at = iso()
                activation_op = {
                    **(current.get("activation") or {}),
                    "revision": expected_revision,
                    "canonical_digest": canonical_digest,
                    "idempotency_key": (current.get("activation") or {}).get("idempotency_key")
                    or f"draft-activate:{draft_id}:{expected_revision}",
                    "actor": (current.get("activation") or {}).get("actor") or subject,
                    "started_at": (current.get("activation") or {}).get("started_at")
                    or completed_at,
                    "completed_at": completed_at,
                    "active_profile_digest": self._active_profile_digest(profile),
                }
                stored = self.repository.get_agent_blueprint(owner_profile, draft_id)
                self.repository.update_agent_blueprint(
                    owner_profile,
                    draft_id,
                    expected_revision,
                    {
                        **stored,
                        "status": "active",
                        "activation": activation_op,
                        "updated_at": completed_at,
                    },
                    expected_record=stored,
                )
                current = self._normalize_stored_record(
                    self.repository.get_agent_blueprint(owner_profile, draft_id)
                )
            if current.get("status") in {
                "scaffolded",
                "certification_failed",
                "ready_to_activate",
            }:
                if profile.is_dir() and not profile.is_symlink():
                    scaffolded_meta = self._read_profile_metadata(profile)
                    if not self._profile_belongs_to_draft_for_repair(
                        scaffolded_meta,
                        draft_id=draft_id,
                        expected_revision=expected_revision,
                        expected_instance_id=recorded_instance_id,
                    ):
                        raise ServiceError(
                            "activated personal agent profile was deleted",
                            status=409,
                            code="activated_agent_deleted",
                        )
                self.activate_agent_blueprint(
                    owner_agent_id,
                    draft_id,
                    {
                        **lifecycle_base,
                        "decision": "activate",
                        "idempotency_key": f"draft-activate:{draft_id}:{expected_revision}",
                    },
                    subject,
                    trusted_context=trusted_context,
                    _allow_personal_draft=True,
                )
                current = self._normalize_stored_record(
                    self.repository.get_agent_blueprint(owner_profile, draft_id)
                )

            if current.get("status") != "active":
                raise ServiceError(
                    "personal agent draft did not reach active state",
                    status=500,
                    code="activation_incomplete",
                )

            # Repair profile active/unpaused state and persisted steps if interrupted,
            # only after verifying the target profile belongs to this draft.
            if profile.is_dir() and not profile.is_symlink():
                repair_meta = self._read_profile_metadata(profile)
                if not self._profile_belongs_to_draft_for_repair(
                    repair_meta,
                    draft_id=draft_id,
                    expected_revision=expected_revision,
                    expected_instance_id=recorded_instance_id,
                ):
                    raise ServiceError(
                        "activated personal agent profile was deleted",
                        status=409,
                        code="activated_agent_deleted",
                    )
            self._complete_activating_profile_files(profile)
            if steps:
                steps_path = profile / "workspace" / "steps.json"
                steps_path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
                self.repository.atomic_write(
                    steps_path, self._serialize_steps_file(steps), mode=0o640
                )

            agent_id = target_profile_id
            snapshot_record = {
                "snapshot_id": snapshot_id,
                "agent_id": agent_id,
                "draft_id": draft_id,
                "draft_revision": expected_revision,
                "approved_digest": canonical_digest,
                "name": str(spec.get("name") or ""),
                "description": str(spec.get("purpose") or ""),
                "instructions": str((spec.get("persona") or {}).get("agents_instructions") or ""),
                "steps": steps,
                "permissions": permissions,
                "files": self._generated_files(spec, steps=steps),
                "owner_subject": subject,
                "created_at": str((current.get("activation") or {}).get("completed_at") or iso()),
            }
            try:
                existing_snapshot = self.repository.get_agent_snapshot(owner_profile, snapshot_id)
            except Exception:
                existing_snapshot = None
            if existing_snapshot is not None:
                if (
                    existing_snapshot.get("approved_digest") != canonical_digest
                    or existing_snapshot.get("agent_id") != agent_id
                ):
                    raise ServiceError(
                        "agent snapshot already exists with different content",
                        status=409,
                        code="agent_snapshot_conflict",
                    )
            else:
                self.repository.write_agent_snapshot(owner_profile, snapshot_id, snapshot_record)

            metadata_path = profile / "agent.json"
            with self.repository._lock:
                meta = (
                    json.loads(metadata_path.read_text(encoding="utf-8"))
                    if metadata_path.is_file()
                    else {}
                )
                meta.update(
                    {
                        "status": "active",
                        "paused": False,
                        "revision": max(1, int(meta.get("revision") or 1)),
                        "profile_instance_id": str(
                            meta.get("profile_instance_id")
                            or recorded_instance_id
                            or uuid.uuid4().hex
                        ),
                        "test_status": str(draft_state.get("test_status") or "untested"),
                        "latest_test_run_id": draft_state.get("latest_test_run_id"),
                        "latest_test_revision": draft_state.get("latest_test_revision"),
                        "source_draft_id": draft_id,
                        "source_draft_revision": expected_revision,
                        "approved_digest": canonical_digest,
                        "snapshot_id": snapshot_id,
                        "owner_subject": subject,
                        "permissions": permissions,
                        "steps": steps,
                    }
                )
                self.repository.atomic_json(metadata_path, meta)
                if getattr(trusted_context, "subject", ""):
                    from .portability import PortabilityService

                    self.repository.atomic_json(
                        profile / ".community-profile-owner.json",
                        PortabilityService.owner_record(trusted_context),
                    )

            latest_stored = self.repository.get_agent_blueprint(owner_profile, draft_id)
            activation_completed_at = iso()
            next_draft_state = {
                **dict(latest_stored.get("draft_state") or {}),
                "snapshot_id": snapshot_id,
                "approved_digest": canonical_digest,
                "activated_profile_instance_id": str(meta.get("profile_instance_id") or ""),
                "activation_idempotency_key": effective_activation_key,
                "activation_completed_at": (
                    dict(latest_stored.get("draft_state") or {}).get("activation_completed_at")
                    or activation_completed_at
                ),
            }
            latest_activation = dict(latest_stored.get("activation") or {})
            if not latest_activation.get("completed_at"):
                latest_activation.update(
                    {
                        "revision": expected_revision,
                        "canonical_digest": canonical_digest,
                        "idempotency_key": latest_activation.get("idempotency_key")
                        or f"draft-activate:{draft_id}:{expected_revision}",
                        "actor": latest_activation.get("actor") or subject,
                        "started_at": latest_activation.get("started_at")
                        or activation_completed_at,
                        "completed_at": activation_completed_at,
                        "active_profile_digest": self._active_profile_digest(profile),
                    }
                )
            self.repository.update_agent_blueprint(
                owner_profile,
                draft_id,
                expected_revision,
                {
                    **latest_stored,
                    "status": "active",
                    "activation": latest_activation,
                    "draft_state": next_draft_state,
                    "updated_at": activation_completed_at,
                },
                expected_record=latest_stored,
            )
            verified_meta = self._verify_complete_activation(
                owner_profile=owner_profile,
                profile=profile,
                agent_id=agent_id,
                draft_id=draft_id,
                expected_revision=expected_revision,
                canonical_digest=canonical_digest,
                snapshot_id=snapshot_id,
                subject=subject,
                steps=steps,
                expected_instance_id=recorded_instance_id,
            )
            self.agents.sync_profiles_registry()
            self._cache.invalidate("agents")
            return {
                "agent_id": agent_id,
                "draft_id": draft_id,
                "revision": max(1, int(verified_meta.get("revision") or 1)),
                "draft_revision": expected_revision,
                "profile_instance_id": str(verified_meta.get("profile_instance_id") or ""),
                "canonical_digest": canonical_digest,
                "approved_digest": canonical_digest,
                "snapshot_id": snapshot_id,
                "test_status": str(next_draft_state.get("test_status") or "untested"),
                "permissions": permissions,
                "status": "active",
            }

    def get_personal_agent_snapshot(
        self,
        owner_agent_id: str,
        snapshot_id: str,
        trusted_context: Any = None,
    ) -> dict[str, Any]:
        """Read an immutable approved/activation snapshot independent of live profile edits."""
        owner_profile = self._blueprint_owner_profile(owner_agent_id)
        record = self.repository.get_agent_snapshot(owner_profile, snapshot_id)
        self._enforce_draft_owner(record, trusted_context, code="snapshot_owner_forbidden")
        public = dict(record)
        public.pop("owner_subject", None)
        return PersonalAgentSnapshotRecord.model_validate(public).model_dump(mode="json")
