"""HTTP translation for Learning settings."""

from ...trusted_context import from_request


def operations(handler, request, body):
    agent_id = request.path_params.get("agent_id")
    context_id = request.query_params.get("context_id") or "personal"
    trusted = from_request(request)
    result = {
        "learning_settings_get": (
            lambda: handler.service.learning.get_settings(agent_id, context_id, trusted),
            "learning settings retrieved",
            200,
        ),
        "learning_settings_patch": (
            lambda: handler.service.learning.update_settings(agent_id, context_id, body, trusted),
            "learning settings updated",
            200,
        ),
    }

    for kind in ("reviews", "proposals", "history"):
        result[f"learning_{kind}_list"] = (
            lambda kind=kind: handler.service.learning.list_records(
                agent_id, context_id, kind, request.query_params, trusted
            ),
            "learning records retrieved",
            200,
        )
    for kind in ("reviews", "proposals"):
        result[f"learning_{kind}_get"] = (
            lambda kind=kind: handler.service.learning.get_record(
                agent_id, context_id, kind, request.path_params.get("record_id"), trusted
            ),
            "learning record retrieved",
            200,
        )
    record_id = request.path_params.get("record_id")
    proposals = handler.service.learning.proposals
    for name, call in (
        ("diff", proposals.diff),
        ("sources", proposals.sources),
    ):
        result[f"learning_proposals_{name}"] = (
            lambda call=call: call(agent_id, context_id, record_id, trusted),
            "learning proposal retrieved",
            200,
        )
    for name in ("approve", "reject", "undo"):
        result[f"learning_proposals_{name}"] = (
            lambda name=name: getattr(proposals, name)(
                agent_id, context_id, record_id, body, trusted
            ),
            f"learning proposal {name} recorded",
            200,
        )
    result["learning_reviews_cancel"] = (
        lambda: proposals.cancel_review(agent_id, context_id, record_id, trusted),
        "learning review cancelled",
        200,
    )
    return result
