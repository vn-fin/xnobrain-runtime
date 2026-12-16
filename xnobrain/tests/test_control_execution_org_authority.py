"""Security and authority tests for Control-only scoped organization execution proof."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.integrations.runtime_gateway import _verified_control_execution_org_headers
from xnobrain.routes import setup_routes
from xnobrain.trusted_context import (
    CONTROL_EXECUTION_ORG_HEADER,
    CONTROL_EXECUTION_SIGNATURE_HEADER,
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    control_execution_org_signature,
    is_control_execution_route,
    principal_signature,
    verify_control_execution_org,
)

_RUNTIME_PREFIX = "/xnobrain/api/runtime/v1"
_TOKEN = "control-execution-authority-test-token"


class _FakeRouter:
    async def list_connections(self):
        return {"connections": []}

    async def list_models(self):
        return {"data": []}


def _browser_wildcard_headers(
    *,
    subject: str = "u_mai",
    tenant_id: str = "personal-u_mai",
    organization_id: str = "",
    token: str = _TOKEN,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = {
        TRUSTED_SUBJECT_HEADER: subject,
        TRUSTED_TENANT_HEADER: tenant_id,
        TRUSTED_ORGANIZATION_HEADER: organization_id,
        TRUSTED_SIGNATURE_HEADER: principal_signature(token, subject, tenant_id, organization_id),
    }
    if extra:
        headers.update(extra)
    return headers


def _control_signed_headers(
    method: str,
    path: str,
    *,
    scoped_org: str,
    subject: str = "u_mai",
    tenant_id: str = "personal-u_mai",
    organization_id: str = "",
    token: str = _TOKEN,
) -> dict[str, str]:
    headers = _browser_wildcard_headers(
        subject=subject,
        tenant_id=tenant_id,
        organization_id=organization_id,
        token=token,
    )
    headers[CONTROL_EXECUTION_ORG_HEADER] = scoped_org
    headers[CONTROL_EXECUTION_SIGNATURE_HEADER] = control_execution_org_signature(
        token, method, path, subject, tenant_id, organization_id, scoped_org
    )
    return headers


class TestControlExecutionOrgAuthority(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "hermes-root"
        self.profiles = self.root / "profiles"
        self.data_dir = base / "xnobrain-data"
        for path in (self.root, self.profiles, self.data_dir):
            path.mkdir(parents=True, exist_ok=True)
        (self.root / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "model": {"provider": "custom:xnobrain", "default": "auto"},
                    "providers": {},
                    "agent": {"reasoning_effort": "medium"},
                    "approvals": {"mode": "off"},
                    "terminal": {"backend": "local"},
                }
            ),
            encoding="utf-8",
        )
        self.env_patch = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "DATA_DIR": str(self.data_dir),
                "RUNTIME_INTERNAL_SERVICE_TOKEN": _TOKEN,
                "RUNTIME_CONTROL_URL": "",
                "RUNTIME_WORKSPACE_ID": "",
            },
        )
        self.env_patch.start()
        self.agents = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=base / "legacy-agents",
        )
        self.global_config = GlobalConfigManager(root_profile=self.root)
        self.composition = XNOBrainApplication(self.agents, self.global_config, _FakeRouter())
        self.service = self.composition.service
        self.worker_id = self.service.create_agent({"display_name": "Worker A"})["id"]
        self.app = FastAPI()
        setup_routes(self.app, self.composition.handlers)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()

    def _put_team(self, team_id: str) -> None:
        self.service.repository.put_team(
            {
                "id": team_id,
                "name": "Daily Digest",
                "orchestrator_id": self.worker_id,
                "members": [{"agent_id": self.worker_id, "role": "researcher"}],
                "workflow": [
                    {
                        "id": "step_1",
                        "agent_id": self.worker_id,
                        "role": "researcher",
                        "task": "Draft summary",
                        "needs": [],
                        "allowed_tools": ["web"],
                        "skills": [],
                    }
                ],
                "communication_level": 1,
                "max_parallel": 1,
                "enabled": True,
                "result_review": "required",
                "created_at": "2026-12-14T00:00:00Z",
                "updated_at": "2026-12-14T00:00:00Z",
            }
        )

    def test_route_allowlist_and_gateway_header_filtering(self) -> None:
        self.assertTrue(
            is_control_execution_route("GET", f"{_RUNTIME_PREFIX}/workflow-executions/events")
        )
        self.assertFalse(
            is_control_execution_route("POST", f"{_RUNTIME_PREFIX}/workflow-executions/events")
        )
        self.assertTrue(
            is_control_execution_route("GET", f"{_RUNTIME_PREFIX}/teams/t1/runs/r1/execution")
        )
        self.assertTrue(
            is_control_execution_route(
                "POST", f"{_RUNTIME_PREFIX}/teams/t1/runs/r1/deliveries/execute"
            )
        )
        self.assertTrue(
            is_control_execution_route(
                "POST", f"{_RUNTIME_PREFIX}/teams/t1/runs/r1/deliveries/reconcile"
            )
        )
        self.assertTrue(is_control_execution_route("POST", f"{_RUNTIME_PREFIX}/teams/t1/run"))
        self.assertTrue(is_control_execution_route("POST", f"{_RUNTIME_PREFIX}/teams/t1/runs"))
        self.assertTrue(is_control_execution_route("POST", f"{_RUNTIME_PREFIX}/teams/t1/test-runs"))
        self.assertTrue(
            is_control_execution_route("POST", f"{_RUNTIME_PREFIX}/teams/t1/runs/r1/retry")
        )
        self.assertFalse(is_control_execution_route("GET", f"{_RUNTIME_PREFIX}/teams/t1/runs/r1"))
        self.assertFalse(is_control_execution_route("GET", f"{_RUNTIME_PREFIX}/health"))

        # Verify deterministic cross-language HMAC vector (must match Go test vector).
        vec = control_execution_org_signature(
            "shared-secret-token",
            "GET",
            "/xnobrain/api/runtime/v1/workflow-executions/events",
            "u_mai",
            "personal-u_mai",
            "",
            "org_acme",
        )
        self.assertEqual(
            verify_control_execution_org(
                "shared-secret-token",
                "GET",
                "/xnobrain/api/runtime/v1/workflow-executions/events",
                "u_mai",
                "personal-u_mai",
                "",
                "org_acme",
                vec,
            ),
            "org_acme",
        )
        # Replaying the exact signature on a different path or method fails closed.
        self.assertEqual(
            verify_control_execution_org(
                "shared-secret-token",
                "POST",
                "/xnobrain/api/runtime/v1/teams/t1/runs/r1/deliveries/execute",
                "u_mai",
                "personal-u_mai",
                "",
                "org_acme",
                vec,
            ),
            "",
        )

        # runtime_gateway._verified_control_execution_org_headers strips forged/duplicate headers.
        path = f"{_RUNTIME_PREFIX}/workflow-executions/events"
        valid_sig = control_execution_org_signature(
            _TOKEN, "GET", path, "u_mai", "personal-u_mai", "", "org_acme"
        )
        relayed = _verified_control_execution_org_headers(
            [
                SimpleNamespace(name=CONTROL_EXECUTION_ORG_HEADER, values=[b"org_acme"]),
                SimpleNamespace(
                    name=CONTROL_EXECUTION_SIGNATURE_HEADER, values=[valid_sig.encode()]
                ),
            ],
            _TOKEN,
            "GET",
            path,
            "u_mai",
            "personal-u_mai",
            "",
        )
        self.assertEqual(
            relayed,
            [
                (CONTROL_EXECUTION_ORG_HEADER, "org_acme"),
                (CONTROL_EXECUTION_SIGNATURE_HEADER, valid_sig),
            ],
        )
        forged = _verified_control_execution_org_headers(
            [
                SimpleNamespace(name=CONTROL_EXECUTION_ORG_HEADER, values=[b"org_acme"]),
                SimpleNamespace(name=CONTROL_EXECUTION_SIGNATURE_HEADER, values=[b"0" * 64]),
            ],
            _TOKEN,
            "GET",
            path,
            "u_mai",
            "personal-u_mai",
            "",
        )
        self.assertEqual(forged, [])

    async def test_browser_wildcard_and_wrong_org_rejected_across_all_r2_surfaces(self) -> None:
        self._put_team("wf_auth_1")
        async with AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            run_path = f"{_RUNTIME_PREFIX}/teams/wf_auth_1/run"
            feed_path = f"{_RUNTIME_PREFIX}/workflow-executions/events"

            # 1. Browser wildcard (personal OR org principal, valid principal_signature, NO control proof)
            #    MUST be rejected when supplying execution_context.
            for org_claim in ("", "org_acme"):
                browser_run = await client.post(
                    run_path,
                    headers=_browser_wildcard_headers(
                        organization_id=org_claim,
                        extra={
                            # Even if browser attempts to forge control execution headers, fail closed.
                            CONTROL_EXECUTION_ORG_HEADER: "org_acme",
                            CONTROL_EXECUTION_SIGNATURE_HEADER: "a" * 64,
                        },
                    ),
                    json={
                        "task": "Browser forged execution_context",
                        "execution_context": {
                            "organization_id": "org_acme",
                            "result_review": "inherit",
                            "auto_complete_allowed": True,
                        },
                    },
                )
                self.assertEqual(browser_run.status_code, 403)
                self.assertEqual(browser_run.json()["error"]["code"], "untrusted_execution_context")

            # 2. Browser wildcard MUST be rejected on execution event feed.
            for org_claim in ("", "org_acme"):
                browser_feed = await client.get(
                    feed_path,
                    headers=_browser_wildcard_headers(organization_id=org_claim),
                )
                self.assertEqual(browser_feed.status_code, 403)
                self.assertEqual(browser_feed.json()["error"]["code"], "trusted_control_required")

            # 3. Signed Control call with personal workspace principal (organization_id="")
            #    and scoped org proof SUCCEEDS and binds org_id="org_acme".
            async def fake_chat(agent_id: str, request: dict) -> dict:
                return {"response": "Ready for review"}

            with patch.object(self.agents, "chat", side_effect=fake_chat):
                signed_run = await client.post(
                    run_path,
                    headers=_control_signed_headers("POST", run_path, scoped_org="org_acme"),
                    json={
                        "task": "Trusted Control run",
                        "execution_context": {
                            "organization_id": "org_acme",
                            "workflow_id": "wf_auth_1",
                            "workflow_version": 1,
                            "result_review": "required",
                            "external_actions": [
                                {
                                    "action_id": "act_1",
                                    "tool_name": "zalo_send",
                                    "destination_digest": "sha256:dest1",
                                }
                            ],
                        },
                    },
                )
            self.assertEqual(signed_run.status_code, 200)

            # 4. Signed Control call with mismatched body org_id is rejected 403 organization_mismatch.
            wrong_body_org = await client.post(
                run_path,
                headers=_control_signed_headers("POST", run_path, scoped_org="org_acme"),
                json={
                    "task": "Cross-org spoof in body",
                    "execution_context": {"organization_id": "org_other"},
                },
            )
            self.assertEqual(wrong_body_org.status_code, 403)
            self.assertEqual(wrong_body_org.json()["error"]["code"], "organization_mismatch")

            # 5. Signed Control feed for org_acme returns the run; org_other returns 0 events.
            acme_feed = await client.get(
                feed_path,
                headers=_control_signed_headers("GET", feed_path, scoped_org="org_acme"),
            )
            self.assertEqual(acme_feed.status_code, 200)
            events = acme_feed.json()["data"]["events"]
            self.assertTrue(events)
            run_id = events[-1]["run_id"]

            other_feed = await client.get(
                feed_path,
                headers=_control_signed_headers("GET", feed_path, scoped_org="org_other"),
            )
            self.assertEqual(other_feed.status_code, 200)
            self.assertEqual(other_feed.json()["data"]["events"], [])

            summary_path = f"{_RUNTIME_PREFIX}/teams/wf_auth_1/runs/{run_id}/execution"
            deliver_path = f"{_RUNTIME_PREFIX}/teams/wf_auth_1/runs/{run_id}/deliveries/execute"
            reconcile_path = f"{_RUNTIME_PREFIX}/teams/wf_auth_1/runs/{run_id}/deliveries/reconcile"
            retry_path = f"{_RUNTIME_PREFIX}/teams/wf_auth_1/runs/{run_id}/retry"

            # 6. Browser wildcard rejected on summary, delivery execute, reconcile, and org retry.
            browser_summary = await client.get(
                summary_path, headers=_browser_wildcard_headers(organization_id="org_acme")
            )
            self.assertEqual(browser_summary.status_code, 403)
            self.assertEqual(browser_summary.json()["error"]["code"], "trusted_control_required")

            # Signed Control summary for org_acme succeeds; org_other fails closed 403.
            signed_summary = await client.get(
                summary_path,
                headers=_control_signed_headers("GET", summary_path, scoped_org="org_acme"),
            )
            self.assertEqual(signed_summary.status_code, 200)
            summary_data = signed_summary.json()["data"]

            wrong_org_summary = await client.get(
                summary_path,
                headers=_control_signed_headers("GET", summary_path, scoped_org="org_other"),
            )
            self.assertEqual(wrong_org_summary.status_code, 403)
            self.assertEqual(wrong_org_summary.json()["error"]["code"], "organization_mismatch")

            delivery_body = {
                "approval_id": "ap_1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run_id,
                "content_digest": summary_data["content_digest"],
                "artifact_digests": [],
                "payload_digest": summary_data["pending_actions"][0]["payload_digest"],
                "destination_digest": summary_data["pending_actions"][0]["destination_digest"],
                "action_id": summary_data["pending_actions"][0]["action_id"],
                "idempotency_key": "idem_1",
            }
            browser_deliver = await client.post(
                deliver_path,
                headers=_browser_wildcard_headers(organization_id="org_acme"),
                json=delivery_body,
            )
            self.assertEqual(browser_deliver.status_code, 403)
            self.assertEqual(browser_deliver.json()["error"]["code"], "trusted_control_required")

            wrong_org_deliver = await client.post(
                deliver_path,
                headers=_control_signed_headers("POST", deliver_path, scoped_org="org_other"),
                json=delivery_body,
            )
            self.assertEqual(wrong_org_deliver.status_code, 403)
            self.assertEqual(wrong_org_deliver.json()["error"]["code"], "organization_mismatch")

            browser_reconcile = await client.post(
                reconcile_path,
                headers=_browser_wildcard_headers(organization_id="org_acme"),
                json={"action_id": "act_1", "confirmed_delivered": False},
            )
            self.assertEqual(browser_reconcile.status_code, 403)
            self.assertEqual(browser_reconcile.json()["error"]["code"], "trusted_control_required")

            wrong_org_reconcile = await client.post(
                reconcile_path,
                headers=_control_signed_headers("POST", reconcile_path, scoped_org="org_other"),
                json={"action_id": "act_1", "confirmed_delivered": False},
            )
            self.assertEqual(wrong_org_reconcile.status_code, 403)
            self.assertEqual(wrong_org_reconcile.json()["error"]["code"], "organization_mismatch")

            browser_retry = await client.post(
                retry_path,
                headers=_browser_wildcard_headers(organization_id="org_acme"),
                json={},
            )
            self.assertEqual(browser_retry.status_code, 403)
            self.assertEqual(browser_retry.json()["error"]["code"], "trusted_control_required")

            wrong_org_retry = await client.post(
                retry_path,
                headers=_control_signed_headers("POST", retry_path, scoped_org="org_other"),
                json={},
            )
            self.assertEqual(wrong_org_retry.status_code, 403)
            self.assertEqual(wrong_org_retry.json()["error"]["code"], "organization_mismatch")


if __name__ == "__main__":
    unittest.main()
