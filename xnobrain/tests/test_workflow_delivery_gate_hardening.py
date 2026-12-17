"""Dedicated hardening tests for WorkflowDeliveryGateService send & reconcile."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import unittest
from pathlib import Path
from typing import Any

from xnobrain.repositories.base import StoreError
from xnobrain.repositories.workflow_execution import WorkflowExecutionRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.workflow_delivery_gate import (
    WorkflowDeliveryGateService,
    WorkflowInvocationGate,
    compute_content_digest,
    compute_destination_digest,
)


class WorkflowDeliveryGateHardeningTests(unittest.IsolatedAsyncioTestCase):
    """Verify digest delivery keys, pre-send reservations, restart reconciliation, and multi-dest."""

    def test_registered_document_tools_require_explicit_project_toolset(self):
        from xnobrain.integrations.project_document_tools import READ_ONLY_TOOL_NAMES, TOOLSET_NAME

        for test, review in ((True, False), (False, True), (True, True)):
            gate = WorkflowInvocationGate("run", None, test, review, (TOOLSET_NAME,), ())
            for name in READ_ONLY_TOOL_NAMES:
                self.assertTrue(gate.is_tool_allowed(name), name)
            self.assertFalse(gate.is_tool_allowed("project_document_send"))
            gate.allowed_toolsets = ()
            for name in READ_ONLY_TOOL_NAMES:
                self.assertFalse(gate.is_tool_allowed(name), name)

    async def test_pre_send_reservation_persisted_before_await_and_blocks_concurrent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            repo = WorkflowExecutionRepository(data_dir)
            gate = WorkflowDeliveryGateService(repo)

            run_id = "run-reserve-1"
            content_digest = compute_content_digest("Daily executive report")
            dest_digest = compute_destination_digest({"channel": "email", "to": "a@acme.vn"})
            gate.record_pending_delivery(
                run_id=run_id,
                workflow_id="wf-1",
                workflow_version=1,
                output_text="Daily executive report",
                actions=[
                    {
                        "action_id": "act-email",
                        "tool_name": "email:send",
                        "target": {"channel": "email", "to": "a@acme.vn"},
                        "destination_digest": dest_digest,
                        "artifact_digests": ["sha256:file-a"],
                    }
                ],
                artifact_digests=["sha256:file-a"],
            )

            expected_key = hashlib.sha256(
                f"{run_id}\n{content_digest}\nact-email".encode()
            ).hexdigest()
            cmd = {
                "approval_id": "wra-1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run_id,
                "workflow_id": "wf-1",
                "workflow_version": 1,
                "content_digest": content_digest,
                "artifact_digests": ["sha256:file-a"],
                "payload_digest": compute_destination_digest({}),
                "destination_digest": dest_digest,
                "action_id": "act-email",
                "idempotency_key": expected_key,
                "permissions_verified": True,
            }

            entered = asyncio.Event()
            release = asyncio.Event()
            send_count = 0
            observed_disk_record: dict[str, Any] | None = None

            async def slow_executor(_action: Any, _cmd: Any) -> dict[str, Any]:
                nonlocal send_count, observed_disk_record
                send_count += 1
                # Read from a brand-new repository instance to prove disk persistence BEFORE await completes.
                disk_repo = WorkflowExecutionRepository(data_dir)
                observed_disk_record = disk_repo.get_delivery(run_id, content_digest, "act-email")
                entered.set()
                await release.wait()
                return {"id": "receipt-1"}

            checking = asyncio.Event()
            deny = asyncio.Event()

            async def late_denial(_cmd):
                checking.set()
                await deny.wait()
                return False

            peer_gate = WorkflowDeliveryGateService(WorkflowExecutionRepository(data_dir))
            delayed = asyncio.create_task(
                peer_gate.execute_approved_delivery(
                    cmd,
                    executor=slow_executor,
                    permission_verifier=late_denial,
                    document_access_verifier=lambda _p: True,
                )
            )
            await asyncio.wait_for(checking.wait(), timeout=5)
            task1 = asyncio.create_task(
                gate.execute_approved_delivery(
                    cmd,
                    executor=slow_executor,
                    permission_verifier=lambda _c: True,
                    document_access_verifier=lambda _p: True,
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5)

            self.assertIsNotNone(observed_disk_record)
            assert observed_disk_record is not None
            self.assertEqual(observed_disk_record["delivery_status"], "unconfirmed")
            self.assertEqual(observed_disk_record["reservation_state"], "in_progress")
            self.assertEqual(observed_disk_record["idempotency_key"], expected_key)
            self.assertTrue(observed_disk_record["reconciliation_required"])

            async def replay():
                peer = WorkflowDeliveryGateService(WorkflowExecutionRepository(data_dir))
                return await peer.execute_approved_delivery(
                    cmd,
                    executor=slow_executor,
                    permission_verifier=lambda _c: True,
                    document_access_verifier=lambda _p: True,
                )

            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*(replay() for _ in range(10)), return_exceptions=True),
                    timeout=5,
                )
                for conflict in results:
                    self.assertIsInstance(conflict, ServiceError)
                    self.assertEqual(conflict.code, "delivery_unconfirmed_reconciliation_required")
            finally:
                release.set()
            result = await task1
            self.assertEqual(result["delivery_status"], "delivered")
            self.assertEqual(result["idempotency_key"], expected_key)
            deny.set()
            late = await asyncio.wait_for(delayed, timeout=5)
            self.assertTrue(late["deduplicated"])
            self.assertFalse(late["executed"])
            self.assertEqual(late["delivery_status"], "delivered")
            self.assertTrue((await replay())["deduplicated"])

            ledger = data_dir / "workflow-executions" / "deliveries" / f"{expected_key}.json"
            for broken in ("{", "null", "{}", '{"delivery_status":"failed","run_id":"other"}'):
                ledger.write_text(broken, encoding="utf-8")
                with self.assertRaises(StoreError) as invalid:
                    await replay()
                self.assertEqual(invalid.exception.code, "delivery_ledger_unavailable")
                self.assertEqual(ledger.read_text(encoding="utf-8"), broken)
            self.assertEqual(send_count, 1)

    async def test_interrupted_send_survives_restart_and_reconciles_without_duplicate(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            repo1 = WorkflowExecutionRepository(data_dir)
            gate1 = WorkflowDeliveryGateService(repo1)

            run_id = "run-crash-1"
            content_digest = compute_content_digest("Crash test payload")
            dest_a = compute_destination_digest({"destination": "email:a@acme.vn"})
            dest_b = compute_destination_digest({"destination": "slack:#ops"})
            gate1.record_pending_delivery(
                run_id=run_id,
                workflow_id="wf-1",
                workflow_version=2,
                output_text="Crash test payload",
                actions=[
                    {
                        "action_id": "act-a",
                        "tool_name": "email:send",
                        "target": {"destination": "email:a@acme.vn"},
                        "destination_digest": dest_a,
                        "artifact_digests": ["sha256:only-a"],
                    },
                    {
                        "action_id": "act-b",
                        "tool_name": "slack:post",
                        "target": {"destination": "slack:#ops"},
                        "destination_digest": dest_b,
                        "artifact_digests": ["sha256:only-b"],
                    },
                ],
                artifact_digests=["sha256:only-a", "sha256:only-b"],
            )

            key_a = hashlib.sha256(f"{run_id}\n{content_digest}\nact-a".encode()).hexdigest()
            key_b = hashlib.sha256(f"{run_id}\n{content_digest}\nact-b".encode()).hexdigest()

            cmd_a = {
                "approval_id": "wra-2",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run_id,
                "workflow_id": "wf-1",
                "workflow_version": 2,
                "content_digest": content_digest,
                "artifact_digests": ["sha256:only-a"],
                "payload_digest": compute_destination_digest({}),
                "destination_digest": dest_a,
                "action_id": "act-a",
                "idempotency_key": key_a,
                "permissions_verified": True,
            }
            cmd_b = {
                "approval_id": "wra-2",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run_id,
                "workflow_id": "wf-1",
                "workflow_version": 2,
                "content_digest": content_digest,
                "artifact_digests": ["sha256:only-b"],
                "payload_digest": compute_destination_digest({}),
                "destination_digest": dest_b,
                "action_id": "act-b",
                "idempotency_key": key_b,
                "permissions_verified": True,
            }

            # Union file set for act-a MUST be rejected with 409 delivery_binding_mismatch (no send).
            union_send_calls = 0

            async def union_exec(_a: Any, _c: Any) -> dict[str, Any]:
                nonlocal union_send_calls
                union_send_calls += 1
                return {"id": "never"}

            with self.assertRaises(ServiceError) as mismatch:
                await gate1.execute_approved_delivery(
                    {**cmd_a, "artifact_digests": ["sha256:only-a", "sha256:only-b"]},
                    executor=union_exec,
                    permission_verifier=lambda _c: True,
                    document_access_verifier=lambda _p: True,
                )
            self.assertEqual(mismatch.exception.code, "delivery_binding_mismatch")
            self.assertEqual(union_send_calls, 0)

            # Simulate crash/cancellation mid-send on both act-a and act-b.
            send_counts = {"act-a": 0, "act-b": 0}

            async def crashing_executor(action: Any, _cmd: Any) -> dict[str, Any]:
                send_counts[str(action["action_id"])] += 1
                raise asyncio.CancelledError("simulated process crash during external send")

            for cmd in (cmd_a, cmd_b):
                with self.assertRaises(asyncio.CancelledError):
                    await gate1.execute_approved_delivery(
                        cmd,
                        executor=crashing_executor,
                        permission_verifier=lambda _c: True,
                        document_access_verifier=lambda _p: True,
                    )

            # Simulate Runtime restart: fresh repository + gate over the same data_dir.
            repo2 = WorkflowExecutionRepository(data_dir)
            gate2 = WorkflowDeliveryGateService(repo2)

            async def ok_executor(action: Any, _cmd: Any) -> dict[str, Any]:
                send_counts[str(action["action_id"])] += 1
                return {"id": f"ok-{action['action_id']}"}

            # After restart, blind retry on interrupted act-a MUST be refused (no duplicate send).
            with self.assertRaises(ServiceError) as blocked_retry:
                await gate2.execute_approved_delivery(
                    cmd_a,
                    executor=ok_executor,
                    permission_verifier=lambda _c: True,
                    document_access_verifier=lambda _p: True,
                )
            self.assertEqual(
                blocked_retry.exception.code, "delivery_unconfirmed_reconciliation_required"
            )
            self.assertEqual(send_counts["act-a"], 1)

            # Reconcile act-a as confirmed delivered -> subsequent call deduplicates with zero extra send.
            rec_a = gate2.reconcile_unconfirmed_delivery(
                run_id,
                {
                    "action_id": "act-a",
                    "confirmed_delivered": True,
                    "receipt_id": "dest-receipt-a",
                    "reconciled_by": "operator-1",
                },
            )
            self.assertEqual(rec_a["delivery_status"], "delivered")
            self.assertEqual(rec_a["idempotency_key"], key_a)

            dup_a = await gate2.execute_approved_delivery(
                cmd_a,
                executor=ok_executor,
                permission_verifier=lambda _c: True,
                document_access_verifier=lambda _p: True,
            )
            self.assertTrue(dup_a["deduplicated"])
            self.assertFalse(dup_a["executed"])
            self.assertEqual(send_counts["act-a"], 1)

            # Reconcile act-b as NOT delivered -> unlocks safe retry -> delivers once.
            rec_b = gate2.reconcile_unconfirmed_delivery(
                run_id,
                {
                    "action_id": "act-b",
                    "confirmed_delivered": False,
                    "reconciled_by": "operator-1",
                },
            )
            self.assertEqual(rec_b["delivery_status"], "failed")
            self.assertEqual(rec_b["idempotency_key"], key_b)

            delivered_b = await gate2.execute_approved_delivery(
                cmd_b,
                executor=ok_executor,
                permission_verifier=lambda _c: True,
                document_access_verifier=lambda _p: True,
            )
            self.assertEqual(delivered_b["delivery_status"], "delivered")
            self.assertTrue(delivered_b["executed"])
            self.assertEqual(send_counts["act-b"], 2)

    async def test_ambiguous_timeout_and_unknown_errors_never_auto_retry_and_payload_digest_bound(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            repo = WorkflowExecutionRepository(data_dir)
            gate = WorkflowDeliveryGateService(repo)

            run_id = "run-timeout-1"
            output_text = "Quarterly   finance   summary\nwith key metrics"
            content_digest = compute_content_digest(output_text)
            payload = {"to": "cfo@acme.vn", "subject": "Q4", "body": "Attached"}
            payload_digest = compute_destination_digest(payload)
            dest_digest = compute_destination_digest(
                {"tool_name": "email:send", "to": "cfo@acme.vn"}
            )

            state = gate.record_pending_delivery(
                run_id=run_id,
                workflow_id="wf-1",
                workflow_version=1,
                output_text=output_text,
                actions=[
                    {
                        "action_id": "act-timeout",
                        "tool_name": "email:send",
                        "target": {"tool_name": "email:send", "to": "cfo@acme.vn"},
                        "destination_digest": dest_digest,
                        "payload": payload,
                        "payload_digest": payload_digest,
                        "artifact_digests": ["sha256:q4.pdf"],
                    },
                    {
                        "action_id": "act-bad-req",
                        "tool_name": "email:send",
                        "target": {"tool_name": "email:send", "to": "cfo@acme.vn"},
                        "destination_digest": dest_digest,
                        "payload": payload,
                        "payload_digest": payload_digest,
                        "artifact_digests": ["sha256:q4.pdf"],
                    },
                ],
                artifact_digests=["sha256:q4.pdf"],
            )
            self.assertEqual(state["result_summary"], "Quarterly finance summary with key metrics")
            self.assertEqual(state["content_digest"], content_digest)
            self.assertEqual(state["pending_actions"][0]["payload_digest"], payload_digest)
            self.assertNotEqual(payload_digest, content_digest)

            key_timeout = hashlib.sha256(
                f"{run_id}\n{content_digest}\nact-timeout".encode()
            ).hexdigest()
            cmd_timeout = {
                "approval_id": "wra-t1",
                "approval_type": "workflow_result",
                "decision": "approved",
                "run_id": run_id,
                "workflow_id": "wf-1",
                "workflow_version": 1,
                "content_digest": content_digest,
                "payload_digest": payload_digest,
                "artifact_digests": ["sha256:q4.pdf"],
                "destination_digest": dest_digest,
                "action_id": "act-timeout",
                "idempotency_key": key_timeout,
                "permissions_verified": True,
            }

            # Tampered payload_digest MUST be rejected with 409 delivery_binding_mismatch and 0 sends.
            send_calls = 0

            async def counting_timeout_executor(_action: Any, _cmd: Any) -> dict[str, Any]:
                nonlocal send_calls
                send_calls += 1
                raise TimeoutError("upstream read timed out after request sent")

            with self.assertRaises(ServiceError) as bad_payload:
                await gate.execute_approved_delivery(
                    {**cmd_timeout, "payload_digest": "sha256:tampered"},
                    executor=counting_timeout_executor,
                    permission_verifier=lambda _c: True,
                    document_access_verifier=lambda _p: True,
                )
            self.assertEqual(bad_payload.exception.status, 409)
            self.assertEqual(bad_payload.exception.code, "delivery_binding_mismatch")
            self.assertEqual(send_calls, 0)

            original = state["pending_actions"][0]
            for changed in (
                {"payload": {**payload, "body": "unapproved"}},
                {"target": {**original["target"], "to": "other@acme.vn"}},
                {"payload": None},
                {"target": None},
                {"action_id": original["action_id"]},
            ):
                actions = list(state["pending_actions"])
                if "action_id" in changed:
                    actions.append(dict(original))
                else:
                    actions[0] = {**original, **changed}
                repo.put_run_state(run_id, {**state, "pending_actions": actions})
                with self.assertRaises(ServiceError) as corrupt:
                    await gate.execute_approved_delivery(
                        cmd_timeout,
                        executor=counting_timeout_executor,
                        permission_verifier=lambda _c: True,
                        document_access_verifier=lambda _p: True,
                    )
                self.assertEqual(corrupt.exception.code, "delivery_binding_mismatch")
                self.assertEqual(send_calls, 0)
                self.assertIsNone(repo.get_delivery(run_id, content_digest, "act-timeout"))

            state["document_access_context"] = {"binding_id": "original"}
            state["document_references"] = [{"file_id": "one"}, {"file_id": "two"}]
            repo.put_run_state(run_id, state)
            for override in (
                {"document_access_context": {"binding_id": "other"}},
                {"document_references": [{"file_id": "one"}]},
            ):
                with self.assertRaises(ServiceError) as changed:
                    await gate.execute_approved_delivery(
                        {**cmd_timeout, **override},
                        executor=counting_timeout_executor,
                        permission_verifier=lambda _c: True,
                        document_access_verifier=lambda _p: True,
                    )
                self.assertEqual(changed.exception.code, "delivery_binding_mismatch")
                self.assertEqual(send_calls, 0)

            # Ambiguous TimeoutError MUST land in unconfirmed with reconciliation_required=True.
            timed_out = await gate.execute_approved_delivery(
                cmd_timeout,
                executor=counting_timeout_executor,
                permission_verifier=lambda _c: True,
                document_access_verifier=lambda _p: True,
            )
            self.assertEqual(timed_out["delivery_status"], "unconfirmed")
            self.assertTrue(timed_out["reconciliation_required"])
            self.assertEqual(timed_out["error_code"], "destination_timeout_unconfirmed")
            self.assertEqual(send_calls, 1)

            # Subsequent automatic retry MUST be blocked with 409 until reconciled.
            with self.assertRaises(ServiceError) as blocked:
                await gate.execute_approved_delivery(
                    cmd_timeout,
                    executor=counting_timeout_executor,
                    permission_verifier=lambda _c: True,
                    document_access_verifier=lambda _p: True,
                )
            self.assertEqual(blocked.exception.status, 409)
            self.assertEqual(blocked.exception.code, "delivery_unconfirmed_reconciliation_required")
            self.assertEqual(send_calls, 1)

            # Definite non-ambiguous 400 ServiceError marks failed (reconciliation_required=False).
            key_bad = hashlib.sha256(
                f"{run_id}\n{content_digest}\nact-bad-req".encode()
            ).hexdigest()
            cmd_bad = {
                **cmd_timeout,
                "action_id": "act-bad-req",
                "idempotency_key": key_bad,
            }

            async def definite_400_executor(_action: Any, _cmd: Any) -> dict[str, Any]:
                raise ServiceError("invalid recipient", status=400, code="invalid_recipient")

            failed = await gate.execute_approved_delivery(
                cmd_bad,
                executor=definite_400_executor,
                permission_verifier=lambda _c: True,
                document_access_verifier=lambda _p: True,
            )
            self.assertEqual(failed["delivery_status"], "failed")
            self.assertFalse(failed["reconciliation_required"])
            self.assertEqual(failed["error_code"], "invalid_recipient")


if __name__ == "__main__":
    unittest.main()
