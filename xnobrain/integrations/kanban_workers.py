"""Accounted spawn adapter; native Kanban retains claims, recovery and transitions."""

import asyncio
import inspect
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..models.project_documents import DocumentAccessError
from ..task_skills import task_skill_ids
from .accounting_context import accounting_binding, accounting_enabled
from .brain_task_handoff import worker_request
from .kanban_support import _module, connection
from .llm_router_support import brain_model
from .project_document_access import (
    ENV_PROJECT_DOCUMENT_CONTEXT,
    serialize_worker_context,
)
from .project_document_kanban import (
    begin_result_check,
    build_worker_context,
    finish_result_check,
    get_task_execution_context,
    get_task_project_documents,
    put_task_project_documents,
)
from .project_document_tools import (
    ENV_PROJECT_DOCUMENT_IPC,
    create_worker_ipc_channel,
)
from .project_document_tools import TOOLSET_NAME as PROJECT_DOC_TOOLSET

# Import the entry point instead of `python -m` so compiled packages also work.
WORKER_CLI_ARGV = ("-c", "from xnobrain.integrations.worker_cli import run; run()")


_UNSET = object()


class KanbanWorkerSpawner:
    def __init__(
        self,
        agents,
        analytics,
        loop,
        *,
        on_task_event=None,
        document_access_verifier=None,
        execution_activator=None,
        execution_terminalizer=None,
    ):
        self.agents = agents
        self.analytics = analytics
        self.loop = loop
        self.on_task_event = on_task_event
        self.document_access_verifier = document_access_verifier
        self.execution_activator = execution_activator
        self.execution_terminalizer = execution_terminalizer
        self._workers = {}
        self._worker_meta = {}
        self._worker_doc_ipc = {}
        self._workers_lock = threading.Lock()
        self._install_root_alias()
        # Native waitpid(-1) steals exit statuses from asyncio/uvloop Teams
        # subprocesses in this shared host. Reap only our own spawned workers.
        _module().reap_worker_zombies = self.reap_workers

    def _install_root_alias(self):
        # The native dispatcher validates names before calling spawn_fn. The
        # public root agent has no named profile directory on clean installs.
        from hermes_cli import profiles

        if getattr(profiles.profile_exists, "_xnobrain_root_alias", False) is True:
            return
        native_exists = profiles.profile_exists

        def profile_exists(name):
            if str(name).strip().casefold() == "big-brother":
                from hermes_constants import get_hermes_home

                return get_hermes_home().is_dir()
            return native_exists(name)

        profile_exists._xnobrain_root_alias = True
        profiles.profile_exists = profile_exists

    def _emit_task_event(self, **kwargs):
        callback = self.on_task_event
        if not callable(callback):
            return
        attempt_id = kwargs.get("attempt_id")
        try:
            sig = inspect.signature(callback)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            call_kwargs = (
                kwargs if accepts_var_kw else {k: v for k, v in kwargs.items() if k in params}
            )
        except (TypeError, ValueError):
            call_kwargs = kwargs
        try:
            from ..services.workflow_execution_events import kanban_attempt_id_scope

            with kanban_attempt_id_scope(attempt_id):
                callback(**call_kwargs)
        except Exception:
            pass

    def _terminalize_execution_binding(self, verified_doc_ctx, *, status: str) -> None:
        """Explicitly terminalize the exact confirmed execution binding on worker exit/failure."""
        if verified_doc_ctx is None:
            return
        terminalizer = getattr(self, "execution_terminalizer", None)
        if not callable(terminalizer):
            from .project_document_access import ControlProjectDocumentClient

            control_client = ControlProjectDocumentClient()
            if control_client.has_verified_configuration():
                terminalizer = control_client.terminalize_execution
        if not callable(terminalizer):
            return
        try:
            term_future = asyncio.run_coroutine_threadsafe(
                terminalizer(verified_doc_ctx, status=status),
                self.loop,
            )
        except Exception:
            return
        try:
            term_future.result(timeout=10)
        except Exception:
            term_future.cancel()

    def _verify_worker_postflight(
        self, doc_ipc, meta: dict, exit_code: int
    ) -> tuple[int, str | None]:
        """Validate trusted worker IPC report and reauthorize postflight before accepting exit."""
        ipc_channel, verified_doc_ctx, board = doc_ipc
        try:
            try:
                report = ipc_channel.read_and_validate()
            except DocumentAccessError as error:
                return 1, error.code.value
            failure = report.get("authorization_failure")
            if failure is not None:
                return 1, str(failure.get("code") or "document_access_verification_failed")
            accessed_refs = list(report.get("accessed_references") or [])
            merged_refs: list[dict[str, str]] = []
            seen: set[tuple[str, str]] = set()
            existing_binding = None
            task_id = str(meta.get("task_id") or "")
            if task_id:
                try:
                    existing_binding = self._load_persisted_project_binding(
                        SimpleNamespace(id=task_id), board=board
                    )
                except Exception:
                    return 1, "document_access_verification_failed"
            existing_refs = (
                list(existing_binding.get("document_references") or [])
                if isinstance(existing_binding, dict)
                else []
            )
            for item in existing_refs + accessed_refs:
                if not isinstance(item, dict):
                    continue
                file_id = str(item.get("file_id") or "").strip()
                version_id = str(item.get("version_id") or "").strip()
                if not file_id or not version_id:
                    continue
                key = (file_id, version_id)
                if key in seen:
                    continue
                seen.add(key)
                merged_refs.append({"file_id": file_id, "version_id": version_id})
            if existing_binding is not None and len(merged_refs) > len(existing_refs) and board:
                try:
                    with connection(board) as conn:
                        put_task_project_documents(
                            conn,
                            task_id,
                            organization_id=str(existing_binding["organization_id"]),
                            project_id=str(existing_binding["project_id"]),
                            team_id=str(existing_binding.get("team_id") or ""),
                            project_task_id=str(existing_binding.get("project_task_id") or ""),
                            actor_user_id=existing_binding.get("actor_user_id"),
                            delegator_user_id=existing_binding.get("delegator_user_id"),
                            delegation_id=str(existing_binding.get("delegation_id") or ""),
                            binding_id=str(
                                existing_binding.get("binding_id")
                                or existing_binding.get("delegation_id")
                                or ""
                            ),
                            schedule_task_id=str(existing_binding.get("schedule_task_id") or ""),
                            execution_kind=str(
                                existing_binding.get("execution_kind") or "brain_task"
                            ),
                            document_references=merged_refs,
                            attempt=int(
                                existing_binding.get("attempt") or verified_doc_ctx.attempt
                            ),
                            attempt_id=str(existing_binding.get("attempt_id") or ""),
                            agent_id=verified_doc_ctx.agent_id,
                        )
                except Exception:
                    return 1, "document_access_verification_failed"
            if exit_code != 0:
                return exit_code, "worker_failed"
            if not callable(self.document_access_verifier):
                return 1, "document_access_verification_failed"
            postflight_payload = {
                "run_id": verified_doc_ctx.run_id,
                "binding_id": verified_doc_ctx.binding_id,
                "step_id": verified_doc_ctx.step_id,
                "agent_id": verified_doc_ctx.agent_id,
                "attempt": verified_doc_ctx.attempt,
                "session_id": verified_doc_ctx.session_id,
                "organization_id": verified_doc_ctx.organization_id,
                "org_id": verified_doc_ctx.organization_id,
                "project_id": verified_doc_ctx.project_id,
                "actor_user_id": verified_doc_ctx.actor_user_id,
                "delegator_user_id": verified_doc_ctx.delegator_user_id,
                "execution_kind": verified_doc_ctx.trigger.value,
                "document_references": merged_refs,
                "project_document_context": verified_doc_ctx,
            }
            doc_check = asyncio.run_coroutine_threadsafe(
                self.document_access_verifier(postflight_payload), self.loop
            )
            try:
                allowed = doc_check.result(timeout=10)
            except Exception:
                doc_check.cancel()
                return 1, "document_access_verification_failed"
            if not allowed:
                return 1, "document_access_denied"
            return 0, None
        finally:
            ipc_channel.cleanup()

    @staticmethod
    def _finish_check(board, task_id, token, allowed):
        try:
            with connection(board) as conn:
                return finish_result_check(conn, task_id, token, allowed)
        except Exception:
            # A missing durable verdict must never make output visible.
            return False

    def reap_workers(self):
        reaped = []
        completed_entries = []
        stale_bindings = []
        with self._workers_lock:
            for pid, process in list(self._workers.items()):
                try:
                    exited, status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    self._workers.pop(pid, None)
                    stale_meta = self._worker_meta.pop(pid, None) or {}
                    stale_ipc = self._worker_doc_ipc.pop(pid, None)
                    if stale_ipc is not None:
                        stale_ipc[0].cleanup()
                        stale_bindings.append((stale_ipc[1], stale_meta))
                    continue
                if not exited:
                    continue
                process.returncode = os.waitstatus_to_exitcode(status)
                self._workers.pop(pid, None)
                meta = self._worker_meta.pop(pid, None)
                doc_ipc = self._worker_doc_ipc.pop(pid, None)
                if doc_ipc is None:
                    _module()._record_worker_exit(pid, status)
                completed_entries.append((pid, status, meta, process.returncode, doc_ipc))
                reaped.append(pid)
        for stale_ctx, stale_meta in stale_bindings:
            if stale_meta.get("_result_check"):
                self._finish_check(
                    stale_meta["board"], stale_meta["task_id"], stale_meta["_result_check"], False
                )
            self._terminalize_execution_binding(stale_ctx, status="failed")
        for pid, status, meta, exit_code, doc_ipc in completed_entries:
            if doc_ipc is not None:
                _ipc_channel, verified_doc_ctx, _board = doc_ipc
                final_exit_code, error_code = self._verify_worker_postflight(
                    doc_ipc, meta or {}, exit_code
                )
                token = meta.pop("_result_check", None) if meta else None
                if token and not self._finish_check(
                    _board, meta["task_id"], token, final_exit_code == 0
                ):
                    final_exit_code, error_code = 1, "document_access_verification_failed"
                self._terminalize_execution_binding(
                    verified_doc_ctx,
                    status="completed" if final_exit_code == 0 else "failed",
                )
                record_status = (
                    status if final_exit_code == 0 else (status if exit_code != 0 else (1 << 8))
                )
                _module()._record_worker_exit(pid, record_status)
            else:
                final_exit_code = exit_code
                error_code = None if exit_code == 0 else "worker_failed"
            if meta is not None:
                self._emit_task_event(
                    event="awaiting_check" if final_exit_code == 0 else "failed",
                    error_code=error_code,
                    **meta,
                )
        return reaped

    def __call__(self, task, workspace, *, board=None):
        from ..repositories.runtime_update_gate import WorkspaceActivity
        from .kanban_admission import take
        from .run_admission import admitted_root, managed

        gate = take(task.id) if managed() else None
        if managed() and gate is None:
            raise RuntimeError("worker has no capacity admission")
        if gate is not None:
            try:
                with admitted_root(
                    {**gate.admission, "_lock_fd": gate.descriptor, "_local_id": gate.id}
                ):
                    with WorkspaceActivity(
                        self.agents.skill_usage_repository.data_dir, independent=True
                    ) as activity:
                        pid = self._spawn(task, workspace, board=board, activity=activity)
                gate.started()
                gate.close()  # The worker inherits and retains the dispatch fence.
                return pid
            except BaseException:
                gate.abort()
                raise

        with WorkspaceActivity(
            self.agents.skill_usage_repository.data_dir, independent=True
        ) as activity:
            return self._spawn(task, workspace, board=board, activity=activity)

    @staticmethod
    def _load_persisted_project_binding(task, *, board: str | None) -> dict | None:
        kb = _module()
        board_name = board or (kb.get_current_board() if hasattr(kb, "get_current_board") else None)
        if not board_name:
            return None
        try:
            with connection(board_name) as conn:
                return get_task_project_documents(conn, str(task.id))
        except Exception as exc:
            raise RuntimeError("project document binding lookup failed") from exc

    @staticmethod
    def _load_persisted_task_bindings(
        task, *, board: str | None
    ) -> tuple[dict | None, dict | None]:
        kb = _module()
        board_name = board or (kb.get_current_board() if hasattr(kb, "get_current_board") else None)
        if not board_name:
            return None, None
        try:
            with connection(board_name) as conn:
                exec_ctx = get_task_execution_context(conn, str(task.id))
                doc_binding = get_task_project_documents(conn, str(task.id))
                return exec_ctx, doc_binding
        except Exception as exc:
            raise RuntimeError("project document binding lookup failed") from exc

    @staticmethod
    def _resolve_task_attempt(
        task, task_exec_ctx: dict | None, project_binding: dict | None
    ) -> int:
        for source in (task_exec_ctx, project_binding):
            if isinstance(source, dict):
                raw = source.get("attempt")
                if not isinstance(raw, bool) and raw is not None:
                    try:
                        parsed = int(raw)
                    except (TypeError, ValueError):
                        parsed = 0
                    if parsed >= 1:
                        return parsed
        raw_attr = getattr(task, "attempt", None)
        if not isinstance(raw_attr, bool) and raw_attr is not None:
            try:
                parsed = int(raw_attr)
            except (TypeError, ValueError):
                parsed = 0
            if parsed >= 1:
                return parsed
        return 1

    @staticmethod
    def _resolve_task_attempt_id(
        task, task_exec_ctx: dict | None, project_binding: dict | None
    ) -> str | None:
        for source in (task_exec_ctx, project_binding):
            if isinstance(source, dict):
                value = str(source.get("attempt_id") or "").strip()
                if value:
                    return value
        attr_val = str(getattr(task, "attempt_id", None) or "").strip()
        return attr_val or None

    def _resolve_verified_document_context(
        self,
        task,
        *,
        agent_id: str,
        board: str | None,
        attempt_no: int,
        persisted_binding: Any = _UNSET,
    ):
        """Resolve and live-verify project document context before spawning a worker.

        Reads persisted SQLite binding first. Never trusts nested ``document_access_context``
        or falls back to ``created_by`` for scheduled tasks.
        """
        binding = (
            self._load_persisted_project_binding(task, board=board)
            if persisted_binding is _UNSET
            else persisted_binding
        )
        if binding is None:
            # Support legacy in-memory task stubs with explicit top-level project_id,
            # while still rejecting nested body context or missing scheduled delegators.
            project_id = str(getattr(task, "project_id", None) or "").strip()
            raw_nested_doc_ctx = getattr(task, "document_access_context", None)
            if not project_id and not raw_nested_doc_ctx:
                return None
            if not project_id:
                raise RuntimeError("untrusted nested document_access_context is forbidden")
            raw_kind = str(getattr(task, "execution_kind", None) or "").strip().lower()
            is_scheduled = raw_kind == "workflow_run_schedule" or (
                str(getattr(task, "created_by", "") or "").strip().lower()
                in {"xnobrain-schedule", "xnobrain-scheduler", "scheduler", "system", "cron"}
            )
            execution_kind = "workflow_run_schedule" if is_scheduled else (raw_kind or "brain_task")
            actor_user_id = (
                None
                if is_scheduled
                else (
                    str(getattr(task, "actor_user_id", None) or "").strip()
                    or str(getattr(task, "created_by", None) or "").strip()
                    or None
                )
            )
            delegator_user_id = str(getattr(task, "delegator_user_id", None) or "").strip() or None
            binding = {
                "organization_id": str(
                    getattr(task, "organization_id", None) or getattr(task, "tenant", None) or ""
                ).strip(),
                "project_id": project_id,
                "team_id": str(getattr(task, "team_id", None) or "").strip(),
                "project_task_id": str(getattr(task, "project_task_id", None) or "").strip(),
                "actor_user_id": actor_user_id,
                "delegator_user_id": delegator_user_id,
                "delegation_id": str(getattr(task, "delegation_id", None) or "").strip(),
                "execution_kind": execution_kind,
                "document_references": list(getattr(task, "document_references", None) or ()),
                "attempt": attempt_no,
            }

        if not callable(self.document_access_verifier):
            raise RuntimeError("document access verification unavailable")
        try:
            verified_ctx, refs = build_worker_context(
                binding,
                task_id=str(task.id),
                agent_id=agent_id,
                board=board or "default",
                attempt=attempt_no,
            )
        except ValueError as exc:
            raise RuntimeError("document access verification failed") from exc

        # Per-workspace authenticated activation ack before spawning worker
        # (eliminates activation race and confirms occurrence/attempt binding).
        activator = getattr(self, "execution_activator", None)
        if not callable(activator):
            from .project_document_access import ControlProjectDocumentClient

            control_client = ControlProjectDocumentClient()
            if control_client.has_verified_configuration():
                activator = control_client.activate_execution
        activated = False
        if callable(activator):
            act_future = asyncio.run_coroutine_threadsafe(
                activator(verified_ctx, schedule_task_id=verified_ctx.schedule_task_id),
                self.loop,
            )
            try:
                confirmed = act_future.result(timeout=10)
            except Exception as exc:
                act_future.cancel()
                raise RuntimeError("execution activation failed for kanban task") from exc
            if confirmed is not None:
                verified_ctx = confirmed
            activated = True

        verify_payload = {
            "run_id": verified_ctx.run_id,
            "binding_id": verified_ctx.binding_id,
            "step_id": verified_ctx.step_id,
            "agent_id": verified_ctx.agent_id,
            "attempt": verified_ctx.attempt,
            "session_id": verified_ctx.session_id,
            "organization_id": verified_ctx.organization_id,
            "org_id": verified_ctx.organization_id,
            "project_id": verified_ctx.project_id,
            "actor_user_id": verified_ctx.actor_user_id,
            "delegator_user_id": verified_ctx.delegator_user_id,
            "execution_kind": verified_ctx.trigger.value,
            "document_references": [
                {"file_id": ref.file_id, "version_id": ref.version_id} for ref in refs
            ],
            "project_document_context": verified_ctx,
        }
        doc_check = asyncio.run_coroutine_threadsafe(
            self.document_access_verifier(verify_payload), self.loop
        )
        try:
            allowed = doc_check.result(timeout=10)
        except Exception as exc:
            doc_check.cancel()
            if activated:
                self._terminalize_execution_binding(verified_ctx, status="failed")
            raise RuntimeError("document access verification failed") from exc
        if not allowed:
            if activated:
                self._terminalize_execution_binding(verified_ctx, status="failed")
            raise RuntimeError("document access denied for kanban task")
        return verified_ctx

    def _spawn(self, task, workspace, *, board=None, activity):
        kb = _module()
        agent_id = self.agents._agent_name(task.assignee)
        # dispatch_once runs in a thread; wait on the host's existing async
        # accounting client before spawning any worker (including review runs).
        check = asyncio.run_coroutine_threadsafe(
            self.analytics.require_execution_budget(agent_id), self.loop
        )
        try:
            check.result(timeout=10)
        except Exception:
            check.cancel()
            raise RuntimeError("worker budget admission unavailable or exceeded") from None
        task_exec_ctx, project_binding = self._load_persisted_task_bindings(task, board=board)
        attempt_no = self._resolve_task_attempt(task, task_exec_ctx, project_binding)
        attempt_id = self._resolve_task_attempt_id(task, task_exec_ctx, project_binding)
        verified_doc_ctx = self._resolve_verified_document_context(
            task,
            agent_id=agent_id,
            board=board,
            attempt_no=attempt_no,
            persisted_binding=project_binding,
        )
        ipc_channel = None
        check_token = None
        try:
            profile = self.agents.profile_path(agent_id)
            self.agents._ensure_router_profile(profile)
            env = self.agents._command_env(profile, "xnobrain")
            from .rebalance_cli import ACTIVITY_FD

            env[ACTIVITY_FD] = str(activity.descriptor)
            from .run_admission import current_admission

            admission = current_admission()
            descriptors = [activity.descriptor]
            if admission and admission.get("_lock_fd") is not None:
                descriptors.append(admission["_lock_fd"])
                env["XNOBRAIN_ADMISSION_FD"] = str(admission["_lock_fd"])
                env["XNOBRAIN_ADMISSION_LOCAL_ID"] = admission["_local_id"]
            env.update(
                HERMES_KANBAN_TASK=task.id,
                HERMES_KANBAN_WORKSPACE=workspace,
                HERMES_KANBAN_DB=str(kb.kanban_db_path(board=board)),
                HERMES_KANBAN_BOARD=board or kb.get_current_board(),
                HERMES_KANBAN_WORKSPACES_ROOT=str(kb.workspaces_root(board=board)),
                HERMES_KANBAN_ATTACHMENTS_ROOT=str(kb.attachments_root(board=board)),
                HERMES_PROFILE="default" if agent_id == "big-brother" else agent_id,
                TERMINAL_CWD=workspace,
            )
            env.pop("HERMES_TUI", None)
            if task.current_run_id is not None:
                env["HERMES_KANBAN_RUN_ID"] = str(task.current_run_id)
            if task.claim_lock:
                env["HERMES_KANBAN_CLAIM_LOCK"] = task.claim_lock
            if task.tenant:
                env["HERMES_TENANT"] = task.tenant
            if task.branch_name:
                env["HERMES_KANBAN_BRANCH"] = task.branch_name
            if task.goal_mode:
                env["HERMES_KANBAN_GOAL_MODE"] = "1"
                if task.goal_max_turns is not None:
                    env["HERMES_KANBAN_GOAL_MAX_TURNS"] = str(task.goal_max_turns)
            for name in ("TERMINAL_TIMEOUT", "TERMINAL_MAX_FOREGROUND_TIMEOUT"):
                value = kb._worker_terminal_timeout_env(task.max_runtime_seconds, env.get(name))
                if value is not None:
                    env[name] = value
            if verified_doc_ctx is not None:
                ipc_channel = create_worker_ipc_channel(verified_doc_ctx)
                env[ENV_PROJECT_DOCUMENT_CONTEXT] = serialize_worker_context(verified_doc_ctx)
                env[ENV_PROJECT_DOCUMENT_IPC] = ipc_channel.env_value()
            if accounting_enabled():
                env["RUNTIME_LLM_API_KEY"] = accounting_binding(agent_id)["user_key"]
                env["RUNTIME_LLM_API_KEY_FILE"] = ""
                env["RUNTIME_EXECUTION_AGENT_ID"] = agent_id
                env["RUNTIME_EXECUTION_RUN_ID"] = (
                    f"kanban/{board or 'default'}/{task.id}/{task.current_run_id}"
                )
                command = [sys.executable, *WORKER_CLI_ARGV]
            else:
                from .run_admission import managed

                use_wrapper = managed() or verified_doc_ctx is not None
                command = (
                    [sys.executable, *WORKER_CLI_ARGV] if use_wrapper else kb._resolve_hermes_argv()
                )
            command += ["--cli", "--accept-hooks"]
            model_config = self.agents._read_config(profile).get("model") or {}
            chosen = brain_model(
                self.agents.root_profile, task.model_override, model_config.get("default")
            )
            command += ["--model", chosen]
            for skill in task_skill_ids(task.skills):
                command += ["--skills", skill]
            tools = list(kb._resolve_worker_cli_toolsets(str(profile)) or [])
            if verified_doc_ctx is not None and tools and PROJECT_DOC_TOOLSET not in tools:
                tools.append(PROJECT_DOC_TOOLSET)
            if tools:
                command += ["--toolsets", ",".join(tools)]
            command += ["chat", "-q", worker_request(task.id, env["HERMES_KANBAN_BOARD"])]
            if task.goal_mode:
                command.append("-Q")
            # Ensure the wrapper remains importable after chdir to the task workspace.
            root = str(Path(__file__).resolve().parents[2])
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH", ""))))
            log_path = kb.worker_logs_dir(board=board) / f"{task.id}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            kb._rotate_worker_log(log_path, *kb.worker_log_rotation_config())
            with log_path.open("ab") as log:
                if verified_doc_ctx is not None:
                    with connection(board or kb.get_current_board()) as conn:
                        check_token = begin_result_check(conn, task.id)
                worker = subprocess.Popen(
                    command,
                    cwd=workspace,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    pass_fds=tuple(descriptors),
                )
        except BaseException:
            if check_token:
                self._finish_check(board or kb.get_current_board(), task.id, check_token, False)
            if ipc_channel is not None:
                ipc_channel.cleanup()
            if verified_doc_ctx is not None:
                self._terminalize_execution_binding(verified_doc_ctx, status="failed")
            raise
        resolved_board = board or kb.get_current_board()
        resolved_tenant = (
            (task_exec_ctx.get("organization_id") if isinstance(task_exec_ctx, dict) else None)
            or (
                project_binding.get("organization_id")
                if isinstance(project_binding, dict)
                else None
            )
            or getattr(task, "tenant", None)
        )
        meta = {
            "task_id": str(task.id),
            "runtime_task_id": str(task.id),
            "run_id": f"task_{task.id}",
            "board": resolved_board,
            "agent_id": agent_id,
            "tenant": resolved_tenant,
            "created_by": getattr(task, "created_by", None),
            "attempt": attempt_no,
            "attempt_id": attempt_id,
        }
        if check_token:
            meta["_result_check"] = check_token
        with self._workers_lock:
            self._workers[worker.pid] = worker
            self._worker_meta[worker.pid] = meta
            if ipc_channel is not None and verified_doc_ctx is not None:
                self._worker_doc_ipc[worker.pid] = (ipc_channel, verified_doc_ctx, resolved_board)
        self._emit_task_event(
            event="retrying" if attempt_no > 1 else "running",
            **meta,
        )
        return worker.pid
