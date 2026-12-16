import os
import unittest
from unittest.mock import Mock, patch

from xnobrain.integrations.brain_task_handoff import BOARD, guard_brain_handoff, worker_request


class BrainHandoffTests(unittest.TestCase):
    def test_scope(self):
        self.assertEqual(worker_request("t1", "other"), "work kanban task t1")
        self.assertIn("kanban_complete", worker_request("t1", BOARD))

    @patch.dict(os.environ, HERMES_KANBAN_BOARD=BOARD, HERMES_KANBAN_TASK="t1")
    def test_background_task_excludes_interactive_prompt_and_restores_on_error(self):
        from tools import clarify_tool  # noqa: F401
        from tools.registry import registry

        entry = registry.get_entry("clarify")
        original = entry.check_fn
        with self.assertRaisesRegex(RuntimeError, "worker stopped"):
            with guard_brain_handoff():
                self.assertFalse(entry.check_fn())
                raise RuntimeError("worker stopped")
        self.assertIs(entry.check_fn, original)
        with patch.dict(os.environ, HERMES_KANBAN_BOARD="other"), guard_brain_handoff():
            self.assertIs(entry.check_fn, original)

    @patch.dict(os.environ, HERMES_KANBAN_BOARD=BOARD, HERMES_KANBAN_TASK="t1")
    def test_block_validation(self):
        from tools import kanban_tools  # noqa: F401
        from tools.registry import registry

        entry = registry.get_entry("kanban_block")
        native = Mock(return_value="blocked")
        with patch.object(entry, "handler", native):
            with guard_brain_handoff():
                self.assertIn("kanban_complete", entry.handler({"reason": " Placeholder. "}))
                native.assert_not_called()
                self.assertEqual(entry.handler({"reason": "Missing input file"}), "blocked")
                native.assert_called_once()
            self.assertIs(entry.handler, native)
