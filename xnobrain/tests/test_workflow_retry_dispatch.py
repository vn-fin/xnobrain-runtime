"""Focused Runtime dispatch tests for TeamRunService.retry_run hardening."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from xnobrain.repositories.files import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.run_admission import RunAdmissionService
from xnobrain.services.team_runs import TeamRunService
from xnobrain.trusted_context import TrustedRequestContext


class _NoopAgents:
    async def chat(self, agent_id: str, prompt: str, **kwargs: Any) -> dict[str, Any]:
        del agent_id, prompt, kwargs
        return {"response": "ok"}


class _FakePlatform:
    def __init__(self, team: dict[str, Any], repo: FileRepository, state_dir: Path) -> None:
        self._team = team
        self.repository = repo
        self.state_dir = state_dir
        self.runtime_updates = SimpleNamespace(require_dispatch=lambda: None)
        self.conversation_runs: Any = None
        self.run_admission: Any = None
        self.team_runs: Any = None
        self.teams = SimpleNamespace(get_team=lambda tid: self._team)

    def get_team(self, team_id: str) -> dict[str, Any]:
        del team_id
        return dict(self._team)

    def _build_team_workflow(
        self, team: dict[str, Any], body: dict[str, Any]
    ) -> list[dict[str, Any]]:
        del body
        return list(team["workflow"])

    def resolve_state_dir(self) -> Path:
        return self.state_dir


class TestWorkflowRetryDispatch(unittest.IsolatedAsyncioTestCase):
    def _setup_service(
        self,
        tmp_dir: str,
        *,
        team_id: str,
        run_id: str,
        prev_ctx: dict[str, Any],
    ) -> tuple[TeamRunService, TrustedRequestContext]:
        repo = FileRepository(Path(tmp_dir), Path(tmp_dir) / "profiles")
        team = {
            "id": team_id,
            "name": "Retry Team",
            "orchestrator_id": "agt_1",
            "members": [{"agent_id": "agt_1", "role": "worker", "enabled": True}],
            "workflow": [
                {
                    "id": "step_1",
                    "role": "worker",
                    "task": "Run step",
                    "agent_id": "agt_1",
                    "needs": [],
                    "allowed_tools": [],
                    "skills": [],
                }
            ],
            "enabled": True,
        }
        platform = _FakePlatform(team, repo, Path(tmp_dir))
        svc = TeamRunService(repo, _NoopAgents(), platform)
        admission = RunAdmissionService(platform)
        platform.run_admission = admission
        platform.team_runs = svc

        repo.put_team_run(
            {
                "id": run_id,
                "team_id": team_id,
                "orchestrator_id": "agt_1",
                "status": "failed",
                "task": "Original task",
                "steps": [],
            }
        )
        svc.execution_events.register_run(
            run_id=run_id,
            team_id=team_id,
            context=prev_ctx,
            workflow_steps=team["workflow"],
            status="failed",
            created_at="2026-12-14T00:00:00Z",
        )
        trusted = TrustedRequestContext(
            subject="u_owner",
            tenant_id="ten_owner",
            organization_id="",
            control_execution_org="org_acme",
        )
        return svc, trusted

    async def test_manual_retry_uses_fresh_binding_exact_attempt_and_preserves_review(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, trusted = self._setup_service(
                tmp,
                team_id="team_man",
                run_id="run_man_1",
                prev_ctx={
                    "org_id": "org_acme",
                    "team_id": "team_sales",
                    "actor_id": "u_owner",
                    "project_id": "prj_1",
                    "binding_id": "peb_old_1",
                    "delegation_id": "peb_old_1",
                    "execution_kind": "workflow_run_manual",
                    "run_kind": "production",
                    "trigger": "manual",
                    "workflow_id": "wf_1",
                    "result_review": "required",
                    "org_result_review_required": True,
                    "attempt": 1,
                    "document_access_context": {
                        "execution_kind": "workflow_run_manual",
                        "organization_id": "org_acme",
                        "project_id": "prj_1",
                        "binding_id": "peb_old_1",
                        "delegation_id": "peb_old_1",
                        "actor_user_id": "u_owner",
                        "attempt": 1,
                    },
                },
            )

            retry_rec = await svc.retry_run(
                "team_man",
                "run_man_1",
                body={
                    "execution_context": {
                        "org_id": "org_acme",
                        "project_id": "prj_1",
                        "actor_id": "u_owner",
                        "execution_kind": "workflow_run_manual",
                        "binding_id": "peb_fresh_2",
                        "delegation_id": "peb_fresh_2",
                        "attempt": 2,
                        "result_review": "inherit",
                        "document_access_context": {
                            "execution_kind": "workflow_run_manual",
                            "organization_id": "org_acme",
                            "project_id": "prj_1",
                            "binding_id": "peb_fresh_2",
                            "delegation_id": "peb_fresh_2",
                            "actor_user_id": "u_owner",
                            "attempt": 2,
                        },
                    }
                },
                trusted_context=trusted,
            )
            saved_ctx = svc._run_contexts[retry_rec["id"]]
            self.assertEqual(saved_ctx["attempt"], 2)
            self.assertEqual(saved_ctx["binding_id"], "peb_fresh_2")
            self.assertEqual(saved_ctx["delegation_id"], "peb_fresh_2")
            self.assertEqual(saved_ctx["result_review"], "required")
            self.assertTrue(saved_ctx["org_result_review_required"])
            doc_ctx = saved_ctx["document_access_context"]
            self.assertEqual(doc_ctx["binding_id"], "peb_fresh_2")
            self.assertEqual(doc_ctx["delegation_id"], "peb_fresh_2")
            self.assertEqual(doc_ctx["attempt"], 2)
            self.assertEqual(doc_ctx["actor_user_id"], "u_owner")

            # Duplicate retry for the same root/attempt must be rejected with 409.
            with self.assertRaises(ServiceError) as dup_err:
                await svc.retry_run(
                    "team_man",
                    "run_man_1",
                    body={
                        "execution_context": {
                            "binding_id": "peb_fresh_3",
                            "attempt": 2,
                        }
                    },
                    trusted_context=trusted,
                )
            self.assertEqual(dup_err.exception.status, 409)
            self.assertEqual(dup_err.exception.code, "workflow_run_already_retried")

    async def test_retry_rejects_reused_binding_and_never_inherits_old_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, trusted = self._setup_service(
                tmp,
                team_id="team_bind",
                run_id="run_bind_1",
                prev_ctx={
                    "org_id": "org_acme",
                    "actor_id": "u_owner",
                    "project_id": "prj_1",
                    "binding_id": "peb_old_1",
                    "delegation_id": "peb_old_1",
                    "execution_kind": "workflow_run_manual",
                    "workflow_id": "wf_1",
                    "attempt": 1,
                },
            )

            with self.assertRaises(ServiceError) as reuse_err:
                await svc.retry_run(
                    "team_bind",
                    "run_bind_1",
                    body={"execution_context": {"binding_id": "peb_old_1", "attempt": 2}},
                    trusted_context=trusted,
                )
            self.assertEqual(reuse_err.exception.status, 409)
            self.assertEqual(reuse_err.exception.code, "stale_execution_binding")

            # Omitting binding_id must never silently inherit peb_old_1.
            retry_rec = await svc.retry_run(
                "team_bind",
                "run_bind_1",
                body={"execution_context": {"attempt": 2}},
                trusted_context=trusted,
            )
            saved_ctx = svc._run_contexts[retry_rec["id"]]
            self.assertIsNone(saved_ctx["binding_id"])
            self.assertIsNone(saved_ctx["delegation_id"])
            self.assertNotIn("binding_id", saved_ctx["document_access_context"])

    async def test_retry_rejects_scheduled_downgrade_attempt_mismatch_and_nested_conflict(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, trusted = self._setup_service(
                tmp,
                team_id="team_sched",
                run_id="run_sched_1",
                prev_ctx={
                    "org_id": "org_acme",
                    "actor_id": None,
                    "delegator_user_id": "u_delegator",
                    "project_id": "prj_1",
                    "binding_id": "peb_s1",
                    "execution_kind": "workflow_run_schedule",
                    "run_kind": "schedule",
                    "trigger": "schedule",
                    "workflow_id": "wf_sched",
                    "attempt": 1,
                },
            )

            with self.assertRaises(ServiceError) as downgrade_err:
                await svc.retry_run(
                    "team_sched",
                    "run_sched_1",
                    body={
                        "execution_context": {
                            "execution_kind": "workflow_run_manual",
                            "binding_id": "peb_s2",
                            "attempt": 2,
                        }
                    },
                    trusted_context=trusted,
                )
            self.assertEqual(downgrade_err.exception.status, 409)
            self.assertEqual(downgrade_err.exception.code, "scheduled_identity_downgrade")

            with self.assertRaises(ServiceError) as actor_err:
                await svc.retry_run(
                    "team_sched",
                    "run_sched_1",
                    body={
                        "execution_context": {
                            "actor_id": "u_owner",
                            "binding_id": "peb_s2",
                            "attempt": 2,
                        }
                    },
                    trusted_context=trusted,
                )
            self.assertEqual(actor_err.exception.status, 409)
            self.assertEqual(actor_err.exception.code, "scheduled_identity_downgrade")

            with self.assertRaises(ServiceError) as att_err:
                await svc.retry_run(
                    "team_sched",
                    "run_sched_1",
                    body={
                        "execution_context": {
                            "binding_id": "peb_s2",
                            "attempt": 5,
                        }
                    },
                    trusted_context=trusted,
                )
            self.assertEqual(att_err.exception.status, 409)
            self.assertEqual(att_err.exception.code, "retry_attempt_mismatch")

            with self.assertRaises(ServiceError) as nested_err:
                await svc.retry_run(
                    "team_sched",
                    "run_sched_1",
                    body={
                        "execution_context": {
                            "binding_id": "peb_s2",
                            "attempt": 2,
                            "document_access_context": {
                                "binding_id": "peb_other",
                                "attempt": 2,
                            },
                        }
                    },
                    trusted_context=trusted,
                )
            self.assertEqual(nested_err.exception.status, 403)
            self.assertEqual(nested_err.exception.code, "document_access_verification_failed")

    async def test_consecutive_retry_attempt_3_via_root_route_preserves_identity(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, trusted = self._setup_service(
                tmp,
                team_id="team_sched_3",
                run_id="run_root_sched",
                prev_ctx={
                    "org_id": "org_acme",
                    "team_id": "team_sales",
                    "actor_id": None,
                    "delegator_user_id": "u_delegator",
                    "project_id": "prj_1",
                    "binding_id": "peb_s1",
                    "delegation_id": "peb_s1",
                    "execution_kind": "workflow_run_schedule",
                    "schedule_id": "sched_task_1",
                    "run_kind": "schedule",
                    "trigger": "schedule",
                    "workflow_id": "wf_sched",
                    "result_review": "required",
                    "org_result_review_required": True,
                    "attempt": 1,
                },
            )
            # Attempt 2 via root route.
            att2 = await svc.retry_run(
                "team_sched_3",
                "run_root_sched",
                body={
                    "execution_context": {
                        "org_id": "org_acme",
                        "project_id": "prj_1",
                        "delegator_user_id": "u_delegator",
                        "execution_kind": "workflow_run_schedule",
                        "binding_id": "peb_s2",
                        "delegation_id": "peb_s2",
                        "attempt": 2,
                        "document_access_context": {
                            "execution_kind": "workflow_run_schedule",
                            "organization_id": "org_acme",
                            "project_id": "prj_1",
                            "binding_id": "peb_s2",
                            "delegation_id": "peb_s2",
                            "delegator_user_id": "u_delegator",
                            "schedule_task_id": "sched_task_1",
                            "attempt": 2,
                        },
                    }
                },
                trusted_context=trusted,
            )
            self.assertEqual(att2["attempt"], 2)
            self.assertEqual(att2["parent_run_id"], "run_root_sched")
            att2_id = att2["id"]

            # While attempt 2 is non-terminal, retrying root MUST be rejected.
            with self.assertRaises(ServiceError) as active_err:
                await svc.retry_run(
                    "team_sched_3",
                    "run_root_sched",
                    body={"execution_context": {"binding_id": "peb_s3", "attempt": 3}},
                    trusted_context=trusted,
                )
            self.assertEqual(active_err.exception.status, 409)
            self.assertEqual(active_err.exception.code, "workflow_run_already_retried")

            # Mark attempt 2 failed so attempt 3 becomes eligible via root route.
            svc._active.pop(att2_id, None)
            rec2 = svc.repository.get_team_run("team_sched_3", att2_id)
            rec2["status"] = "failed"
            svc.repository.put_team_run(rec2)
            svc.execution_events.emit_event(
                run_id=att2_id,
                source="team_run",
                event_type="run.failed",
                status="failed",
                attempt_no=2,
            )

            # Reusing attempt 1 or attempt 2 binding_id on attempt 3 MUST fail.
            for stale_bid in ("peb_s1", "peb_s2"):
                with self.assertRaises(ServiceError) as stale_err:
                    await svc.retry_run(
                        "team_sched_3",
                        "run_root_sched",
                        body={"execution_context": {"binding_id": stale_bid, "attempt": 3}},
                        trusted_context=trusted,
                    )
                self.assertEqual(stale_err.exception.status, 409)
                self.assertEqual(stale_err.exception.code, "stale_execution_binding")

            # Sending attempt=2 when attempt 2 already failed MUST fail with mismatch.
            with self.assertRaises(ServiceError) as mismatch_err:
                await svc.retry_run(
                    "team_sched_3",
                    "run_root_sched",
                    body={"execution_context": {"binding_id": "peb_s3", "attempt": 2}},
                    trusted_context=trusted,
                )
            self.assertEqual(mismatch_err.exception.status, 409)
            self.assertEqual(mismatch_err.exception.code, "retry_attempt_mismatch")

            # Attempt 3 via root route succeeds and preserves scheduled identity & review policy!
            att3 = await svc.retry_run(
                "team_sched_3",
                "run_root_sched",
                body={
                    "execution_context": {
                        "org_id": "org_acme",
                        "project_id": "prj_1",
                        "delegator_user_id": "u_delegator",
                        "execution_kind": "workflow_run_schedule",
                        "binding_id": "peb_s3",
                        "delegation_id": "peb_s3",
                        "attempt": 3,
                        "result_review": "inherit",
                        "document_access_context": {
                            "execution_kind": "workflow_run_schedule",
                            "organization_id": "org_acme",
                            "project_id": "prj_1",
                            "binding_id": "peb_s3",
                            "delegation_id": "peb_s3",
                            "delegator_user_id": "u_delegator",
                            "schedule_task_id": "sched_task_1",
                            "attempt": 3,
                        },
                    }
                },
                trusted_context=trusted,
            )
            self.assertEqual(att3["attempt"], 3)
            self.assertEqual(att3["parent_run_id"], "run_root_sched")
            ctx3 = svc._run_contexts[att3["id"]]
            self.assertEqual(ctx3["execution_kind"], "workflow_run_schedule")
            self.assertIsNone(ctx3["actor_id"])
            self.assertEqual(ctx3["delegator_user_id"], "u_delegator")
            self.assertEqual(ctx3["schedule_id"], "sched_task_1")
            self.assertEqual(ctx3["result_review"], "required")
            self.assertTrue(ctx3["org_result_review_required"])
            self.assertEqual(ctx3["document_access_context"]["schedule_task_id"], "sched_task_1")

    async def test_concurrent_duplicate_retry_blocks_second_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, trusted = self._setup_service(
                tmp,
                team_id="team_conc",
                run_id="run_conc_1",
                prev_ctx={
                    "org_id": "org_acme",
                    "team_id": "team_sales",
                    "actor_id": "u_owner",
                    "project_id": "prj_1",
                    "binding_id": "peb_c1",
                    "execution_kind": "workflow_run_manual",
                    "workflow_id": "wf_conc",
                    "attempt": 1,
                },
            )
            entered = asyncio.Event()
            release = asyncio.Event()
            orig_start = svc.start_run

            async def _slow_start(*args: Any, **kwargs: Any) -> dict[str, Any]:
                entered.set()
                await release.wait()
                return await orig_start(*args, **kwargs)

            svc.start_run = _slow_start  # type: ignore[method-assign]

            task1 = asyncio.create_task(
                svc.retry_run(
                    "team_conc",
                    "run_conc_1",
                    body={"execution_context": {"binding_id": "peb_c2a", "attempt": 2}},
                    trusted_context=trusted,
                )
            )
            await entered.wait()

            with self.assertRaises(ServiceError) as dup_err:
                await svc.retry_run(
                    "team_conc",
                    "run_conc_1",
                    body={"execution_context": {"binding_id": "peb_c2b", "attempt": 2}},
                    trusted_context=trusted,
                )
            self.assertEqual(dup_err.exception.status, 409)
            self.assertEqual(dup_err.exception.code, "workflow_run_already_retried")

            release.set()
            rec = await task1
            self.assertEqual(rec["attempt"], 2)

    async def test_attempt_3_via_root_succeeds_after_more_than_100_newer_team_runs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, trusted = self._setup_service(
                tmp,
                team_id="team_lineage_100",
                run_id="run_root_cap",
                prev_ctx={
                    "org_id": "org_acme",
                    "team_id": "team_sales",
                    "actor_id": None,
                    "delegator_user_id": "u_delegator",
                    "project_id": "prj_cap_1",
                    "binding_id": "peb_cap_1",
                    "delegation_id": "peb_cap_1",
                    "execution_kind": "workflow_run_schedule",
                    "schedule_id": "sched_cap_1",
                    "run_kind": "schedule",
                    "trigger": "schedule",
                    "workflow_id": "wf_cap",
                    "result_review": "required",
                    "org_result_review_required": True,
                    "attempt": 1,
                },
            )
            # Attempt 2 via root route.
            att2 = await svc.retry_run(
                "team_lineage_100",
                "run_root_cap",
                body={
                    "execution_context": {
                        "org_id": "org_acme",
                        "project_id": "prj_cap_1",
                        "delegator_user_id": "u_delegator",
                        "execution_kind": "workflow_run_schedule",
                        "binding_id": "peb_cap_2",
                        "delegation_id": "peb_cap_2",
                        "attempt": 2,
                        "document_access_context": {
                            "execution_kind": "workflow_run_schedule",
                            "organization_id": "org_acme",
                            "project_id": "prj_cap_1",
                            "binding_id": "peb_cap_2",
                            "delegation_id": "peb_cap_2",
                            "delegator_user_id": "u_delegator",
                            "schedule_task_id": "sched_cap_1",
                            "attempt": 2,
                        },
                    }
                },
                trusted_context=trusted,
            )
            att2_id = att2["id"]
            self.assertEqual(att2["attempt"], 2)

            # Create 115 newer unrelated team runs (exceeds 100-item list_team_runs cap
            # and TEAM_RUN_RETENTION) and clear in-memory contexts to simulate restart.
            root_team_run = svc.repository.get_team_run("team_lineage_100", "run_root_cap")
            start = datetime.now(UTC) + timedelta(days=1)
            for idx in range(115):
                svc.repository.put_team_run(
                    {
                        "id": f"run_noise_{idx:03d}",
                        "team_id": "team_lineage_100",
                        "orchestrator_id": "agt_1",
                        "status": "completed",
                        "task": f"Unrelated run {idx}",
                        "steps": [],
                        "created_at": (start + timedelta(seconds=idx)).isoformat(),
                    }
                )
            # Re-store root team run so get_run(team, root) resolves while att2 is outside
            # the 100 most recent team runs (and pruned from team_runs/).
            svc.repository.put_team_run(root_team_run)
            recent_ids = {
                item["id"] for item in svc.repository.list_team_runs("team_lineage_100", limit=200)
            }
            self.assertNotIn(att2_id, recent_ids)
            svc._active.pop(att2_id, None)
            svc._run_contexts.clear()

            # Non-terminal attempt 2 must still block duplicate retry via persisted lineage.
            with self.assertRaises(ServiceError) as active_err:
                await svc.retry_run(
                    "team_lineage_100",
                    "run_root_cap",
                    body={"execution_context": {"binding_id": "peb_cap_3", "attempt": 3}},
                    trusted_context=trusted,
                )
            self.assertEqual(active_err.exception.status, 409)
            self.assertEqual(active_err.exception.code, "workflow_run_already_retried")

            # Mark attempt 2 failed in durable execution events.
            svc.execution_events.emit_event(
                run_id=att2_id,
                source="team_run",
                event_type="run.failed",
                status="failed",
                attempt_no=2,
            )

            # Stale attempt 2 binding and duplicate attempt 2 must both be rejected.
            with self.assertRaises(ServiceError) as stale_err:
                await svc.retry_run(
                    "team_lineage_100",
                    "run_root_cap",
                    body={"execution_context": {"binding_id": "peb_cap_2", "attempt": 3}},
                    trusted_context=trusted,
                )
            self.assertEqual(stale_err.exception.status, 409)
            self.assertEqual(stale_err.exception.code, "stale_execution_binding")

            with self.assertRaises(ServiceError) as dup_att_err:
                await svc.retry_run(
                    "team_lineage_100",
                    "run_root_cap",
                    body={"execution_context": {"binding_id": "peb_cap_3", "attempt": 2}},
                    trusted_context=trusted,
                )
            self.assertEqual(dup_att_err.exception.status, 409)
            self.assertEqual(dup_att_err.exception.code, "retry_attempt_mismatch")

            # Attempt 3 via root succeeds and preserves scheduled identity & lineage.
            att3 = await svc.retry_run(
                "team_lineage_100",
                "run_root_cap",
                body={
                    "execution_context": {
                        "org_id": "org_acme",
                        "project_id": "prj_cap_1",
                        "delegator_user_id": "u_delegator",
                        "execution_kind": "workflow_run_schedule",
                        "binding_id": "peb_cap_3",
                        "delegation_id": "peb_cap_3",
                        "attempt": 3,
                        "document_access_context": {
                            "execution_kind": "workflow_run_schedule",
                            "organization_id": "org_acme",
                            "project_id": "prj_cap_1",
                            "binding_id": "peb_cap_3",
                            "delegation_id": "peb_cap_3",
                            "delegator_user_id": "u_delegator",
                            "schedule_task_id": "sched_cap_1",
                            "attempt": 3,
                        },
                    }
                },
                trusted_context=trusted,
            )
            self.assertEqual(att3["attempt"], 3)
            self.assertEqual(att3["parent_run_id"], "run_root_cap")
            lineage = svc.execution_events.get_lineage("run_root_cap")
            self.assertIsNotNone(lineage)
            assert lineage is not None
            self.assertEqual(len(lineage["attempts"]), 3)

            # Mark attempt 3 failed and ensure retrying older child attempt 2 is blocked.
            svc._active.pop(att3["id"], None)
            svc.execution_events.emit_event(
                run_id=att3["id"],
                source="team_run",
                event_type="run.failed",
                status="failed",
                attempt_no=3,
            )
            svc.repository.put_team_run(
                {
                    "id": att2_id,
                    "parent_run_id": "run_root_cap",
                    "attempt": 2,
                    "team_id": "team_lineage_100",
                    "orchestrator_id": "agt_1",
                    "status": "failed",
                    "task": "Original task",
                    "steps": [],
                }
            )
            with self.assertRaises(ServiceError) as old_child_err:
                await svc.retry_run(
                    "team_lineage_100",
                    att2_id,
                    body={"execution_context": {"binding_id": "peb_cap_4", "attempt": 3}},
                    trusted_context=trusted,
                )
            self.assertEqual(old_child_err.exception.status, 409)
            self.assertEqual(old_child_err.exception.code, "workflow_run_already_retried")

    async def test_backward_compatible_lineage_lookup_without_lineage_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, trusted = self._setup_service(
                tmp,
                team_id="team_legacy_lin",
                run_id="run_legacy_root",
                prev_ctx={
                    "org_id": "org_acme",
                    "team_id": "team_sales",
                    "actor_id": "u_owner",
                    "project_id": "prj_leg_1",
                    "binding_id": "peb_leg_1",
                    "execution_kind": "workflow_run_manual",
                    "workflow_id": "wf_leg",
                    "attempt": 1,
                },
            )
            # Simulate a pre-index persisted child run (attempt 2) in workflow-executions/runs/
            # with NO lineages/ file and NO root_state["attempts"] entry for attempt 2.
            svc.execution_events.register_run(
                run_id="run_legacy_child_2",
                team_id="team_legacy_lin",
                context={
                    "org_id": "org_acme",
                    "team_id": "team_sales",
                    "actor_id": "u_owner",
                    "project_id": "prj_leg_1",
                    "binding_id": "peb_leg_2",
                    "execution_kind": "workflow_run_manual",
                    "workflow_id": "wf_leg",
                    "parent_run_id": "run_legacy_root",
                    "run_kind": "retry",
                    "trigger": "retry",
                    "attempt": 2,
                },
                workflow_steps=svc.platform.get_team("team_legacy_lin")["workflow"],
                status="failed",
                created_at="2026-12-14T00:05:00Z",
            )
            # Remove the lineage index and restore root_state to legacy single-attempt shape.
            lineage_file = svc.execution_repository.lineages_dir / "run_legacy_root.json"
            if lineage_file.is_file():
                lineage_file.unlink()
            root_st = svc.execution_repository.get_run_state("run_legacy_root")
            assert root_st is not None
            root_st["attempts"] = [
                a for a in root_st.get("attempts", []) if a.get("run_id") == "run_legacy_root"
            ]
            svc.execution_repository.put_run_state("run_legacy_root", root_st)
            if lineage_file.is_file():
                lineage_file.unlink()

            # Retrying root must discover legacy attempt 2 via runs/ scan and advance to attempt 3.
            with self.assertRaises(ServiceError) as stale_err:
                await svc.retry_run(
                    "team_legacy_lin",
                    "run_legacy_root",
                    body={"execution_context": {"binding_id": "peb_leg_2", "attempt": 3}},
                    trusted_context=trusted,
                )
            self.assertEqual(stale_err.exception.status, 409)
            self.assertEqual(stale_err.exception.code, "stale_execution_binding")

            att3 = await svc.retry_run(
                "team_legacy_lin",
                "run_legacy_root",
                body={"execution_context": {"binding_id": "peb_leg_3", "attempt": 3}},
                trusted_context=trusted,
            )
            self.assertEqual(att3["attempt"], 3)
            self.assertEqual(att3["parent_run_id"], "run_legacy_root")
