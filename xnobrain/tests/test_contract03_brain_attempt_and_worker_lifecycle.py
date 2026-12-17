"""Contract 03 re-review issues 4/5: Control attempt propagation, fail-closed SQLite, and terminalize."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from xnobrain.app import XNOBrainApplication
from xnobrain.integrations import AgentManager, GlobalConfigManager
from xnobrain.integrations.kanban_workers import KanbanWorkerSpawner
from xnobrain.integrations.project_document_access import (
    ENV_PROJECT_DOCUMENT_CONTEXT,
    deserialize_worker_context,
)
from xnobrain.integrations.project_document_kanban import (
    get_task_execution_context,
    get_task_project_documents,
    put_task_execution_context,
    put_task_project_documents,
)
from xnobrain.integrations.project_document_tools import (
    ENV_PROJECT_DOCUMENT_IPC,
    parse_worker_ipc_config,
    write_worker_ipc_report,
)
from xnobrain.models.project_documents import DocumentDenyCode
from xnobrain.routes import setup_routes
from xnobrain.trusted_context import (
    CONTROL_EXECUTION_ORG_HEADER,
    CONTROL_EXECUTION_SIGNATURE_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    control_execution_org_signature,
    principal_signature,
)


def _setup_sqlite_kanban() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'todo')")
    conn.commit()
    return conn


class _FakeRouter:
    enabled = False
    base_url = ""

    def health(self) -> dict[str, object]:
        return {"ok": True}

    def close(self) -> None:
        return None


class Contract03BrainAttemptAndWorkerLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.data_dir = base / "data"
        self.root = base / "root"
        self.profiles = base / "profiles"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True)
        self.profiles.mkdir(parents=True, exist_ok=True)
        self.env_patch = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "HERMES_HOME": str(self.root),
                "HERMES_ROOT_PROFILE": str(self.root),
                "HERMES_PROFILES_ROOT": str(self.profiles),
                "RUNTIME_DATA_DIR": str(self.data_dir),
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "test-control-signing-token",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        (self.root / "config.yaml").write_text("model:\n  default: cc/test-default\n")
        self.agents = AgentManager(
            root_profile=self.root,
            profiles_root=self.profiles,
            legacy_agents_root=base / "legacy-agents",
        )
        self.config = GlobalConfigManager(root_profile=self.root)
        self.app_wrapper = XNOBrainApplication(self.agents, self.config, _FakeRouter())
        self.service = self.app_wrapper.service
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        self.addCleanup(self._stop_loop)

    def _stop_loop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=5)
        self.loop.close()

    @staticmethod
    def _signed_headers(method: str, path: str, *, org: str = "org_acme") -> dict[str, str]:
        token = "test-control-signing-token"
        subject = "u_an"
        tenant = "personal-u_an"
        p_sig = principal_signature(token, subject, tenant, "")
        org_sig = control_execution_org_signature(
            token,
            method,
            path,
            subject,
            tenant,
            "",
            org,
        )
        return {
            TRUSTED_SUBJECT_HEADER: subject,
            TRUSTED_TENANT_HEADER: tenant,
            TRUSTED_SIGNATURE_HEADER: p_sig,
            CONTROL_EXECUTION_ORG_HEADER: org,
            CONTROL_EXECUTION_SIGNATURE_HEADER: org_sig,
        }

    def test_http_transport_persists_control_attempt_and_emits_without_current_run_id(self) -> None:
        """Actual HTTP task create/retry persists Control attempt_id/number and flows to worker + run_event.v1."""
        conn = _setup_sqlite_kanban()
        self.addCleanup(conn.close)
        created_tasks: dict[str, SimpleNamespace] = {}
        recorded_exits: list[tuple[int, int]] = []
        seq = [0]

        @contextmanager
        def write_txn(db_conn, allow_nested: bool = False):
            del allow_nested
            yield db_conn
            db_conn.commit()

        def fake_create_task(db_conn, **kwargs):
            seq[0] += 1
            tid = f"rt_brain_{seq[0]}"
            status = "triage" if kwargs.get("triage") else "todo"
            db_conn.execute("INSERT INTO tasks (id, status) VALUES (?, ?)", (tid, status))
            db_conn.commit()
            created_tasks[tid] = SimpleNamespace(
                id=tid,
                title=kwargs["title"],
                body=kwargs["body"],
                status=status,
                assignee=kwargs.get("assignee") or "brain",
                priority=kwargs.get("priority", 1),
                created_by=kwargs.get("created_by") or "user",
                created_at=1_700_000_000,
                updated_at=1_700_000_000,
                skills=kwargs.get("skills") or [],
                current_run_id=9 if seq[0] == 1 else 1,
                claim_lock=None,
                tenant=None,
                branch_name=None,
                goal_mode=False,
                goal_max_turns=None,
                max_runtime_seconds=None,
                model_override=None,
            )
            return tid

        def fake_get_task(db_conn, tid: str):
            del db_conn
            return created_tasks.get(tid)

        def fake_park_in_todo(db_conn, tid: str, allow_triage: bool = False):
            # Verify Control attempt context is ALREADY persisted before leaving triage.
            stored_ctx = get_task_execution_context(db_conn, tid)
            self.assertIsNotNone(stored_ctx)
            self.assertTrue(allow_triage)
            db_conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (tid,))
            db_conn.commit()
            if tid in created_tasks:
                created_tasks[tid].status = "todo"
            return True

        fake_kb = SimpleNamespace(
            write_txn=write_txn,
            get_task=fake_get_task,
            get_current_board=lambda: "xnobrain-brain-tasks",
            kanban_db_path=lambda **kw: self.data_dir / "kanban.db",
            workspaces_root=lambda **kw: self.data_dir,
            attachments_root=lambda **kw: self.data_dir / "attachments",
            worker_logs_dir=lambda **kw: self.data_dir / "logs",
            _worker_terminal_timeout_env=lambda *a: None,
            _resolve_worker_cli_toolsets=lambda *a: [],
            _rotate_worker_log=lambda *a: None,
            worker_log_rotation_config=lambda: (10000, 1),
            _resolve_hermes_argv=lambda: ["hermes"],
            _record_worker_exit=lambda pid, st: recorded_exits.append((pid, st)),
        )

        @contextmanager
        def fake_conn(_board: str = "xnobrain-brain-tasks", **_kw):
            yield conn

        path = "/xnobrain/api/runtime/v1/kanban/boards/xnobrain-brain-tasks/tasks"
        fastapi_app = FastAPI()
        setup_routes(fastapi_app, self.app_wrapper.handlers)
        client = TestClient(fastapi_app)

        with (
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workers._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workers.connection", side_effect=fake_conn),
            patch("xnobrain.services.kanban.KanbanService._ready", return_value=fake_kb),
            patch(
                "xnobrain.services.kanban.KanbanService._board", return_value="xnobrain-brain-tasks"
            ),
            patch("xnobrain.services.kanban.KanbanService._enable_agent_automation"),
            patch(
                "xnobrain.services.kanban.KanbanService._task_dto",
                side_effect=lambda _c, t, **kw: {"id": t.id, "status": t.status},
            ),
            patch("xnobrain.services.kanban.kb_adapter.connection", side_effect=fake_conn),
            patch("xnobrain.services.kanban.kb_adapter.create_task", side_effect=fake_create_task),
            patch(
                "xnobrain.services.kanban.kb_adapter.park_task_in_todo",
                side_effect=fake_park_in_todo,
            ),
        ):
            # 1. Create attempt 1 via real FastAPI HTTP transport (non-project Brain task).
            resp1 = client.post(
                path,
                headers=self._signed_headers("POST", path),
                json={
                    "title": "Analyze metrics",
                    "description": "Compute monthly totals",
                    "status": "todo",
                    "assignee": "big-brother",
                    "execution_context": {
                        "org_id": "org_acme",
                        "team_id": "team_fin",
                        "actor_id": "u_an",
                        "execution_kind": "brain_task",
                        "attempt": 1,
                        "attempt_id": "att_ctrl_create_001",
                        "trigger": "manual",
                        "run_kind": "manual",
                    },
                },
            )
            self.assertEqual(resp1.status_code, 201, resp1.text)
            rt1_id = resp1.json()["data"]["id"]
            ctx1 = get_task_execution_context(conn, rt1_id)
            self.assertIsNotNone(ctx1)
            self.assertEqual(ctx1["attempt"], 1)
            self.assertEqual(ctx1["attempt_id"], "att_ctrl_create_001")

            # 2. Retry attempt 2 via real FastAPI HTTP transport (project-scoped Brain task).
            resp2 = client.post(
                path,
                headers=self._signed_headers("POST", path),
                json={
                    "title": "Analyze metrics",
                    "description": "Compute monthly totals\n\nRetry note",
                    "status": "todo",
                    "assignee": "big-brother",
                    "execution_context": {
                        "org_id": "org_acme",
                        "team_id": "team_fin",
                        "actor_id": "u_an",
                        "project_id": "prj_q4",
                        "project_task_id": "pt_1",
                        "binding_id": "peb_retry_2",
                        "delegation_id": "peb_retry_2",
                        "execution_kind": "brain_task",
                        "attempt": 2,
                        "attempt_id": "att_ctrl_retry_002",
                        "trigger": "retry",
                        "run_kind": "retry",
                    },
                },
            )
            self.assertEqual(resp2.status_code, 201, resp2.text)
            rt2_id = resp2.json()["data"]["id"]
            ctx2 = get_task_execution_context(conn, rt2_id)
            doc2 = get_task_project_documents(conn, rt2_id)
            self.assertEqual(ctx2["attempt"], 2)
            self.assertEqual(ctx2["attempt_id"], "att_ctrl_retry_002")
            self.assertEqual(doc2["attempt"], 2)
            self.assertEqual(doc2["attempt_id"], "att_ctrl_retry_002")

            # 3. Spawn & reap both tasks through PlatformService.on_kanban_task_event.
            activated_ctxs = []
            terminalized_calls = []

            async def fake_activate(ctx, schedule_task_id: str = ""):
                del schedule_task_id
                confirmed = ctx.model_copy(
                    update={
                        "binding_id": "peb_confirmed_retry_2",
                        "delegation_id": "peb_confirmed_retry_2",
                    }
                )
                activated_ctxs.append(confirmed)
                return confirmed

            async def fake_terminalize(ctx, *, status: str = "completed"):
                terminalized_calls.append((ctx, status))

            async def fake_verify(_payload):
                return True

            fake_analytics = SimpleNamespace(require_execution_budget=lambda _a: asyncio.sleep(0))
            spawner = KanbanWorkerSpawner(
                self.agents,
                fake_analytics,
                self.loop,
                on_task_event=self.service.on_kanban_task_event,
                document_access_verifier=fake_verify,
                execution_activator=fake_activate,
                execution_terminalizer=fake_terminalize,
            )
            fake_activity = SimpleNamespace(descriptor=1)

            # Spawn & reap task 1 (Hermes current_run_id=9 MUST NOT override Control attempt=1!).
            with (
                patch(
                    "xnobrain.integrations.kanban_workers.subprocess.Popen",
                    return_value=MagicMock(pid=6101),
                ) as spawn,
                patch.object(self.agents, "_ensure_router_profile"),
                patch.object(self.agents, "_command_env", return_value={}),
            ):
                spawner._spawn(
                    created_tasks[rt1_id],
                    self.tmp.name,
                    board="xnobrain-brain-tasks",
                    activity=fake_activity,
                )
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index("--model") + 1], "cc/test-default")
            with patch(
                "xnobrain.integrations.kanban_workers.os.waitpid",
                return_value=(6101, 0),
            ):
                spawner.reap_workers()

            # Spawn & reap task 2 (Hermes current_run_id=1 MUST NOT override Control attempt=2!).
            captured_env_2: dict[str, str] = {}

            def fake_popen_2(_cmd, **kwargs):
                captured_env_2.update(kwargs.get("env") or {})
                return MagicMock(pid=6102)

            with (
                patch(
                    "xnobrain.integrations.kanban_workers.subprocess.Popen",
                    side_effect=fake_popen_2,
                ),
                patch.object(self.agents, "_ensure_router_profile"),
                patch.object(self.agents, "_command_env", return_value={}),
            ):
                spawner._spawn(
                    created_tasks[rt2_id],
                    self.tmp.name,
                    board="xnobrain-brain-tasks",
                    activity=fake_activity,
                )

            # Write valid worker IPC report so postflight succeeds.
            worker_ctx2 = deserialize_worker_context(captured_env_2[ENV_PROJECT_DOCUMENT_CONTEXT])
            self.assertEqual(worker_ctx2.attempt, 2)
            self.assertEqual(worker_ctx2.binding_id, "peb_confirmed_retry_2")
            rpath, nonce = parse_worker_ipc_config(captured_env_2[ENV_PROJECT_DOCUMENT_IPC])
            write_worker_ipc_report(rpath, nonce, worker_ctx2, accessed_references=[])

            with patch(
                "xnobrain.integrations.kanban_workers.os.waitpid",
                return_value=(6102, 0),
            ):
                spawner.reap_workers()

        # Verify exact confirmed binding was terminalized as completed while preserving awaiting_check!
        self.assertEqual(len(terminalized_calls), 1)
        term_ctx, term_status = terminalized_calls[0]
        self.assertEqual(term_ctx.binding_id, "peb_confirmed_retry_2")
        self.assertEqual(term_ctx.attempt, 2)
        self.assertEqual(term_status, "completed")

        # Verify emitted run_event.v1 feed carries Control's exact attempt_id and attempt_no!
        feed = self.service.team_runs.execution_events.list_events()["events"]
        ev_t1 = [e for e in feed if e["runtime_task_id"] == rt1_id]
        ev_t2 = [e for e in feed if e["runtime_task_id"] == rt2_id]

        self.assertEqual([e["status"] for e in ev_t1], ["running", "awaiting_check"])
        for ev in ev_t1:
            self.assertEqual(ev["attempt_no"], 1)
            self.assertEqual(ev["attempt"], 1)
            self.assertEqual(ev["attempt_id"], "att_ctrl_create_001")

        self.assertEqual([e["status"] for e in ev_t2], ["retrying", "awaiting_check"])
        for ev in ev_t2:
            self.assertEqual(ev["attempt_no"], 2)
            self.assertEqual(ev["attempt"], 2)
            self.assertEqual(ev["attempt_id"], "att_ctrl_retry_002")

    def test_sqlite_binding_lookup_errors_fail_closed_on_spawn_and_postflight(self) -> None:
        """SQLite errors during spawn block worker launch; during postflight fail closed & terminalize."""
        conn = _setup_sqlite_kanban()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO tasks (id, status) VALUES ('brain-fail', 'todo')")
        conn.commit()

        @contextmanager
        def write_txn(db_conn, allow_nested: bool = False):
            del allow_nested
            yield db_conn
            db_conn.commit()

        recorded_exits: list[tuple[int, int]] = []
        emitted_events: list[dict] = []
        terminalized_calls: list[tuple[object, str]] = []
        fake_kb = SimpleNamespace(
            write_txn=write_txn,
            get_current_board=lambda: "default",
            kanban_db_path=lambda **kw: self.data_dir / "kanban.db",
            workspaces_root=lambda **kw: self.data_dir,
            attachments_root=lambda **kw: self.data_dir / "attachments",
            worker_logs_dir=lambda **kw: self.data_dir / "logs",
            _worker_terminal_timeout_env=lambda *a: None,
            _resolve_worker_cli_toolsets=lambda *a: [],
            _rotate_worker_log=lambda *a: None,
            worker_log_rotation_config=lambda: (10000, 1),
            _resolve_hermes_argv=lambda: ["hermes"],
            _record_worker_exit=lambda pid, st: recorded_exits.append((pid, st)),
        )

        fail_sqlite = {"enabled": True}

        @contextmanager
        def flaky_conn(_board: str = "default", **_kw):
            if fail_sqlite["enabled"]:
                raise sqlite3.OperationalError("database is locked")
            yield conn

        async def fake_activate(ctx, schedule_task_id: str = ""):
            del schedule_task_id
            return ctx.model_copy(
                update={
                    "binding_id": "peb_confirmed_postflight_err",
                    "delegation_id": "peb_confirmed_postflight_err",
                }
            )

        async def fake_terminalize(ctx, *, status: str = "completed"):
            terminalized_calls.append((ctx, status))

        async def fake_verify(_payload):
            return True

        fake_analytics = SimpleNamespace(require_execution_budget=lambda _a: asyncio.sleep(0))
        task = SimpleNamespace(
            id="brain-fail",
            assignee="big-brother",
            current_run_id=5,
            claim_lock=None,
            tenant="org_acme",
            branch_name=None,
            goal_mode=False,
            goal_max_turns=None,
            max_runtime_seconds=None,
            model_override=None,
            skills=[],
            created_by="u_an",
        )
        fake_activity = SimpleNamespace(descriptor=1)

        with (
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workers._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workers.connection", side_effect=flaky_conn),
        ):
            spawner = KanbanWorkerSpawner(
                self.agents,
                fake_analytics,
                self.loop,
                on_task_event=lambda **kw: emitted_events.append(kw),
                document_access_verifier=fake_verify,
                execution_activator=fake_activate,
                execution_terminalizer=fake_terminalize,
            )
            # 1. SQLite error during spawn -> MUST fail closed and NEVER call Popen!
            with (
                patch("xnobrain.integrations.kanban_workers.subprocess.Popen") as popen_mock,
                patch.object(self.agents, "_ensure_router_profile"),
                patch.object(self.agents, "_command_env", return_value={}),
            ):
                with self.assertRaisesRegex(RuntimeError, "binding lookup failed"):
                    spawner._spawn(task, self.tmp.name, board="default", activity=fake_activity)
            popen_mock.assert_not_called()

            # 2. Now allow spawn to succeed with persisted binding, then inject SQLite error during postflight!
            fail_sqlite["enabled"] = False
            put_task_execution_context(
                conn,
                "brain-fail",
                organization_id="org_acme",
                actor_user_id="u_an",
                attempt=3,
                attempt_id="att_ctrl_fail_003",
            )
            put_task_project_documents(
                conn,
                "brain-fail",
                organization_id="org_acme",
                project_id="prj_q4",
                actor_user_id="u_an",
                delegator_user_id="u_an",
                binding_id="peb_pre_3",
                execution_kind="brain_task",
                attempt=3,
                attempt_id="att_ctrl_fail_003",
                agent_id="big-brother",
            )

            captured_env: dict[str, str] = {}

            def fake_popen(_cmd, **kwargs):
                captured_env.update(kwargs.get("env") or {})
                return MagicMock(pid=7201)

            with (
                patch(
                    "xnobrain.integrations.kanban_workers.subprocess.Popen",
                    side_effect=fake_popen,
                ),
                patch.object(self.agents, "_ensure_router_profile"),
                patch.object(self.agents, "_command_env", return_value={}),
            ):
                spawner._spawn(task, self.tmp.name, board="default", activity=fake_activity)

            worker_ctx = deserialize_worker_context(captured_env[ENV_PROJECT_DOCUMENT_CONTEXT])
            rpath, nonce = parse_worker_ipc_config(captured_env[ENV_PROJECT_DOCUMENT_IPC])
            write_worker_ipc_report(rpath, nonce, worker_ctx, accessed_references=[])

            # Inject SQLite failure right before postflight reap!
            fail_sqlite["enabled"] = True
            with patch(
                "xnobrain.integrations.kanban_workers.os.waitpid",
                return_value=(7201, 0),
            ):
                spawner.reap_workers()

        self.assertEqual(len(recorded_exits), 1)
        self.assertNotEqual(recorded_exits[0][1], 0)
        self.assertEqual(emitted_events[-1]["event"], "failed")
        self.assertEqual(
            emitted_events[-1]["error_code"], DocumentDenyCode.VERIFICATION_FAILED.value
        )
        self.assertEqual(emitted_events[-1]["attempt"], 3)
        self.assertEqual(emitted_events[-1]["attempt_id"], "att_ctrl_fail_003")
        self.assertEqual(len(terminalized_calls), 1)
        self.assertEqual(terminalized_calls[0][0].binding_id, "peb_confirmed_postflight_err")
        self.assertEqual(terminalized_calls[0][1], "failed")

    def test_spawn_failure_after_activation_terminalizes_confirmed_binding(self) -> None:
        """If Popen fails after activation ack, spawner terminalizes the confirmed binding as failed."""
        conn = _setup_sqlite_kanban()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO tasks (id, status) VALUES ('brain-popen-err', 'todo')")
        conn.commit()

        @contextmanager
        def write_txn(db_conn, allow_nested: bool = False):
            del allow_nested
            yield db_conn
            db_conn.commit()

        fake_kb = SimpleNamespace(
            write_txn=write_txn,
            get_current_board=lambda: "default",
            kanban_db_path=lambda **kw: self.data_dir / "kanban.db",
            workspaces_root=lambda **kw: self.data_dir,
            attachments_root=lambda **kw: self.data_dir / "attachments",
            worker_logs_dir=lambda **kw: self.data_dir / "logs",
            _worker_terminal_timeout_env=lambda *a: None,
            _resolve_worker_cli_toolsets=lambda *a: [],
            _rotate_worker_log=lambda *a: None,
            worker_log_rotation_config=lambda: (10000, 1),
            _resolve_hermes_argv=lambda: ["hermes"],
        )

        @contextmanager
        def ok_conn(_board: str = "default", **_kw):
            yield conn

        terminalized_calls: list[tuple[object, str]] = []

        async def fake_activate(ctx, schedule_task_id: str = ""):
            del schedule_task_id
            return ctx.model_copy(
                update={
                    "binding_id": "peb_confirmed_popen_err",
                    "delegation_id": "peb_confirmed_popen_err",
                }
            )

        async def fake_terminalize(ctx, *, status: str = "completed"):
            terminalized_calls.append((ctx, status))

        async def fake_verify(_payload):
            return True

        fake_analytics = SimpleNamespace(require_execution_budget=lambda _a: asyncio.sleep(0))
        task = SimpleNamespace(
            id="brain-popen-err",
            assignee="big-brother",
            current_run_id=1,
            claim_lock=None,
            tenant="org_acme",
            branch_name=None,
            goal_mode=False,
            goal_max_turns=None,
            max_runtime_seconds=None,
            model_override=None,
            skills=[],
            created_by="u_an",
        )
        fake_activity = SimpleNamespace(descriptor=1)

        with (
            patch("xnobrain.integrations.project_document_kanban._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workers._module", return_value=fake_kb),
            patch("xnobrain.integrations.kanban_workers.connection", side_effect=ok_conn),
        ):
            spawner = KanbanWorkerSpawner(
                self.agents,
                fake_analytics,
                self.loop,
                document_access_verifier=fake_verify,
                execution_activator=fake_activate,
                execution_terminalizer=fake_terminalize,
            )
            put_task_project_documents(
                conn,
                "brain-popen-err",
                organization_id="org_acme",
                project_id="prj_q4",
                actor_user_id="u_an",
                delegator_user_id="u_an",
                binding_id="peb_pre_popen",
                execution_kind="brain_task",
                attempt=1,
                attempt_id="att_ctrl_popen_1",
                agent_id="big-brother",
            )
            with (
                patch(
                    "xnobrain.integrations.kanban_workers.subprocess.Popen",
                    side_effect=OSError("spawn failed"),
                ),
                patch.object(self.agents, "_ensure_router_profile"),
                patch.object(self.agents, "_command_env", return_value={}),
            ):
                with self.assertRaises(OSError):
                    spawner._spawn(task, self.tmp.name, board="default", activity=fake_activity)

            with (
                patch("xnobrain.integrations.kanban_workers.accounting_enabled", return_value=True),
                patch(
                    "xnobrain.integrations.kanban_workers.accounting_binding",
                    side_effect=RuntimeError("key unavailable"),
                ),
                patch("xnobrain.integrations.kanban_workers.create_worker_ipc_channel") as channel,
                patch.object(self.agents, "_ensure_router_profile"),
                patch.object(self.agents, "_command_env", return_value={}),
            ):
                with self.assertRaisesRegex(RuntimeError, "key unavailable"):
                    spawner._spawn(task, self.tmp.name, board="default", activity=fake_activity)
                channel.return_value.cleanup.assert_called_once_with()

        self.assertEqual(len(terminalized_calls), 2)
        self.assertEqual(terminalized_calls[1][0].binding_id, "peb_confirmed_popen_err")
        self.assertEqual(terminalized_calls[1][1], "failed")
        self.assertEqual(terminalized_calls[0][0].binding_id, "peb_confirmed_popen_err")
        self.assertEqual(terminalized_calls[0][1], "failed")


if __name__ == "__main__":
    unittest.main()
