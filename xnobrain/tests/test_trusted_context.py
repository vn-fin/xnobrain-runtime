"""Signed run-start grant survives only for the exact POST run route."""

from __future__ import annotations

import hashlib
import hmac
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.trusted_context import (
    CHANNEL_MANAGE_AGENT_HEADER,
    CHANNEL_MANAGE_SIGNATURE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    from_request,
    principal_signature,
)

TOKEN = "runtime-internal-test-token"
SUBJECT = "user-1"
TENANT = "organization-org-1"
ORGANIZATION = "org-1"
RUN_PATH = "/xnobrain/api/runtime/v1/sessions/ses-1/runs"
CONVERSATION_RUN_PATH = "/xnobrain/api/runtime/v1/conversations/ses-1/runs"


def _management_signature(
    path: str,
    *,
    method: str = "POST",
    agent: str = "big-brother",
    subject: str = SUBJECT,
    tenant: str = TENANT,
    organization: str = ORGANIZATION,
) -> str:
    material = "\n".join(
        (
            "organization-channel-management-v1",
            method,
            path,
            subject,
            tenant,
            organization,
            agent,
        )
    )
    return hmac.new(TOKEN.encode(), material.encode(), hashlib.sha256).hexdigest()


class _Headers(dict):
    def getlist(self, name):
        value = self.get(name)
        return [value] if value is not None else []


class RunStartGrantTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": TOKEN})
        environment.start()
        self.addCleanup(environment.stop)

    def _request(
        self,
        *,
        path: str = RUN_PATH,
        method: str = "POST",
        query: str = "agent=big-brother",
        grant: str | None = "big-brother",
        signature: str | None = None,
    ):
        headers = _Headers(
            {
                TRUSTED_SUBJECT_HEADER: SUBJECT,
                TRUSTED_TENANT_HEADER: TENANT,
                TRUSTED_ORGANIZATION_HEADER: ORGANIZATION,
                TRUSTED_SIGNATURE_HEADER: principal_signature(
                    TOKEN, SUBJECT, TENANT, ORGANIZATION
                ),
            }
        )
        if grant is not None:
            headers[CHANNEL_MANAGE_AGENT_HEADER] = grant
            headers[CHANNEL_MANAGE_SIGNATURE_HEADER] = (
                signature
                if signature is not None
                else _management_signature(path, method=method, agent=grant)
            )
        return SimpleNamespace(
            headers=headers,
            method=method,
            url=SimpleNamespace(path=path, query=query),
        )

    def _grant(self, **kwargs) -> str:
        return from_request(self._request(**kwargs)).channel_manage_agent_id

    def test_signed_grant_on_run_start_keeps_the_query_agent(self) -> None:
        for path in (RUN_PATH, CONVERSATION_RUN_PATH):
            with self.subTest(path=path):
                self.assertEqual(
                    self._grant(path=path, grant="big-brother", query="agent=big-brother"),
                    "big-brother",
                )

    def test_grant_for_another_agent_is_dropped(self) -> None:
        self.assertEqual(
            self._grant(path=RUN_PATH, grant="other-agent", query="agent=big-brother"),
            "",
        )

    def test_grant_without_the_query_agent_is_dropped(self) -> None:
        for query in ("", "other=1", "agent=", "agent=big-brother&agent=other-agent"):
            with self.subTest(query=query):
                self.assertEqual(
                    self._grant(path=RUN_PATH, grant="big-brother", query=query),
                    "",
                )

    def test_other_methods_and_sessions_paths_drop_the_grant(self) -> None:
        cases = (
            (RUN_PATH, "GET"),
            ("/xnobrain/api/runtime/v1/sessions/ses-1/messages", "POST"),
            ("/xnobrain/api/runtime/v1/sessions/ses-1/runs/run-1/stop", "POST"),
            ("/xnobrain/api/runtime/v1/sessions/ses-1/name", "PATCH"),
            ("/xnobrain/api/runtime/v1/sessions", "POST"),
        )
        for path, method in cases:
            with self.subTest(path=path, method=method):
                self.assertEqual(
                    self._grant(
                        path=path,
                        method=method,
                        grant="big-brother",
                        query="agent=big-brother",
                    ),
                    "",
                )

    def test_bad_signature_is_dropped(self) -> None:
        self.assertEqual(
            self._grant(path=RUN_PATH, grant="big-brother", signature="forged"),
            "",
        )

    def test_agent_scoped_management_path_is_unchanged(self) -> None:
        self.assertEqual(
            self._grant(
                path="/xnobrain/api/runtime/v1/agents-plugins/big-brother/install-catalog",
                grant="big-brother",
                query="",
            ),
            "big-brother",
        )
