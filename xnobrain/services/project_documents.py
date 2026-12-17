"""Service-layer facade for project document read-policy enforcement (R3)."""

from __future__ import annotations

from ..integrations.project_document_policy import (
    ProjectDocumentPolicyEnforcer,
    assert_read_only_operation,
)


class ProjectDocumentAccessService(ProjectDocumentPolicyEnforcer):
    """Runtime service entrypoint for verified project document reads."""


__all__ = ["ProjectDocumentAccessService", "assert_read_only_operation"]
