"""Agent Maker blueprint operation handlers."""

from collections.abc import Callable
from typing import Any

from ...defaults import BRAIN_AGENT_ID
from ...trusted_context import from_request

Operation = tuple[Callable[[], Any], str, int]


def operations(handler: Any, request: Any, body: dict[str, Any]) -> dict[str, Operation]:
    path, query, service = request.path_params, request.query_params, handler.service
    trusted = from_request(request)

    def owner() -> str:
        value = str(query.get("agent") or "").strip()
        if not value:
            raise ValueError("agent is required")
        return value

    def has_explicit_owner() -> bool:
        return bool(str(query.get("agent") or "").strip())

    def draft_owner() -> str:
        return str(query.get("agent") or "").strip() or BRAIN_AGENT_ID

    def with_idempotency(payload: dict[str, Any]) -> dict[str, Any]:
        header_key = str(request.headers.get("idempotency-key") or "").strip()
        if header_key and not payload.get("idempotency_key"):
            return {**payload, "idempotency_key": header_key}
        return payload

    def parse_limit() -> int:
        raw = str(query.get("limit") or "").strip()
        if not raw:
            return 50
        return int(raw)

    def parse_bool(key: str) -> bool:
        return str(query.get(key) or "").strip().lower() in {"1", "true", "yes"}

    def list_blueprints_or_drafts():
        if has_explicit_owner():
            return service.list_agent_blueprints(owner())
        return service.list_personal_agent_drafts(
            draft_owner(),
            trusted_context=trusted,
            limit=parse_limit(),
            cursor=str(query.get("cursor") or ""),
            include_active=parse_bool("include_active"),
        )

    def get_blueprint_or_draft():
        if has_explicit_owner():
            return service.get_agent_blueprint(owner(), path["blueprint_id"])
        return service.get_personal_agent_draft(draft_owner(), path["blueprint_id"], trusted)

    def patch_blueprint_or_draft():
        if has_explicit_owner():
            return service.patch_agent_blueprint(owner(), path["blueprint_id"], body)
        return service.patch_personal_agent_draft(
            draft_owner(), path["blueprint_id"], body, trusted
        )

    def activate_blueprint_or_draft():
        if has_explicit_owner():
            return service.activate_agent_blueprint(
                owner(), path["blueprint_id"], body, trusted.subject, trusted_context=trusted
            )
        return service.activate_personal_agent_draft(
            draft_owner(), path["blueprint_id"], with_idempotency(body), trusted
        )

    return {
        "agent_maker_launch": (
            lambda: service.launch_agent_maker(path["agent_id"], body, trusted),
            "agent maker workflow launched successfully",
            201,
        ),
        "agent_maker_launch_get": (
            lambda: service.get_agent_maker_launch(path["agent_id"], path["session_id"], trusted),
            "agent maker workflow retrieved successfully",
            200,
        ),
        "agent_blueprints_list": (
            list_blueprints_or_drafts,
            "agent blueprints retrieved successfully",
            200,
        ),
        "agent_blueprints_create": (
            lambda: service.create_agent_blueprint(owner(), body, trusted),
            "agent blueprint created successfully",
            201,
        ),
        "agent_blueprints_build": (
            lambda: service.build_personal_agent_draft_operation(
                draft_owner(), with_idempotency(body), trusted
            ),
            "agent draft built successfully",
            201,
        ),
        "agent_blueprints_operations_get": (
            lambda: service.get_personal_agent_operation(
                draft_owner(), path["operation_id"], trusted
            ),
            "agent operation retrieved successfully",
            200,
        ),
        "agent_blueprints_get": (
            get_blueprint_or_draft,
            "agent blueprint retrieved successfully",
            200,
        ),
        "agent_blueprints_patch": (
            patch_blueprint_or_draft,
            "agent blueprint updated successfully",
            200,
        ),
        "agent_blueprints_test": (
            lambda: service.test_personal_agent_draft(
                draft_owner(), path["blueprint_id"], with_idempotency(body), trusted
            ),
            "agent draft test completed",
            200,
        ),
        "agent_blueprints_scaffold": (
            lambda: service.scaffold_agent_blueprint(
                owner(), path["blueprint_id"], body, trusted.subject
            ),
            "agent blueprint scaffolded successfully",
            200,
        ),
        "agent_blueprints_certify": (
            lambda: service.certify_agent_blueprint(owner(), path["blueprint_id"], body, trusted),
            "agent blueprint certification completed",
            200,
        ),
        "agent_blueprints_activate": (
            activate_blueprint_or_draft,
            "agent blueprint activated successfully",
            200,
        ),
        "agent_blueprints_rollback": (
            lambda: service.rollback_agent_blueprint(
                owner(), path["blueprint_id"], body, trusted.subject
            ),
            "agent blueprint activation rolled back successfully",
            200,
        ),
        "agent_blueprints_cancel": (
            lambda: service.cancel_agent_blueprint(
                owner(), path["blueprint_id"], body, trusted.subject
            ),
            "agent blueprint cancelled successfully",
            200,
        ),
        "agent_blueprints_approve": (
            lambda: service.approve_agent_blueprint(
                owner(), path["blueprint_id"], body, trusted.subject
            ),
            "agent blueprint approved successfully",
            200,
        ),
        "agent_drafts_list": (
            lambda: service.list_personal_agent_drafts(
                draft_owner(),
                trusted_context=trusted,
                limit=parse_limit(),
                cursor=str(query.get("cursor") or ""),
                include_active=parse_bool("include_active"),
            ),
            "agent drafts retrieved successfully",
            200,
        ),
        "agent_drafts_create": (
            lambda: service.create_personal_agent_draft(
                draft_owner(), with_idempotency(body), trusted
            ),
            "agent draft created successfully",
            201,
        ),
        "agent_drafts_get": (
            lambda: service.get_personal_agent_draft(draft_owner(), path["draft_id"], trusted),
            "agent draft retrieved successfully",
            200,
        ),
        "agent_drafts_patch": (
            lambda: service.patch_personal_agent_draft(
                draft_owner(), path["draft_id"], body, trusted
            ),
            "agent draft updated successfully",
            200,
        ),
        "agent_drafts_test": (
            lambda: service.test_personal_agent_draft(
                draft_owner(), path["draft_id"], with_idempotency(body), trusted
            ),
            "agent draft test completed",
            200,
        ),
        "agent_drafts_activate": (
            lambda: service.activate_personal_agent_draft(
                draft_owner(), path["draft_id"], with_idempotency(body), trusted
            ),
            "agent draft activated successfully",
            200,
        ),
        "agent_test_runs_get": (
            lambda: service.get_personal_agent_test_run(draft_owner(), path["run_id"], trusted),
            "agent test run retrieved successfully",
            200,
        ),
        "agent_snapshots_get": (
            lambda: service.get_personal_agent_snapshot(
                draft_owner(), path["snapshot_id"], trusted
            ),
            "agent snapshot retrieved successfully",
            200,
        ),
    }
