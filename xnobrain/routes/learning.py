"""Learning settings API declarations."""

from ..models.learning import LearningSettingsPatch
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
