"""Feature-owned operation handlers."""

import json
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from ...defaults import BRAIN_AGENT_ID
from ...models import AgentTestRequest
from ...services.base import ServiceError
from ...trusted_context import from_request

Operation = tuple[Callable[[], Any], str, int]


def operations(handler: Any, request: Any, body: dict[str, Any]) -> dict[str, Operation]:
    p, q, s = request.path_params, request.query_params, handler.service
    skills_catalog = (
        s.list_skills_overview
        if str(q.get("include_agents") or "").strip().lower() in {"1", "true", "yes"}
        else s.list_default_skills
    )

    def parse_expected_revision() -> int | None:
        raw = str(request.headers.get("if-match") or q.get("expected_revision") or "").strip()
        if not raw:
            return None
        cleaned = raw
        if cleaned.startswith("W/"):
            cleaned = cleaned[2:].strip()
        cleaned = cleaned.strip('"').strip("'")
        if not cleaned or not cleaned.isdigit() or int(cleaned) < 1:
            raise ServiceError(
                "invalid expected_revision / If-Match value",
                status=422,
                code="invalid_revision",
            )
        return int(cleaned)

    async def run_agent_test():
        parsed_body = dict(body)
        if not parsed_body and hasattr(request, "body"):
            raw_bytes = await request.body()
            if raw_bytes and raw_bytes.strip():
                try:
                    decoded = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ServiceError(
                        "invalid JSON body for agent test",
                        status=422,
                        code="invalid_test_request",
                    ) from exc
                if not isinstance(decoded, dict):
                    raise ServiceError(
                        "agent test body must be a JSON object",
                        status=422,
                        code="invalid_test_request",
                    )
                if decoded:
                    try:
                        parsed_body = AgentTestRequest.model_validate(decoded).model_dump(
                            exclude_unset=True
                        )
                    except ValidationError as exc:
                        raise ServiceError(
                            "invalid agent test request",
                            status=422,
                            code="invalid_test_request",
                        ) from exc
        header_key = str(request.headers.get("idempotency-key") or "").strip()
        payload = (
            {**parsed_body, "idempotency_key": header_key}
            if header_key and not parsed_body.get("idempotency_key")
            else parsed_body
        )
        is_versioned = any(
            payload.get(key) is not None
            for key in (
                "input",
                "idempotency_key",
                "target",
                "revision",
                "expected_revision",
                "allowed_tools",
                "timeout_seconds",
                "max_turns",
            )
        )
        if is_versioned:
            if not str(payload.get("input") or "").strip():
                raise ServiceError(
                    "input is required for versioned agent testing",
                    status=422,
                    code="invalid_test_request",
                )
            owner_id = str(q.get("agent") or "").strip() or BRAIN_AGENT_ID
            return await s.test_personal_agent_profile(
                owner_id, p["agent_id"], payload, from_request(request)
            )
        return {"agent_id": s.get_agent(p["agent_id"])["id"], "healthy": True, "status": "ok"}

    return {
        "agents_list": (s.list_agents_async, "agents retrieved successfully", 200),
        "agents_activity": (s.agent_activity, "agent activity retrieved successfully", 200),
        "agents_create": (
            lambda: s.create_agent(body, trusted_context=from_request(request)),
            "agent created successfully",
            201,
        ),
        "profiles_list": (s.list_profiles, "profiles retrieved successfully", 200),
        "agents_get": (lambda: s.get_agent(p["agent_id"]), "agent retrieved successfully", 200),
        "agents_metadata": (
            lambda: s.update_agent_metadata(p["agent_id"], body),
            "agent updated successfully",
            200,
        ),
        "agents_delete": (
            lambda: s.delete_agent(p["agent_id"], expected_revision=parse_expected_revision()),
            "agent deleted successfully",
            200,
        ),
        "agents_test": (
            run_agent_test,
            "agent tested successfully",
            200,
        ),
        "agents_assist": (
            lambda: s.assist_agent(p["agent_id"], body),
            "agent change proposed successfully",
            200,
        ),
        "config_global_get": (s.global_config, "global config retrieved successfully", 200),
        "config_global_patch": (
            lambda: s.update_global_config(body),
            "global config updated successfully",
            200,
        ),
        "config_agent_patch": (
            lambda: s.update_agent_config(p["agent_id"], body),
            "agent config updated successfully",
            200,
        ),
        "skills_default_list": (skills_catalog, "skills retrieved successfully", 200),
        "skills_default_install": (
            lambda: s.install_default_skill(body),
            "skill installed into default profile",
            201,
        ),
        "skills_sync_preview": (
            lambda: s.preview_skill_sync(body),
            "skill sync preview generated successfully",
            200,
        ),
        "skills_sync": (lambda: s.sync_skills(body), "skills synchronized successfully", 200),
        "skills_default_patch": (
            lambda: s.set_default_skill_enabled(p["skill_id"], body),
            "default profile skill updated successfully",
            200,
        ),
        "skills_list": (lambda: s.list_skills(p["agent_id"]), "skills retrieved successfully", 200),
        "skills_get": (
            lambda: s.read_skill(p["agent_id"], p["skill_id"]),
            "skill retrieved successfully",
            200,
        ),
        "skills_install": (
            lambda: s.install_skill(p["agent_id"], body),
            "skill installed successfully",
            201,
        ),
        "skills_patch": (
            lambda: s.set_skill_enabled(p["agent_id"], p["skill_id"], body),
            "skill updated successfully",
            200,
        ),
        "skills_delete": (
            lambda: s.remove_skill(p["agent_id"], p["skill_id"]),
            "skill removed successfully",
            200,
        ),
        "memory_get": (lambda: s.read_memory(p["agent_id"]), "memory retrieved successfully", 200),
        "memory_patch": (
            lambda: s.write_memory(p["agent_id"], body),
            "memory updated successfully",
            200,
        ),
        "snapshots_list": (
            lambda: s.list_snapshots(p["agent_id"], q.get("kind")),
            "snapshots retrieved successfully",
            200,
        ),
        "snapshots_restore": (
            lambda: s.restore_snapshot(p["agent_id"], p["snapshot_id"]),
            "snapshot restored successfully",
            200,
        ),
    }
