"""Learning settings API declarations."""

from ..models.learning import (
    LearningApprove,
    LearningReject,
    LearningSettingsPatch,
    LearningUndo,
)
from .definition import route

_ROOT = "/agents/{agent_id}/learning"
ROUTES = (
    route("GET", f"{_ROOT}/settings", "learning_settings_get", tags=("Learning",)),
    route(
        "PATCH",
        f"{_ROOT}/settings",
        "learning_settings_patch",
        LearningSettingsPatch,
        tags=("Learning",),
    ),
)

for _kind in ("reviews", "proposals", "history"):
    ROUTES += (route("GET", f"{_ROOT}/{_kind}", f"learning_{_kind}_list", tags=("Learning",)),)
for _kind in ("reviews", "proposals"):
    ROUTES += (
        route("GET", f"{_ROOT}/{_kind}/{{record_id}}", f"learning_{_kind}_get", tags=("Learning",)),
    )
ROUTES += (
    route(
        "GET",
        f"{_ROOT}/proposals/{{record_id}}/diff",
        "learning_proposals_diff",
        tags=("Learning",),
    ),
    route(
        "GET",
        f"{_ROOT}/proposals/{{record_id}}/sources",
        "learning_proposals_sources",
        tags=("Learning",),
    ),
    route(
        "POST",
        f"{_ROOT}/reviews/{{record_id}}/cancel",
        "learning_reviews_cancel",
        tags=("Learning",),
    ),
)
for _action, _model in (
    ("approve", LearningApprove),
    ("reject", LearningReject),
    ("undo", LearningUndo),
):
    ROUTES += (
        route(
            "POST",
            f"{_ROOT}/proposals/{{record_id}}/{_action}",
            f"learning_proposals_{_action}",
            _model,
            tags=("Learning",),
        ),
    )
