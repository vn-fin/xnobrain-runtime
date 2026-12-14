"""Model-backed Agent Maker draft generation and constrained read-only test execution (R1)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from ..integrations.llm_router_support import (
    LLMRouterAPIError,
    brain_model,
)
from ..models.agent_blueprints import PersonalAgentStep
from .base import ServiceError

_AGENT_OUTPUT_TOKENS = 8192
_VALID_STEP_KINDS = frozenset({"analyze", "read", "reason", "format", "action"})
_SAFE_STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)

_AGENT_MAKER_SYSTEM_PROMPT = (
    "You are XNOBrain Agent Maker designing a personal specialist agent draft. "
    "Do not activate, deploy, or execute external actions. "
    "Return ONLY one valid JSON object with keys: "
    '"soul" (concise specialist persona string), '
    '"instructions" (clear operational instructions string), and '
    '"steps" (non-empty array of 2 to 12 ordered execution steps). '
    'Each step must be an object with "id" (slug like "step-1-analyze"), '
    '"title" (short title), "description" (concrete action for this specific agent), '
    '"tool" (exact tool name from requested_tools or null), and '
    '"kind" (one of "analyze", "read", "reason", "format", "action"). '
    "Only reference tools listed in requested_tools. "
    "If template context is provided, adapt from it without mutating the source template."
)

_AGENT_REBUILD_SYSTEM_PROMPT = (
    "You are XNOBrain Agent Maker rebuilding execution steps for an edited personal agent draft. "
    "Return ONLY one valid JSON object with key "
    '"steps" (non-empty array of 2 to 12 ordered execution steps) reflecting the updated '
    "name, description, instructions, and requested_tools. "
    'Each step must have "id", "title", "description", "tool" (string from requested_tools '
    'or null), and "kind" ("analyze", "read", "reason", "format", or "action").'
)


@dataclass(frozen=True)
class PersonalAgentTestExecution:
    """Result returned by constrained read-only model-backed test execution."""

    response: str
    observed_tools: tuple[str, ...] = ()
    terminal_status: str = "completed"
    error_code: str | None = None
    error_reason: str = ""


def _output_truncated(payload: Any) -> bool:
    choices = payload.get("choices") if isinstance(payload, Mapping) else None
    return bool(
        isinstance(choices, list)
        and choices
        and isinstance(choices[0], Mapping)
        and choices[0].get("finish_reason") in ("length", "max_tokens")
    )


def _extract_choice_message(payload: Any) -> Mapping[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        return None
    message = choices[0].get("message")
    return message if isinstance(message, Mapping) else None


def _extract_message_text(message: Mapping[str, Any] | None) -> str:
    if not isinstance(message, Mapping):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, Mapping) and part.get("text")
        ]
        return "\n".join(part.strip() for part in parts if part.strip()).strip()
    return ""


def _extract_observed_tools(message: Mapping[str, Any] | None) -> tuple[str, ...]:
    if not isinstance(message, Mapping):
        return ()
    observed: list[str] = []
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for item in tool_calls:
            if not isinstance(item, Mapping):
                continue
            fn = item.get("function")
            name = str(
                (fn.get("name") if isinstance(fn, Mapping) else None) or item.get("name") or ""
            ).strip()
            if name and name not in observed:
                observed.append(name)
    fn_call = message.get("function_call")
    if isinstance(fn_call, Mapping):
        name = str(fn_call.get("name") or "").strip()
        if name and name not in observed:
            observed.append(name)
    return tuple(observed)


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        raise ValueError("empty response")
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("response did not contain a JSON object") from None
        parsed = json.loads(cleaned[start : end + 1])
    if not isinstance(parsed, Mapping):
        raise ValueError("response JSON must be an object")
    return dict(parsed)


def _normalize_step_id(raw_id: Any, index: int) -> str:
    candidate = str(raw_id or "").strip()
    if _SAFE_STEP_ID_RE.fullmatch(candidate):
        return candidate
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", candidate).strip(".-_")
    if slug and _SAFE_STEP_ID_RE.fullmatch(slug):
        return slug[:128]
    return f"step-{index}"


def _validate_generated_steps(raw_steps: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("steps must be a non-empty list")
    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_steps[:32], start=1):
        if not isinstance(raw, Mapping):
            raise ValueError("each step must be an object")
        step_id = _normalize_step_id(raw.get("id"), index)
        if step_id in seen_ids:
            step_id = f"step-{index}-{len(seen_ids) + 1}"
        seen_ids.add(step_id)
        title = str(raw.get("title") or "").strip()[:200]
        description = str(raw.get("description") or "").strip()[:2_000]
        if not title or not description:
            raise ValueError("step title and description are required")
        raw_tool = raw.get("tool")
        tool = (
            str(raw_tool).strip()[:256] if raw_tool is not None and str(raw_tool).strip() else None
        )
        raw_kind = str(raw.get("kind") or "reason").strip().lower()
        kind = raw_kind if raw_kind in _VALID_STEP_KINDS else "reason"
        step = PersonalAgentStep.model_validate(
            {
                "id": step_id,
                "title": title,
                "description": description,
                "tool": tool,
                "kind": kind,
            }
        ).model_dump(mode="json")
        validated.append(step)
    return validated


class PersonalAgentMakerGenerator:
    """Genuine model-backed Agent Maker draft generator and step rebuilder."""

    def __init__(self, router: Any):
        self.router = router

    async def _complete_json(
        self,
        *,
        system_prompt: str,
        user_payload: Mapping[str, Any],
        model_alias: str | None,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        request_fn = getattr(self.router, "_request", None)
        if self.router is None or not callable(request_fn):
            raise ServiceError(
                "Agent Maker model router is unavailable",
                status=503,
                code="agent_maker_unavailable",
            )
        body = {
            "model": brain_model(getattr(self.router, "root_profile", None), model_alias),
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            "max_tokens": _AGENT_OUTPUT_TOKENS,
            "stream": False,
        }
        try:
            response = await asyncio.wait_for(
                request_fn("POST", "/chat/completions", body),
                timeout=max(0.1, float(timeout_seconds)),
            )
        except TimeoutError as exc:
            raise ServiceError(
                "Agent Maker generation timed out",
                status=503,
                code="agent_maker_timeout",
            ) from exc
        except LLMRouterAPIError as exc:
            raise ServiceError(
                "Agent Maker model router is unavailable",
                status=503,
                code="agent_maker_unavailable",
            ) from exc
        except Exception as exc:
            raise ServiceError(
                "Agent Maker generation failed",
                status=503,
                code="agent_maker_unavailable",
            ) from exc

        if _output_truncated(response):
            raise ServiceError(
                "Agent Maker output exceeded the token limit",
                status=422,
                code="agent_maker_output_limit",
            )
        message = _extract_choice_message(response)
        text = _extract_message_text(message)
        try:
            return _parse_json_object(text)
        except (ValueError, json.JSONDecodeError) as exc:
            raise ServiceError(
                "Agent Maker returned an invalid blueprint draft",
                status=502,
                code="agent_maker_invalid_response",
            ) from exc

    async def generate_draft(
        self,
        *,
        name: str,
        description: str,
        instructions: str | None = None,
        model_alias: str | None = None,
        requested_tools: Sequence[str] = (),
        template_info: Mapping[str, Any] | None = None,
        timeout_seconds: float = 90.0,
    ) -> dict[str, Any]:
        """Generate a non-activating personal agent draft via the configured model router."""
        user_payload: dict[str, Any] = {
            "task": "design_personal_agent_draft",
            "name": name,
            "description": description,
            "requested_tools": list(requested_tools),
        }
        if instructions:
            user_payload["instructions"] = instructions
        if template_info is not None:
            user_payload["template"] = {
                "source_agent_id": template_info.get("agent_id"),
                "display_name": template_info.get("display_name"),
                "description": template_info.get("description"),
                "soul": str(template_info.get("soul") or "")[:4_000],
                "instructions": str(template_info.get("instructions") or "")[:8_000],
                "requested_tools": list(template_info.get("requested_tools") or ()),
            }
        parsed = await self._complete_json(
            system_prompt=_AGENT_MAKER_SYSTEM_PROMPT,
            user_payload=user_payload,
            model_alias=model_alias,
            timeout_seconds=timeout_seconds,
        )
        try:
            steps = _validate_generated_steps(parsed.get("steps"))
        except (ValueError, ValidationError) as exc:
            raise ServiceError(
                "Agent Maker returned invalid draft steps",
                status=502,
                code="agent_maker_invalid_response",
            ) from exc

        generated_instructions = str(parsed.get("instructions") or "").strip()
        generated_soul = str(parsed.get("soul") or "").strip()
        template_instructions = str((template_info or {}).get("instructions") or "").strip()
        template_soul = str((template_info or {}).get("soul") or "").strip()

        final_instructions = (
            str(instructions).strip()
            if instructions and str(instructions).strip()
            else (generated_instructions or template_instructions)
        )
        if not final_instructions:
            raise ServiceError(
                "Agent Maker returned empty draft instructions",
                status=502,
                code="agent_maker_invalid_response",
            )
        final_soul = generated_soul or template_soul or f"You are {name}. {description}"
        return {
            "soul": final_soul[:200_000],
            "instructions": final_instructions[:200_000],
            "steps": steps,
        }

    async def rebuild_steps(
        self,
        *,
        name: str,
        description: str,
        instructions: str,
        model_alias: str | None = None,
        requested_tools: Sequence[str] = (),
        source_agent_id: str | None = None,
        timeout_seconds: float = 90.0,
    ) -> list[dict[str, Any]]:
        """Rebuild draft steps via the model router after edits."""
        user_payload: dict[str, Any] = {
            "task": "rebuild_personal_agent_steps",
            "name": name,
            "description": description,
            "instructions": instructions[:8_000],
            "requested_tools": list(requested_tools),
            "source_agent_id": source_agent_id,
        }
        parsed = await self._complete_json(
            system_prompt=_AGENT_REBUILD_SYSTEM_PROMPT,
            user_payload=user_payload,
            model_alias=model_alias,
            timeout_seconds=timeout_seconds,
        )
        try:
            return _validate_generated_steps(parsed.get("steps"))
        except (ValueError, ValidationError) as exc:
            raise ServiceError(
                "Agent Maker returned invalid rebuilt steps",
                status=502,
                code="agent_maker_invalid_response",
            ) from exc


class ModelBackedAgentTestExecutor:
    """Constrained, read-only model-backed test executor for personal drafts and profiles."""

    def __init__(self, router: Any):
        self.router = router

    async def execute(
        self,
        *,
        target: str,
        target_id: str,
        revision: int,
        name: str,
        instructions: str,
        prompt: str,
        allowed_tools: tuple[str, ...],
        max_turns: int,
        timeout_seconds: float,
        run_id: str,
        model_alias: str | None = None,
        soul: str = "",
        steps: Sequence[Mapping[str, Any]] = (),
        blocked_tools: Sequence[str] = (),
    ) -> PersonalAgentTestExecution:
        """Run one constrained read-only test turn through the configured model router."""
        request_fn = getattr(self.router, "_request", None)
        if self.router is None or not callable(request_fn):
            return PersonalAgentTestExecution(
                response="",
                observed_tools=(),
                terminal_status="failed",
                error_code="model_router_unavailable",
                error_reason="model router is unavailable",
            )

        steps_summary = [
            {
                "id": str(item.get("id") or ""),
                "title": str(item.get("title") or ""),
                "description": str(item.get("description") or ""),
                "tool": item.get("tool"),
                "kind": str(item.get("kind") or "reason"),
            }
            for item in steps[:16]
            if isinstance(item, Mapping)
        ]
        allowed_label = ", ".join(allowed_tools) if allowed_tools else "none"
        blocked_label = ", ".join(blocked_tools) if blocked_tools else "none"
        system_lines = [
            f"You are testing personal agent '{name}' (target={target}, revision={revision}).",
            "SAFE READ-ONLY TEST MODE:",
            "- Execute strictly within read-only analysis and response generation.",
            "- NEVER perform or simulate external writes, sends, emails, webhooks, messages, "
            "deletes, publishes, deployments, cron mutations, or shell commands.",
            "- Do not escalate permissions or assume access to blocked tools.",
            f"- Authorized read-only tools: {allowed_label}.",
            f"- Blocked or unauthorized tools: {blocked_label}.",
        ]
        if soul.strip():
            system_lines.append(f"Persona:\n{soul.strip()[:4_000]}")
        if instructions.strip():
            system_lines.append(f"Instructions:\n{instructions.strip()[:12_000]}")
        if steps_summary:
            system_lines.append(
                "Configured Steps:\n" + json.dumps(steps_summary, ensure_ascii=False)
            )

        body = {
            "model": brain_model(getattr(self.router, "root_profile", None), model_alias),
            "messages": [
                {"role": "system", "content": "\n\n".join(system_lines)},
                {"role": "user", "content": str(prompt)[:20_000]},
            ],
            "max_tokens": _AGENT_OUTPUT_TOKENS,
            "stream": False,
        }
        try:
            response = await asyncio.wait_for(
                request_fn("POST", "/chat/completions", body),
                timeout=max(0.1, float(timeout_seconds)),
            )
        except TimeoutError:
            raise
        except LLMRouterAPIError as exc:
            status_code = int(getattr(exc, "status", 503) or 503)
            err_code = (
                "model_router_unavailable"
                if status_code >= 500 or getattr(exc, "code", "") == "provider_runtime_unavailable"
                else "model_execution_failed"
            )
            return PersonalAgentTestExecution(
                response="",
                observed_tools=(),
                terminal_status="failed",
                error_code=err_code,
                error_reason=f"model router failed with status {status_code}",
            )
        except Exception:
            return PersonalAgentTestExecution(
                response="",
                observed_tools=(),
                terminal_status="failed",
                error_code="test_execution_failed",
                error_reason="model test execution failed",
            )

        message = _extract_choice_message(response)
        if _output_truncated(response):
            return PersonalAgentTestExecution(
                response="",
                observed_tools=_extract_observed_tools(message),
                terminal_status="failed",
                error_code="model_output_limit",
                error_reason="model output exceeded the token limit",
            )
        if message is None:
            return PersonalAgentTestExecution(
                response="",
                observed_tools=(),
                terminal_status="failed",
                error_code="model_invalid_response",
                error_reason="model router returned an empty or invalid response",
            )
        text = _extract_message_text(message)
        observed_tools = _extract_observed_tools(message)
        return PersonalAgentTestExecution(
            response=text,
            observed_tools=observed_tools,
            terminal_status="completed",
        )
