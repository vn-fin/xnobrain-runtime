"""Regressions for workflow test admission, worker imports, and conversation uploads."""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from xnobrain.integrations.run_admission import current_admission
from xnobrain.services.base import ServiceError
from xnobrain.services.conversations import ConversationsServiceMixin
from xnobrain.services.run_admission import RunAdmissionService

ROOT = Path(__file__).resolve().parents[2]


def _capacity(client):
    capacity = RunAdmissionService.__new__(RunAdmissionService)
    capacity.client = client
    return capacity


class EphemeralAdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.offer = {"id": "adm_1", "state": "offered", "nonce": "n"}
        self.client = Mock()
        self.client.register = AsyncMock(return_value=self.offer)
        self.client.claim = AsyncMock(return_value={**self.offer, "state": "starting"})
        self.client.receipt = AsyncMock(return_value={})

    async def test_admitted_lineage_lasts_for_the_test_run(self):
        with (
            patch.dict(os.environ, {"RUNTIME_WORKSPACE_ID": "ws"}),
            patch("xnobrain.integrations.rebalance_cli.data_root"),
            patch("xnobrain.repositories.custom_page_locks.acquire", return_value=os.dup(0)),
        ):
            async with _capacity(self.client).admit_ephemeral("trun_1", kind="team") as grant:
                self.assertIsNotNone(current_admission())
                self.assertEqual(grant["id"], "adm_1")
            self.assertIsNone(current_admission())
        self.client.register.assert_awaited_once_with("trun_1", "team", immediate=True)
        states = [call.args[1] for call in self.client.receipt.await_args_list]
        self.assertEqual(states, ["running", "finished"])

    async def test_finished_receipt_is_sent_when_the_run_fails(self):
        with (
            patch.dict(os.environ, {"RUNTIME_WORKSPACE_ID": "ws"}),
            patch("xnobrain.integrations.rebalance_cli.data_root"),
            patch("xnobrain.repositories.custom_page_locks.acquire", return_value=os.dup(0)),
        ):
            with self.assertRaises(RuntimeError):
                async with _capacity(self.client).admit_ephemeral("trun_1"):
                    raise RuntimeError("boom")
        self.assertEqual(self.client.receipt.await_args_list[-1].args[1], "finished")

    async def test_rejected_admission_is_generic_and_cancelled(self):
        self.client.register.return_value = {"id": "adm_1", "state": "waiting", "nonce": "n"}
        with patch.dict(os.environ, {"RUNTIME_WORKSPACE_ID": "ws"}):
            with self.assertRaises(ServiceError) as error:
                async with _capacity(self.client).admit_ephemeral("trun_1"):
                    self.fail("rejected run must not execute")
        self.assertEqual(error.exception.code, "capacity_service_unavailable")
        self.client.claim.assert_not_awaited()
        self.client.receipt.assert_awaited_once()
        self.assertEqual(self.client.receipt.await_args.args[1], "cancelled")

    async def test_control_failure_is_reported_as_unavailable(self):
        self.client.register.side_effect = ServiceError("x", status=429, code="capacity_queue_full")
        with patch.dict(os.environ, {"RUNTIME_WORKSPACE_ID": "ws"}):
            with self.assertRaises(ServiceError) as error:
                async with _capacity(self.client).admit_ephemeral("trun_1"):
                    self.fail("rejected run must not execute")
        self.assertEqual(error.exception.status, 503)

    async def test_unmanaged_runtime_needs_no_control_admission(self):
        with patch.dict(os.environ, {"RUNTIME_WORKSPACE_ID": ""}):
            async with _capacity(self.client).admit_ephemeral("trun_1") as grant:
                self.assertIsNone(grant)
        self.client.register.assert_not_awaited()


class WorkerImportTests(unittest.TestCase):
    def test_run_admission_imports_first_in_a_fresh_worker(self):
        # The kanban worker imports run_admission before any service module.
        result = subprocess.run(
            [sys.executable, "-c", "import xnobrain.integrations.run_admission"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])


class ConversationAttachmentTests(unittest.TestCase):
    def test_upload_checks_the_conversation_through_the_agent_store(self):
        service = ConversationsServiceMixin.__new__(ConversationsServiceMixin)
        service.authorize_conversation = Mock()
        service.agents = Mock()
        service.agents.get_conversation.side_effect = ServiceError(
            "Conversation not found", status=404, code="conversation_not_found"
        )
        with self.assertRaises(ServiceError) as error:
            service.upload_conversation_attachment(
                "big-brother", "conv_1", file_name="a.txt", media_type="text/plain", content=b"x"
            )
        self.assertEqual(error.exception.code, "conversation_not_found")
        service.agents.get_conversation.assert_called_once_with("big-brother", "conv_1")


if __name__ == "__main__":
    unittest.main()
