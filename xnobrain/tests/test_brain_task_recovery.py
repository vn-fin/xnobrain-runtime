import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from xnobrain.integrations.brain_task_recovery import reconcile_done_tasks
from xnobrain.repositories.workflow_execution import WorkflowExecutionRepository
from xnobrain.services.workflow_execution_events import WorkflowExecutionEventService


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.events = WorkflowExecutionEventService(WorkflowExecutionRepository(tmp.name))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
        CREATE TABLE tasks(id,status,completed_at);
        CREATE TABLE task_runs(id,task_id,status,outcome,started_at,ended_at);
        CREATE TABLE xnobrain_task_execution_context(task_id,organization_id,attempt,attempt_id,execution_kind,updated_at);
        INSERT INTO tasks VALUES ('t1','done',4);
        INSERT INTO task_runs VALUES (1,'t1','done','completed',2,4);
        INSERT INTO xnobrain_task_execution_context VALUES ('t1','org',1,'a','brain_task',1);
        """)
        self.events.emit_kanban_task_event(
            task_id="t1", org_id="org", attempt_id="a", status="running"
        )

    def test_restart_after_append(self):
        repo = self.events.repository
        with patch.object(repo, "put_run_state", side_effect=OSError), self.assertRaises(OSError):
            reconcile_done_tasks(self.db, self.events)
        for _ in range(2):
            reconcile_done_tasks(
                self.db,
                WorkflowExecutionEventService(WorkflowExecutionRepository(repo.root.parent)),
            )
        self.assertEqual(repo.get_run_state("task_t1")["status"], "awaiting_check")
        self.assertEqual(len(repo.list_events()), 2)

    def test_skip_unverified(self):
        for assignment in ("attempt_id='other'", "organization_id='other'", "updated_at=5"):
            with self.db:
                self.db.execute("SAVEPOINT test")
                self.db.execute("UPDATE xnobrain_task_execution_context SET " + assignment)
                reconcile_done_tasks(self.db, self.events)
                self.db.execute("ROLLBACK TO test")
        self.assertEqual(len(self.events.repository.list_events()), 1)

    def test_done_before_worker_exit_is_recovered_once(self):
        for _ in range(2):
            reconcile_done_tasks(self.db, self.events)
        history = self.events.repository.list_events()
        self.assertEqual(
            [item["event_type"] for item in history], ["task.running", "task.awaiting_check"]
        )
        self.assertEqual(history[-1]["revision"], 2)

    def test_never_override_review_or_unverified_project(self):
        self.db.executescript("""
        CREATE TABLE xnobrain_task_project_documents(task_id);
        INSERT INTO xnobrain_task_project_documents VALUES ('t1');
        """)
        reconcile_done_tasks(self.db, self.events)
        self.assertEqual(len(self.events.repository.list_events()), 1)
        self.db.execute("DELETE FROM xnobrain_task_project_documents")
        repo = self.events.repository
        state = repo.get_run_state("task_t1")
        state["approval_id"] = "decided"
        repo.put_run_state("task_t1", state)
        reconcile_done_tasks(self.db, self.events)
        self.assertEqual(repo.get_run_state("task_t1"), state)

    def test_reject_stale_or_missing_journal_without_changing_current_attempt(self):
        repo = self.events.repository
        state = repo.get_run_state("task_t1")
        last = repo.list_events()[-1]
        for history in ([], [dict(last, attempt_id="previous")], [dict(last, revision=0)]):
            with patch.object(repo, "list_events", return_value=history):
                reconcile_done_tasks(self.db, self.events)
            self.assertEqual(repo.get_run_state("task_t1"), state)
            self.assertEqual(repo.list_events(), [last])
