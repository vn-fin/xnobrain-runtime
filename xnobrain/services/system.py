"""System build identity behavior."""

import re
import time
from typing import Any

from ..models.system import BuildSHA
from ..repositories.system import read_build_sha, read_build_version


def build_sha() -> BuildSHA:
    """Report a full commit only when embedded by the artifact builder."""
    sha = read_build_sha()
    return BuildSHA(sha=sha if re.fullmatch(r"[0-9a-f]{40}", sha) else "")


def health_status(started_at: float, service: Any = None) -> dict[str, Any]:
    """Return lightweight Runtime health and installed build identity."""
    data_volume_ready = True
    repository = getattr(service, "repository", None)
    storage_mount = getattr(repository, "storage_mount", None)
    if storage_mount is not None:
        try:
            storage_mount.check()
        except Exception:
            data_volume_ready = False
    return {
        "status": "ok" if data_volume_ready else "degraded",
        "edition": "opensource",
        "api": "fastapi",
        "uptime_seconds": max(0, int(time.time() - started_at)),
        "installed_revision": build_sha().sha,
        "version": read_build_version(),
        "data_volume_ready": data_volume_ready,
    }
