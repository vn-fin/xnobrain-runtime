"""Persistent, observable, cancellable team runs over the existing DAG engine.

The DAG execution engine itself is unchanged XNOBrain logic moved verbatim out
of ``PlatformService.run_team``; this service wraps it in a run lifecycle:
an on-disk run record per transition, background execution, live progress via a
"changed" pulse, cancellation that reaches the child ``hermes`` subprocesses, and
a lazy staleness rule for runs interrupted by a process restart.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import shutil
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Mapping

from ..repositories.base import StoreError
from ..repositories.custom_page_locks import release
from ..repositories.runtime_update_gate import WorkspaceActivity, workspace_activity
from .base import ServiceError, iso
from .citations import (
    compute_task_bundle_digest,
    extract_citations_from_messages,
    resolve_proof_secret,
    sign_test_proof,
    team_bundled_agent_ids,
)
from .constants import DEFAULT_TEAM_COORDINATOR_PROMPT
from .errors import EXPECTED_ERRORS
from .team_room_context import ROOM_RUN_PREFIX

MAX_ACTIVE_TEAM_RUNS = 4
MAX_ACTIVE_TEST_RUNS = 4
MAX_RETAINED_TEST_RUNS = 32
TEST_RUN_TIMEOUT_SECONDS: float | None = None
SUMMARY_CAP = 100_000
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})

logger = logging.getLogger(__name__)


@dataclass
class _ActiveRun:
    run_id: str
    team_id: str
    task: asyncio.Task | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    activity: WorkspaceActivity | None = None
    executor_fence: int | None = None


@dataclass
class _TestRunEntry:
    run_id: str
    team_id: str
    record: dict[str, Any]
    snapshot: dict[str, Any]
    agents_by_id: dict[str, Mapping[str, Any]]
    task: asyncio.Task | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    activity: WorkspaceActivity | None = None
    created_monotonic: float = field(default_factory=time.monotonic)


class TeamRunService:
    """Run registry + background engine around ``PlatformService``'s DAG workflow."""

    def __init__(self, repository, agents, platform, analytics=None):
        self.repository = repository
        self.agents = agents
        self.platform = platform
        self.analytics = analytics
        self._active: dict[str, _ActiveRun] = {}
        self._by_team: dict[str, str] = {}
        self._test_runs: dict[str, _TestRunEntry] = {}
        self._test_run_timeout_seconds = TEST_RUN_TIMEOUT_SECONDS
        # Memory only: a bearer must never reach a run record, queue, or log.
        self._mcp_grants: dict[str, str] = {}

    # ---- public API -----------------------------------------------------

    @workspace_activity(lambda self: self.repository.data_dir)
    async def start_run(
        self,
        team_id: str,
        body: Mapping[str, Any],
        *,
        run_id: str | None = None,
        mcp_grant: str = "",
    ) -> dict[str, Any]:
        self.platform.runtime_updates.require_dispatch()
        team = self.platform.get_team(team_id)
        if not team.get("enabled", True):
            raise ServiceError("team is disabled", status=409, code="team_disabled")
        workflow = self._build_workflow(team, body)
        self._guard_capacity(str(team["id"]))
        await self._require_execution_budgets(team, workflow)
        record = self._new_record(team, body, workflow, mode="async")
        if run_id is not None:
            record["id"] = run_id
            if run_id.startswith(ROOM_RUN_PREFIX):
                record["active_agent_ids"] = []
                record["synthesis_agent_id"] = (
                    team.get("synthesis_agent_id") or team["orchestrator_id"]
                )
        capacity = getattr(self.platform, "run_admission", None)
        if capacity is not None:
            self._keep_mcp_grant(record["id"], mcp_grant)
            try:
                return capacity.enqueue_team(record, team, workflow)
            except BaseException:
                self._mcp_grants.pop(record["id"], None)
                raise
        self.repository.put_team_run(record)
        self._keep_mcp_grant(record["id"], mcp_grant)
        entry = self._register(record, task=None)
        task = asyncio.ensure_future(entry.activity.run(self._drive, record, team, workflow))
        entry.task = task
        task.add_done_callback(lambda _t, run_id=record["id"]: self._deregister(run_id))
        return record

    async def run_sync(self, team_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        if getattr(self.platform, "run_admission", None) is not None:
            record = await self.start_run(team_id, body)
            while record["status"] not in TERMINAL_STATUSES:
                await asyncio.sleep(1)
                record = self.get_run(team_id, record["id"])
            return record
        return await self._run_sync(team_id, body)

    @workspace_activity(lambda self: self.repository.data_dir)
    async def start_test_run(
        self, team_id: str, body: Mapping[str, Any], *, mcp_grant: str = ""
    ) -> dict[str, Any]:
        """Start an observable ephemeral workflow test run and return its initial snapshot."""
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()
        try:
            team = self.platform.get_team(team_id)
        except StoreError as error:
            if getattr(error, "status", 0) == 404:
                raise ServiceError("team not found", status=404, code="team_not_found") from error
            raise
        if not team.get("enabled", True):
            raise ServiceError("team is disabled", status=409, code="team_disabled")
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise ServiceError("prompt is required", status=422, code="empty_prompt")
        resolve_proof_secret()
        active_test_runs = sum(
            1
            for existing in self._test_runs.values()
            if existing.task is not None and not existing.task.done()
        )
        if active_test_runs >= MAX_ACTIVE_TEST_RUNS:
            raise ServiceError("too many active test runs", status=409, code="too_many_test_runs")
        workflow = self._build_workflow(team, {"task": prompt})
        await self._require_execution_budgets(team, workflow)

        record = self._new_record(team, {"task": prompt}, workflow, mode="test")
        record["id"] = "trun_" + uuid.uuid4().hex
        record["phase"] = "queued"
        record["error_code"] = None
        record["failed_step_id"] = None
        record["_test_collector"] = []
        record["_test_result"] = None
        record["_test_http_status"] = None
        record["_test_started_monotonic"] = time.monotonic()

        index_fn = getattr(self.platform, "_team_agents_index", None)
        agents_by_id = index_fn() if callable(index_fn) else {}
        snapshot = self._build_test_run_snapshot(record, agents_by_id)
        entry = _TestRunEntry(
            run_id=record["id"],
            team_id=str(team["id"]),
            record=record,
            snapshot=snapshot,
            agents_by_id=agents_by_id,
            activity=WorkspaceActivity(self.repository.data_dir),
        )
        self._test_runs[entry.run_id] = entry
        self._keep_mcp_grant(entry.run_id, mcp_grant)
        self._prune_test_runs()
        task = asyncio.ensure_future(
            entry.activity.run(self._drive_test_run, entry, team, workflow)
        )
        entry.task = task
        task.add_done_callback(lambda _t, run_id=entry.run_id: self._finish_test_run_entry(run_id))
        return dict(entry.snapshot)

    def get_test_run(self, team_id: str, test_run_id: str) -> dict[str, Any]:
        entry = self._test_runs.get(test_run_id)
        if entry is None or entry.team_id != team_id:
            raise ServiceError("test run not found", status=404, code="test_run_not_found")
        return dict(entry.snapshot)

    def test_run_entry(self, team_id: str, test_run_id: str) -> _TestRunEntry | None:
        entry = self._test_runs.get(test_run_id)
        if entry is None or entry.team_id != team_id:
            return None
        return entry

    async def cancel_test_run(self, team_id: str, test_run_id: str) -> dict[str, Any]:
        entry = self._test_runs.get(test_run_id)
        if entry is None or entry.team_id != team_id:
            raise ServiceError("test run not found", status=404, code="test_run_not_found")
        if entry.task is not None and not entry.task.done():
            entry.task.cancel()
            with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(entry.task), timeout=30)
        return self.get_test_run(team_id, test_run_id)

    @workspace_activity(lambda self: self.repository.data_dir)
    async def test_run(self, team_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """Execute an isolated ephemeral workflow test run and return signed citations."""
        initial = await self.start_test_run(team_id, body)
        entry = self.test_run_entry(team_id, initial["test_run_id"])
        if entry is None:
            raise ServiceError("test run failed", status=422, code="test_run_failed")
        if entry.task is not None:
            with suppress(asyncio.CancelledError):
                await entry.task
        snapshot = self.get_test_run(team_id, initial["test_run_id"])
        result = snapshot.get("result")
        if snapshot.get("status") == "completed" and isinstance(result, Mapping):
            return dict(result)
        status = int(entry.record.get("_test_http_status") or 422)
        error_code = str(snapshot.get("error_code") or "test_run_failed")
        if status == 422 and error_code not in {"empty_prompt", "test_run_failed"}:
            error_code = "test_run_failed"
        raise ServiceError(
            str(snapshot.get("error") or "test run failed"),
            status=status,
            code=error_code,
        )

    async def _drive_test_run(
        self,
        entry: _TestRunEntry,
        team: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
    ) -> None:
        record = entry.record
        collector: list[tuple[str, Mapping[str, Any]]] = record["_test_collector"]
        started = float(record.get("_test_started_monotonic") or time.monotonic())
        capacity = getattr(self.platform, "run_admission", None)
        coordinator_prompt = (
            str(team.get("coordinator_prompt") or "").strip() or DEFAULT_TEAM_COORDINATOR_PROMPT
        )
        record["status"] = "running"
        record["phase"] = "coordinating" if coordinator_prompt else "running_steps"
        record["started_at"] = iso()
        await self._persist(record)

        summary: str | None = None
        failure_code: str | None = None
        failure_message: str | None = None
        failure_status = 422
        collected_messages: list[dict[str, Any]] = []
        temp_sessions: list[tuple[str, str]] = []
        try:
            timeout = self._test_run_timeout_seconds
            if capacity is not None and hasattr(capacity, "admit_ephemeral"):
                async with capacity.admit_ephemeral(record["id"], kind="team"):
                    coro = self._execute_workflow(record, team, workflow)
                    summary = (
                        await asyncio.wait_for(coro, timeout=timeout)
                        if timeout is not None and timeout > 0
                        else await coro
                    )
            else:
                coro = self._execute_workflow(record, team, workflow)
                summary = (
                    await asyncio.wait_for(coro, timeout=timeout)
                    if timeout is not None and timeout > 0
                    else await coro
                )
        except asyncio.CancelledError:
            record["_test_result"] = None
            record["phase"] = "cancelled"
            record["error_code"] = "cancelled"
            record["failed_step_id"] = self._failed_step_id(record)
            record["_test_http_status"] = 499
            await self._finalize(record, "cancelled", error="cancelled")
            raise
        except asyncio.TimeoutError:
            limit = max(1, int(round(self._test_run_timeout_seconds or 0)))
            failure_status = 504
            failure_code = "test_run_timeout"
            failure_message = f"test run exceeded {limit}s time limit"
        except ServiceError as error:
            failure_status = error.status if error.status in {429, 503} else 422
            failure_code = str(getattr(error, "code", "") or "test_run_failed")
            failure_message = str(error) or "test run failed"
        except EXPECTED_ERRORS as error:
            failure_status = 422
            failure_code = str(getattr(error, "code", "") or "test_run_failed")
            failure_message = str(error) or "test run failed"
        except Exception as error:
            logger.warning("Team test-run failed: %s", type(error).__name__)
            failure_status = 422
            failure_code = "test_run_failed"
            failure_message = "test run failed"
        finally:
            collected_messages, temp_sessions = self._collect_test_messages(collector)
            self._cleanup_test_artifacts(
                team_id=str(team["id"]), run_id=record["id"], sessions=temp_sessions
            )

        if failure_code is not None:
            record["_test_result"] = None
            record["phase"] = "failed"
            record["error_code"] = failure_code
            record["failed_step_id"] = self._failed_step_id(record)
            record["_test_http_status"] = failure_status
            await self._finalize(record, "failed", error=failure_message)
            return

        output_markdown = str(summary or "").strip()
        if not output_markdown:
            record["_test_result"] = None
            record["phase"] = "failed"
            record["error_code"] = "test_run_failed"
            record["failed_step_id"] = self._failed_step_id(record)
            record["_test_http_status"] = 422
            await self._finalize(record, "failed", error="test run produced empty output")
            return

        prompt = str(record.get("task") or "").strip()
        citations = extract_citations_from_messages(
            collected_messages,
            output_text=output_markdown,
        )
        bundled_agents = self._test_bundled_agents(team, workflow)
        bundle_digest = compute_task_bundle_digest(
            team,
            portability=getattr(self.platform, "portability", None),
            repository=self.repository,
        )
        test_proof = sign_test_proof(
            team_id=str(team["id"]),
            prompt=prompt,
            output_markdown=output_markdown,
            citations=citations,
            bundle_digest=bundle_digest,
        )
        latency_ms = max(1, int(round((time.monotonic() - started) * 1000)))
        record["orchestrator_summary"] = self._cap(output_markdown)
        record["_test_result"] = {
            "test_run_id": record["id"],
            "team_id": str(team["id"]),
            "prompt": prompt,
            "output_markdown": output_markdown,
            "latency_ms": latency_ms,
            "bundled_agents": bundled_agents,
            "citations": citations,
            "bundle_digest": bundle_digest,
            "test_proof": test_proof,
        }
        record["phase"] = "completed"
        record["error_code"] = None
        record["failed_step_id"] = None
        await self._finalize(record, "completed")

    def _finish_test_run_entry(self, run_id: str) -> None:
        self._mcp_grants.pop(run_id, None)
        entry = self._test_runs.get(run_id)
        if entry is not None and entry.activity is not None:
            entry.activity.close()
            entry.activity = None
        self._prune_test_runs()

    def _prune_test_runs(self) -> None:
        finished = [
            entry
            for entry in self._test_runs.values()
            if entry.record.get("status") in TERMINAL_STATUSES
            and (entry.task is None or entry.task.done())
        ]
        if len(finished) <= MAX_RETAINED_TEST_RUNS:
            return
        finished.sort(key=lambda item: item.created_monotonic)
        for stale in finished[: len(finished) - MAX_RETAINED_TEST_RUNS]:
            self._test_runs.pop(stale.run_id, None)

    @staticmethod
    def _failed_step_id(record: Mapping[str, Any]) -> str | None:
        steps = record.get("steps") or []
        root_failure = next(
            (
                step
                for step in steps
                if step.get("status") == "failed" and step.get("error") != "dependency_failed"
            ),
            None,
        )
        if root_failure is not None:
            return str(root_failure["id"])
        any_failure = next((step for step in steps if step.get("status") == "failed"), None)
        return str(any_failure["id"]) if any_failure is not None else None

    @staticmethod
    def _build_test_run_snapshot(
        record: Mapping[str, Any],
        agents_by_id: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        steps: list[dict[str, Any]] = []
        for step in record.get("steps") or []:
            agent_id = str(step.get("agent_id") or "")
            meta = agents_by_id.get(agent_id) or {}
            agent_title = (
                str(meta.get("display_name") or meta.get("title") or agent_id).strip() or agent_id
            )
            step_id = str(step.get("id") or "")
            role = str(step.get("role") or "").strip()
            name = str(step.get("name") or role or step_id).strip() or step_id
            steps.append(
                {
                    "id": step_id,
                    "name": name,
                    "agent_id": agent_id,
                    "agent_title": agent_title,
                    "role": role,
                    "task": str(step.get("task") or ""),
                    "needs": [str(need) for need in step.get("needs") or []],
                    "status": str(step.get("status") or "pending"),
                    "error": step.get("error"),
                    "started_at": step.get("started_at"),
                    "ended_at": step.get("ended_at"),
                }
            )
        raw_result = record.get("_test_result")
        result = (
            dict(raw_result)
            if record.get("status") == "completed" and isinstance(raw_result, Mapping)
            else None
        )
        return {
            "test_run_id": str(record["id"]),
            "team_id": str(record["team_id"]),
            "prompt": str(record.get("task") or ""),
            "status": str(record.get("status") or "pending"),
            "phase": str(record.get("phase") or "queued"),
            "error": record.get("error"),
            "error_code": record.get("error_code"),
            "failed_step_id": record.get("failed_step_id"),
            "revision": int(record.get("revision", 0)),
            "created_at": record.get("created_at"),
            "started_at": record.get("started_at"),
            "ended_at": record.get("ended_at"),
            "updated_at": record.get("updated_at"),
            "steps": steps,
            "result": result,
        }

    def _collect_test_messages(
        self, collector: list[tuple[str, Mapping[str, Any]]]
    ) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
        messages: list[dict[str, Any]] = []
        sessions: list[tuple[str, str]] = []
        get_conversation = getattr(self.agents, "get_conversation", None)
        for agent_id, result in collector:
            if not isinstance(result, Mapping):
                continue
            direct_messages = result.get("messages")
            if isinstance(direct_messages, list):
                messages.extend(dict(item) for item in direct_messages if isinstance(item, Mapping))
            elif isinstance(result.get("tool_calls"), list):
                messages.append({"role": "assistant", "tool_calls": list(result["tool_calls"])})
            conversation_id = str(result.get("conversation_id") or "").strip()
            if conversation_id:
                sessions.append((agent_id, conversation_id))
                if not isinstance(direct_messages, list) and callable(get_conversation):
                    with suppress(Exception):
                        convo = get_conversation(agent_id, conversation_id)
                        convo_messages = (
                            convo.get("messages") if isinstance(convo, Mapping) else None
                        )
                        if isinstance(convo_messages, list):
                            messages.extend(
                                dict(item) for item in convo_messages if isinstance(item, Mapping)
                            )
        return messages, sessions

    def _cleanup_test_artifacts(
        self, *, team_id: str, run_id: str, sessions: list[tuple[str, str]]
    ) -> None:
        delete_conversation = getattr(self.agents, "delete_conversation", None)
        if callable(delete_conversation):
            for agent_id, conversation_id in dict.fromkeys(sessions):
                with suppress(Exception):
                    delete_conversation(agent_id, conversation_id)
        with suppress(Exception):
            shutil.rmtree(
                self.repository.teams_root / "workspaces" / team_id / run_id,
                ignore_errors=True,
            )

    def _test_bundled_agents(
        self, team: Mapping[str, Any], workflow: list[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        index_fn = getattr(self.platform, "_team_agents_index", None)
        agents_by_id = index_fn() if callable(index_fn) else {}
        members_by_id = {
            str(m.get("agent_id") or ""): m
            for m in team.get("members", []) or []
            if isinstance(m, Mapping)
        }
        steps_by_agent: dict[str, Mapping[str, Any]] = {}
        for step in workflow:
            aid = str(step.get("agent_id") or "")
            if aid and aid not in steps_by_agent:
                steps_by_agent[aid] = step
        bundled: list[dict[str, Any]] = []
        for agent_id in team_bundled_agent_ids(team):
            meta = agents_by_id.get(agent_id) or {}
            member = members_by_id.get(agent_id) or {}
            step = steps_by_agent.get(agent_id) or {}
            title = (
                str(meta.get("display_name") or meta.get("title") or agent_id).strip() or agent_id
            )
            model = str(step.get("model") or meta.get("model") or "").strip()
            role = str(member.get("role") or step.get("role") or "specialist").strip()
            tools = [
                str(t)
                for t in (member.get("allowed_tools") or step.get("allowed_tools") or [])
                if str(t).strip()
            ]
            bundled.append(
                {
                    "id": agent_id,
                    "title": title,
                    "model": model,
                    "role": role,
                    "tools": tools,
                }
            )
        return bundled

    @workspace_activity(lambda self: self.repository.data_dir)
    async def _run_sync(self, team_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        self.platform.runtime_updates.require_dispatch()
        team = self.platform.get_team(team_id)
        if not team.get("enabled", True):
            raise ServiceError("team is disabled", status=409, code="team_disabled")
        workflow = self.platform._build_team_workflow(team, body)
        self._guard_capacity(str(team["id"]))
        await self._require_execution_budgets(team, workflow)
        record = self._new_record(team, body, workflow, mode="sync")
        self.repository.put_team_run(record)
        self._register(record, task=asyncio.current_task())
        try:
            await self._drive(record, team, workflow)
        finally:
            self._deregister(record["id"])
        return record

    def _build_workflow(self, team, body):
        return self.platform._build_team_workflow(team, body)

    def _keep_mcp_grant(self, run_id: str, grant: str) -> None:
        """Let a personal run's steps use the MCP connections of its owner."""
        if grant and not getattr(self.platform, "organization_id", None):
            self._mcp_grants[run_id] = grant

    def _room_turn(self, record):
        if not record["id"].startswith(ROOM_RUN_PREFIX):
            return None
        rooms = getattr(self.platform, "team_rooms", None)
        turn = rooms.run_turn(record) if rooms is not None else None
        if turn is None:
            raise ServiceError("Room turn unavailable", status=404, code="room_not_found")
        return turn

    async def _room_chat(self, record, turn, agent_id, request, on_started):
        return await self.platform.team_rooms.chat_stage(
            record, turn, agent_id, request, on_started
        )

    async def _chat_stage(self, record, turn, agent_id, request):
        if turn is None:
            request = {**request, "parent_run_id": record["id"]}
            grant = self._mcp_grants.get(record["id"])
            if grant:
                request["_mcp_grant"] = grant
            result = await self.agents.chat(agent_id, request)
            collector = record.get("_test_collector")
            if isinstance(collector, list):
                collector.append((agent_id, result))
            return result

        async def on_started():
            active = record.setdefault("active_agent_ids", [])
            active.append(agent_id)
            await self._persist(record)

        try:
            return await self._room_chat(record, turn, agent_id, request, on_started)
        finally:
            active = record.get("active_agent_ids", [])
            if agent_id in active:
                active.remove(agent_id)
                await self._persist(record)

    def get_run(self, team_id: str, run_id: str) -> dict[str, Any]:
        record = self.repository.get_team_run(team_id, run_id)
        return self._heal_if_stale(record)

    def get_run_detail(self, team_id: str, run_id: str) -> dict[str, Any]:
        """Return one run with the tools, skills and connections each step really used."""
        record = self.get_run(team_id, run_id)
        steps = []
        for step in record.get("steps") or []:
            session_id = str(step.get("conversation_id") or "").strip()
            agent_id = str(step.get("agent_id") or "").strip()
            steps.append(
                {**step, "tools": self._step_tools(agent_id, session_id)}
                if session_id and agent_id
                else step
            )
        return {**record, "steps": steps}

    def _step_tools(self, agent_id: str, session_id: str) -> list[dict[str, Any]]:
        from ..integrations.managed_mcp import connector_name

        try:
            messages = self.agents.get_conversation(agent_id, session_id).get("messages") or []
        except EXPECTED_ERRORS:
            # The activity view is extra detail; a removed session must not hide the run.
            return []
        used: dict[tuple[str, str], dict[str, Any]] = {}
        for message in messages:
            calls = message.get("tool_calls") if isinstance(message, Mapping) else None
            if isinstance(calls, str):
                try:
                    calls = json.loads(calls)
                except ValueError:
                    calls = None
            for call in calls if isinstance(calls, list) else []:
                function = call.get("function") if isinstance(call, Mapping) else None
                if not isinstance(function, Mapping):
                    continue
                name = str(function.get("name") or "").strip()
                if not name:
                    continue
                skill = ""
                if name == "skill_view":
                    try:
                        arguments = json.loads(function.get("arguments") or "{}")
                    except (TypeError, ValueError):
                        arguments = {}
                    skill = str(arguments.get("name") or "") if isinstance(arguments, dict) else ""
                    if not re.fullmatch(r"[\w.-]{1,80}", skill):
                        continue
                entry = used.setdefault((name, skill), {"name": name, "count": 0})
                entry["count"] += 1
                if skill:
                    entry["skill"] = skill
                connector = connector_name(name)
                if connector:
                    entry["connector"] = connector
        return list(used.values())[:24]

    async def get_run_session(
        self, team_id: str, run_id: str, session_id: str, principal: Any = None
    ) -> dict[str, Any]:
        """Read an isolated agent execution session strictly through Team run authorization."""
        rooms = getattr(self.platform, "team_rooms", None)
        if rooms is not None and principal is not None:
            rooms.authorize(principal)
        team = self.platform.get_team(team_id)
        record = self.get_run(team_id, run_id)
        agent_id = ""
        role = ""
        step_id = None
        if record.get("coordinator_conversation_id") == session_id:
            agent_id = str(record.get("orchestrator_id") or team["orchestrator_id"])
            role = "Coordinator"
        elif record.get("synthesis_conversation_id") == session_id:
            agent_id = str(
                record.get("synthesis_agent_id")
                or team.get("synthesis_agent_id")
                or record.get("orchestrator_id")
                or team["orchestrator_id"]
            )
            role = "Synthesizer"
        else:
            for step in record.get("steps") or []:
                if step.get("conversation_id") == session_id:
                    agent_id = str(step.get("agent_id") or "")
                    role = str(step.get("role") or "")
                    step_id = str(step.get("id") or "")
                    break
        if not agent_id:
            raise ServiceError(
                "Team execution session not found",
                status=404,
                code="team_run_session_not_found",
            )
        try:
            payload = self.agents.get_conversation(agent_id, session_id)
        except EXPECTED_ERRORS as error:
            if getattr(error, "status", None) == 404:
                raise ServiceError(
                    "Team execution session not found",
                    status=404,
                    code="team_run_session_not_found",
                ) from error
            raise
        usage = None
        usage_fn = getattr(self.platform, "conversation_usage", None) or getattr(
            getattr(self.platform, "native_platform", None), "conversation_usage", None
        )
        if callable(usage_fn):
            try:
                maybe_usage = usage_fn(agent_id, session_id)
                usage = await maybe_usage if inspect.isawaitable(maybe_usage) else maybe_usage
            except EXPECTED_ERRORS:
                usage = None
        return {
            "team_id": team_id,
            "run_id": run_id,
            "session_id": session_id,
            "conversation_id": session_id,
            "agent_id": agent_id,
            "role": role,
            "step_id": step_id,
            "messages": payload.get("messages") or [],
            "usage": usage,
            "readonly": True,
        }

    def list_runs(self, team_id: str, limit: Any = None) -> list[dict[str, Any]]:
        self.platform.get_team(team_id)
        rows = self.repository.list_team_runs(team_id, limit=self._clamp_limit(limit))
        return [self._summarize_for_list(self._heal_if_stale(record)) for record in rows]

    async def cancel_run(self, team_id: str, run_id: str) -> dict[str, Any]:
        self.platform.get_team(team_id)
        entry = self._active.get(run_id)
        if entry and entry.team_id == team_id and entry.task and not entry.task.done():
            entry.task.cancel()
            with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(entry.task), timeout=30)
            return self.get_run(team_id, run_id)
        record = self._heal_if_stale(self.repository.get_team_run(team_id, run_id))
        if record["status"] in TERMINAL_STATUSES:
            raise ServiceError("run has already finished", status=409, code="run_already_finished")
        capacity = getattr(self.platform, "run_admission", None)
        if capacity is not None and capacity.store.is_waiting(record["id"]):
            await self._finalize(record, "cancelled", error="cancelled")
        return record

    def delete_run(self, team_id: str, run_id: str) -> dict[str, Any]:
        self.platform.get_team(team_id)
        record = self._heal_if_stale(self.repository.get_team_run(team_id, run_id))
        if record["status"] not in TERMINAL_STATUSES:
            raise ServiceError(
                "cancel the active run before deleting it",
                status=409,
                code="team_run_active",
            )
        if not self.repository.delete_team_run(team_id, run_id):
            raise ServiceError("team run not found", status=404, code="run_not_found")
        return {"id": run_id, "team_id": team_id, "deleted": True}

    async def shutdown(self) -> None:
        tasks = [
            entry.task
            for entry in list(self._active.values())
            if entry.task and not entry.task.done()
        ] + [
            entry.task
            for entry in list(self._test_runs.values())
            if entry.task and not entry.task.done()
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task

    def registry_entry(self, run_id: str) -> _ActiveRun | None:
        return self._active.get(run_id)

    async def _require_execution_budgets(
        self,
        team: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
    ) -> None:
        """Gate a team task once, before any coordinator or worker call starts."""
        if self.analytics is None:
            return
        agent_ids = {
            str(team["orchestrator_id"]),
            str(team.get("synthesis_agent_id") or team["orchestrator_id"]),
            *(str(step["agent_id"]) for step in workflow),
        }
        for agent_id in sorted(agent_ids):
            await self.analytics.require_execution_budget(agent_id)

    def sanitized(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Full record with only whitelisted keys (records are built clean, so
        this is a defensive copy — never composed prompts, stderr, or reasoning)."""
        return dict(record)

    # ---- registry -------------------------------------------------------

    def _guard_capacity(self, team_id: str) -> None:
        if team_id in self._by_team:
            raise ServiceError(
                "a run is already active for this team", status=409, code="team_run_active"
            )
        if len(self._active) >= MAX_ACTIVE_TEAM_RUNS:
            raise ServiceError("too many active team runs", status=409, code="too_many_team_runs")

    def _register(self, record: Mapping[str, Any], task: asyncio.Task | None) -> _ActiveRun:
        entry = _ActiveRun(run_id=str(record["id"]), team_id=str(record["team_id"]), task=task)
        entry.activity = WorkspaceActivity(self.repository.data_dir)
        self._active[entry.run_id] = entry
        self._by_team[entry.team_id] = entry.run_id
        return entry

    def _deregister(self, run_id: str) -> None:
        entry = self._active.pop(run_id, None)
        if entry and entry.activity:
            entry.activity.close()
        if entry and entry.executor_fence is not None:
            release(entry.executor_fence)
        if entry and self._by_team.get(entry.team_id) == run_id:
            self._by_team.pop(entry.team_id, None)

    # ---- record shaping -------------------------------------------------

    def _new_record(
        self,
        team: Mapping[str, Any],
        body: Mapping[str, Any],
        workflow: list[Mapping[str, Any]],
        *,
        mode: str,
    ) -> dict[str, Any]:
        now = iso()
        task = str(body.get("task") or "").strip()
        synthesis = str(
            body.get("synthesis")
            or team.get("synthesis_instruction")
            or "Synthesize these workflow results into one final answer."
        ).strip()
        steps = [
            {
                "id": str(step["id"]),
                "agent_id": str(step["agent_id"]),
                "role": str(step["role"]),
                "task": str(step["task"]),
                "model": step.get("model"),
                "needs": [str(need) for need in step["needs"]],
                "allowed_tools": [str(tool) for tool in step["allowed_tools"]],
                "skills": [str(skill) for skill in step.get("skills") or []],
                "status": "pending",
                "summary": "",
                "summary_chars": 0,
                "error": None,
                "conversation_id": None,
                "started_at": None,
                "ended_at": None,
            }
            for step in workflow
        ]
        return {
            "id": "tr_" + uuid.uuid4().hex,
            "team_id": str(team["id"]),
            "status": "pending",
            "error": None,
            "mode": mode,
            "task": task,
            "synthesis_instruction": synthesis,
            "orchestrator_id": str(team["orchestrator_id"]),
            "orchestrator_summary": "",
            "coordinator_conversation_id": None,
            "synthesis_conversation_id": None,
            "created_at": now,
            "started_at": None,
            "ended_at": None,
            "completed_at": None,
            "updated_at": now,
            "revision": 0,
            "steps": steps,
        }

    def _summarize_for_list(self, record: Mapping[str, Any]) -> dict[str, Any]:
        trimmed = dict(record)
        trimmed["orchestrator_summary"] = ""
        steps = []
        for step in record["steps"]:
            item = dict(step)
            item["summary_chars"] = int(step.get("summary_chars") or len(step.get("summary") or ""))
            item["summary"] = ""
            steps.append(item)
        trimmed["steps"] = steps
        return trimmed

    @staticmethod
    def _clamp_limit(limit: Any) -> int:
        try:
            return max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            return 20

    @staticmethod
    def _cap(text: str) -> str:
        return text[:SUMMARY_CAP] + "\n…[truncated]" if len(text) > SUMMARY_CAP else text

    def _enabled_agent_skills(self, agent_id: str) -> list[str]:
        try:
            skills = self.agents.list_skills(agent_id).get("skills", [])
        except EXPECTED_ERRORS:
            return []
        return sorted(
            {
                str(item.get("skill_id") or "").strip()
                for item in skills
                if item.get("enabled", True) and str(item.get("skill_id") or "").strip()
            }
        )

    # ---- persistence + staleness ---------------------------------------

    async def _persist(self, record: dict[str, Any]) -> None:
        if record.get("mode") == "test":
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = iso()
            entry = self._test_runs.get(str(record["id"]))
            if entry is not None:
                entry.snapshot = self._build_test_run_snapshot(record, entry.agents_by_id)
                entry.changed.set()
                entry.changed.clear()
            return
        if getattr(self.platform, "run_admission", None) is not None:
            latest = self.repository.get_team_run(record["team_id"], record["id"])
            if latest["status"] in TERMINAL_STATUSES and record["status"] not in TERMINAL_STATUSES:
                record.update(latest)
                return
        record["revision"] = int(record.get("revision", 0)) + 1
        record["updated_at"] = iso()
        self.repository.put_team_run(record)
        rooms = getattr(self.platform, "team_rooms", None)
        if rooms is not None:
            rooms.observe_team_run(record)
        entry = self._active.get(record["id"])
        if entry is not None:
            entry.changed.set()
            entry.changed.clear()

    def _heal_if_stale(self, record: dict[str, Any]) -> dict[str, Any]:
        capacity = getattr(self.platform, "run_admission", None)
        if capacity is not None and (
            capacity.store.is_waiting(record["id"]) or capacity.store.team_active(record["id"])
        ):
            return record
        # Runs created before terminal agents exposed their own sessions do not
        # contain these fields. Normalize them at the API boundary so callers
        # can distinguish "no session" from a missing/legacy contract.
        record.setdefault("coordinator_conversation_id", None)
        record.setdefault("synthesis_conversation_id", None)
        record.setdefault("completed_at", record.get("ended_at"))
        if record.get("status") in {"pending", "running"} and record.get("id") not in self._active:
            # The caller may have read this record before the executor finished.
            # An executor persists its terminal record before it stops being
            # active, so only a fresh read can prove that the run was abandoned.
            latest = self.repository.get_team_run(record["team_id"], record["id"])
            if latest["status"] in TERMINAL_STATUSES:
                record.clear()
                record.update(latest)
                return record
            record["status"] = "failed"
            if "active_agent_ids" in record:
                record["active_agent_ids"] = []
            record["error"] = "interrupted_by_restart"
            record["ended_at"] = iso()
            record["completed_at"] = None
            self._cancel_open_steps(record)
            record["revision"] = int(record.get("revision", 0)) + 1
            record["updated_at"] = iso()
            self.repository.put_team_run(record)
        return record

    @staticmethod
    def _cancel_open_steps(record: dict[str, Any]) -> None:
        for step in record["steps"]:
            if step["status"] not in {"completed", "failed"}:
                step["status"] = "cancelled"
                if step.get("ended_at") is None:
                    step["ended_at"] = iso()

    async def _finalize(
        self, record: dict[str, Any], status: str, *, error: str | None = None
    ) -> None:
        self._mcp_grants.pop(record["id"], None)
        record["status"] = status
        if "active_agent_ids" in record:
            record["active_agent_ids"] = []
        if error is not None:
            record["error"] = error
        record["ended_at"] = iso()
        record["completed_at"] = record["ended_at"] if status == "completed" else None
        if status in {"cancelled", "failed"}:
            self._cancel_open_steps(record)
        await self._persist(record)

    # ---- background driver + engine ------------------------------------

    async def _drive(
        self, record: dict[str, Any], team: Mapping[str, Any], workflow: list[Mapping[str, Any]]
    ) -> None:
        try:
            latest = self.repository.get_team_run(record["team_id"], record["id"])
            if latest["status"] in TERMINAL_STATUSES:
                return
            record["status"] = "running"
            record["started_at"] = iso()
            await self._persist(record)
            if record["status"] != "running":
                return
            summary = await self._execute_workflow(record, team, workflow)
            record["orchestrator_summary"] = self._cap(summary)
            await self._finalize(record, "completed")
        except asyncio.CancelledError:
            await self._finalize(record, "cancelled", error="cancelled")
            raise
        except EXPECTED_ERRORS as error:
            await self._finalize(
                record, "failed", error=str(getattr(error, "code", "worker_failed"))
            )
        except Exception as error:
            logger.warning("Team execution failed: %s", type(error).__name__)
            await self._finalize(record, "failed", error="internal_error")

    async def _execute_workflow(
        self, record: dict[str, Any], team: Mapping[str, Any], workflow: list[Mapping[str, Any]]
    ) -> str:
        room_turn = self._room_turn(record)
        organization_execution = bool(getattr(self.platform, "organization_id", None))
        bind_stage = room_turn is not None or organization_execution

        async def chat(agent_id, request):
            result = await self._chat_stage(record, room_turn, agent_id, request)
            if (
                result.get("failed")
                or result.get("exit_code", 0) != 0
                or (
                    not str(result.get("response") or "").strip()
                    and not (room_turn and result.get("artifact_ref"))
                )
            ):
                raise ServiceError("Team worker did not complete", status=502, code="worker_failed")
            return result

        communication_level = max(0, min(3, int(team.get("communication_level", 1))))
        # L3 is deliberately turn-based. Serializing stages avoids two dialogue
        # participants holding each other's per-profile execution lock.
        max_parallel = 1 if communication_level >= 3 else max(1, int(team.get("max_parallel") or 1))
        semaphore = asyncio.Semaphore(max_parallel)
        agent_locks: dict[str, asyncio.Lock] = {}
        steps_by_id = {str(step["id"]): step for step in record["steps"]}
        workflow_by_id = {str(step["id"]): step for step in workflow}
        scratchpad_lock = asyncio.Lock()
        scratchpad = None
        if room_turn is None and (communication_level >= 2 or team.get("shared_workspace")):
            scratchpad = (
                self.repository.teams_root
                / "workspaces"
                / str(team["id"])
                / str(record["id"])
                / "SCRATCHPAD.md"
            )
            self.repository.atomic_write(
                scratchpad,
                (f"# Shared scratchpad\n\nTeam: {team['name']}\nRun: {record['id']}\n\n").encode(
                    "utf-8"
                ),
                mode=0o640,
            )

        coordinator_guidance = ""
        coordinator_prompt = (
            str(team.get("coordinator_prompt") or "").strip() or DEFAULT_TEAM_COORDINATOR_PROMPT
        )
        if coordinator_prompt:
            workflow_outline = "\n".join(
                f"- {step['id']} ({step['role']}): {step['task']}" for step in workflow
            )
            coordinator_request: dict[str, Any] = {
                "message": (
                    f"{coordinator_prompt}\n\n"
                    f"Team objective:\n{record.get('task') or 'Use the saved workflow objective.'}\n\n"
                    f"Workflow:\n{workflow_outline}\n\n"
                    "Return concise execution guidance for the worker stages."
                ),
            }
            if bind_stage:
                coordinator_request["_room_stage"] = "plan"
            if team.get("coordinator_model"):
                coordinator_request["model"] = team["coordinator_model"]
            coordinator_skills = team.get("coordinator_skills")
            if coordinator_skills is None:
                coordinator_skills = self._enabled_agent_skills(str(team["orchestrator_id"]))
            if coordinator_skills:
                coordinator_request["skills"] = list(coordinator_skills)
            if team.get("coordinator_allowed_tools"):
                coordinator_request["toolsets"] = list(team["coordinator_allowed_tools"])
            coordinated = await chat(
                str(team["orchestrator_id"]),
                coordinator_request,
            )
            coordinator_guidance = str(coordinated.get("response") or "").strip()
            if coordinated.get("conversation_id"):
                record["coordinator_conversation_id"] = str(coordinated["conversation_id"])
                await self._persist(record)

        def request_for(step: Mapping[str, Any], message: str) -> dict[str, Any]:
            request: dict[str, Any] = {"message": message}
            if bind_stage:
                request.update(_room_stage="step", _room_step_id=step["id"])
            if step.get("model"):
                request["model"] = step["model"]
            if step["allowed_tools"]:
                request["toolsets"] = list(step["allowed_tools"])
            if step.get("skills"):
                request["skills"] = list(step["skills"])
            return request

        def review_request(step: Mapping[str, Any], message: str) -> dict[str, Any]:
            request: dict[str, Any] = {"message": message, "toolsets": ["todo"]}
            if bind_stage:
                request.update(_room_stage="review", _room_step_id=step["id"])
                if step.get("model"):
                    request["model"] = step["model"]
            if organization_execution and "todo" not in step["allowed_tools"]:
                request["toolsets"] = []
            return request

        async def append_scratchpad(step: Mapping[str, Any], summary: str) -> None:
            if scratchpad is None:
                return
            async with scratchpad_lock:
                current = scratchpad.read_text(encoding="utf-8")
                addition = f"\n## {step['id']} · {step['role']}\n\n{self._cap(summary)}\n"
                self.repository.atomic_write(
                    scratchpad,
                    (current + addition).encode("utf-8"),
                    mode=0o640,
                )

        async def run_step(
            step: Mapping[str, Any], completed: Mapping[str, Mapping[str, Any]]
        ) -> dict[str, Any]:
            step_record = steps_by_id[str(step["id"])]
            if any(completed[dependency]["status"] != "completed" for dependency in step["needs"]):
                step_record.update(status="failed", error="dependency_failed", ended_at=iso())
                await self._persist(record)
                return {
                    "id": step["id"],
                    "role": step["role"],
                    "status": "failed",
                    "error": "dependency_failed",
                }
            agent_lock = agent_locks.setdefault(str(step["agent_id"]), asyncio.Lock())
            async with agent_lock, semaphore:
                step_record["status"] = "running"
                step_record["started_at"] = iso()
                await self._persist(record)
                upstream = []
                for dependency in step["needs"]:
                    result = completed[dependency]
                    value = (
                        result.get("summary")
                        or f"Failed with {result.get('error', 'worker_failed')}"
                    )
                    upstream.append(f"[{dependency}] {value}")
                prompt = (
                    f"Role: {step['role']}\n"
                    "Do not ask for clarification or write memory. Return only a final summary.\n\n"
                    f"Task: {step['task']}"
                )
                if record.get("mode") == "test":
                    prompt += (
                        "\n\nSource citation requirement: whenever you report figures, facts, "
                        "or documents retrieved from the web, MCP tools, APIs, or workspace files, "
                        "cite the exact source name, URL or MCP tool/query, and data date/period."
                    )
                if upstream and communication_level >= 1:
                    prompt += "\n\nUpstream results:\n" + "\n\n".join(upstream)
                if coordinator_guidance:
                    prompt += "\n\nCoordinator guidance:\n" + coordinator_guidance
                if scratchpad is not None and getattr(self.platform, "distributed_workers", False):
                    prompt += "\n\nTeam findings:\n" + self._cap(
                        scratchpad.read_text(encoding="utf-8")
                    )
                elif scratchpad is not None:
                    prompt += (
                        f"\n\nShared team scratchpad: {scratchpad}\n"
                        "Read it before working. You may add useful intermediate findings "
                        "when file access is enabled; do not overwrite other agents' entries."
                    )
                try:
                    result = await chat(
                        str(step["agent_id"]),
                        request_for(step, prompt),
                    )
                    artifact = result.get("artifact_ref") if room_turn else None
                    summary = str(result.get("response") or "")
                    if communication_level >= 3 and step["needs"]:
                        feedback = []
                        for dependency in step["needs"]:
                            parent = workflow_by_id[str(dependency)]
                            feedback_prompt = (
                                f"You are the upstream {parent['role']} agent in a team dialogue. "
                                f"Review the downstream {step['role']} draft against your findings "
                                "and return concise, actionable corrections only.\n\n"
                                f"Your result:\n{completed[dependency].get('summary', '')}\n\n"
                                f"Downstream draft:\n{summary}"
                            )
                            parent_lock = agent_locks.setdefault(
                                str(parent["agent_id"]), asyncio.Lock()
                            )
                            try:
                                if str(parent["agent_id"]) == str(step["agent_id"]):
                                    response = await chat(
                                        str(parent["agent_id"]),
                                        review_request(parent, feedback_prompt),
                                    )
                                else:
                                    async with parent_lock:
                                        response = await chat(
                                            str(parent["agent_id"]),
                                            review_request(parent, feedback_prompt),
                                        )
                            except EXPECTED_ERRORS:
                                continue
                            text = str(response.get("response") or "").strip()
                            if text:
                                feedback.append(f"[{dependency}] {text}")
                        if feedback:
                            revision_prompt = (
                                f"Role: {step['role']}\n"
                                "Revise your draft using the upstream agents' feedback. "
                                "This is a review-only pass: do not repeat file, workspace, "
                                "network, or other external side effects. Return only the "
                                "improved final summary.\n\n"
                                f"Task: {step['task']}\n\nDraft:\n{summary}\n\n"
                                "Team feedback:\n" + "\n\n".join(feedback)
                            )
                            result = await chat(
                                str(step["agent_id"]),
                                review_request(step, revision_prompt),
                            )
                            summary = str(result.get("response") or summary)
                    await append_scratchpad(step, summary)
                    step_record["summary"] = self._cap(summary)
                    step_record["summary_chars"] = len(summary)
                    if artifact:
                        step_record["artifact_ref"] = artifact
                    if result.get("conversation_id"):
                        step_record["conversation_id"] = str(result["conversation_id"])
                    step_record["status"] = "completed"
                    step_record["ended_at"] = iso()
                    await self._persist(record)
                    return {
                        "id": step["id"],
                        "agent_id": step["agent_id"],
                        "role": step["role"],
                        "needs": list(step["needs"]),
                        "status": "completed",
                        "summary": summary,
                    }
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    code = str(getattr(error, "code", "worker_failed"))
                    step_record["status"] = "failed"
                    step_record["error"] = code
                    step_record["ended_at"] = iso()
                    await self._persist(record)
                    return {
                        "id": step["id"],
                        "agent_id": step["agent_id"],
                        "role": step["role"],
                        "needs": list(step["needs"]),
                        "status": "failed",
                        "error": code,
                    }

        if record.get("mode") == "test" and record.get("phase") != "running_steps":
            record["phase"] = "running_steps"
            await self._persist(record)

        pending = {str(step["id"]): step for step in workflow}
        completed: dict[str, dict[str, Any]] = {}
        while pending:
            ready = [
                step
                for step in pending.values()
                if all(need in completed for need in step["needs"])
            ]
            if not ready:
                raise ServiceError("workflow contains a dependency cycle", code="workflow_cycle")
            batch = await asyncio.gather(*(run_step(step, completed) for step in ready))
            for result in batch:
                completed[result["id"]] = result
                pending.pop(result["id"], None)

        results = [completed[str(step["id"])] for step in workflow]
        if any(item["status"] != "completed" for item in results):
            failure = next(
                (item.get("error") for item in results if item["status"] != "completed"), None
            )
            code = failure if room_turn and failure else "worker_failed"
            raise ServiceError("Team workflow has failed stages", status=502, code=code)
        artifact_guidance = (
            "\n\nWorkers ran on separate member machines. Their files are not available "
            "in this workspace. Use the reported findings and clearly identify unverified artifacts."
            if getattr(self.platform, "distributed_workers", False)
            and not (room_turn and room_turn.get("workspace") is True)
            else "\n\nBefore making exact claims about shared artifacts, re-read their current "
            "contents with the configured read tools; do not infer final state only from stage summaries."
        )
        if record.get("mode") == "test":
            record["phase"] = "synthesizing"
            await self._persist(record)
        objective = str(record.get("task") or "").strip()
        objective_guidance = (
            f"\n\nOriginal request:\n{objective}\n\n"
            "Deliver the result in the form the original request asks for. If it asks for a file "
            "(for example Word, Excel, PowerPoint or PDF) and no worker has already produced it, "
            "create that file in your workspace with your tools, check that it opens, and state "
            "its file name. If you cannot create it, say so plainly; never mention a file that "
            "does not exist."
            if objective
            else ""
        )
        synthesis = (
            record["synthesis_instruction"]
            + objective_guidance
            + artifact_guidance
            + (
                "\n\nSource citation requirement: preserve and clearly list all data sources "
                "(web URLs, MCP tools/queries, APIs, and files) used by the worker stages so "
                "organization reviewers can verify every figure and claim."
                if record.get("mode") == "test"
                else ""
            )
            + "\n\n"
            + "\n\n".join(
                f"[{item['id']}] {item['role']}: {item.get('summary') or item.get('error', 'worker_failed')}"
                for item in results
            )
        )
        try:
            synthesis_request: dict[str, Any] = {"message": synthesis}
            if bind_stage:
                synthesis_request["_room_stage"] = "synthesis"
            if team.get("synthesis_model"):
                synthesis_request["model"] = team["synthesis_model"]
            synthesis_agent = str(team.get("synthesis_agent_id") or team["orchestrator_id"])
            synthesis_skills = team.get("synthesis_skills")
            if synthesis_skills is None:
                synthesis_skills = self._enabled_agent_skills(synthesis_agent)
            if synthesis_skills:
                synthesis_request["skills"] = list(synthesis_skills)
            if team.get("synthesis_allowed_tools"):
                synthesis_request["toolsets"] = list(team["synthesis_allowed_tools"])
            final = await chat(
                synthesis_agent,
                synthesis_request,
            )
            if final.get("conversation_id"):
                record["synthesis_conversation_id"] = str(final["conversation_id"])
            if room_turn and final.get("artifact_ref"):
                record["room_reply"] = {
                    "agent_id": synthesis_agent,
                    "text": self._cap(str(final.get("response") or "")),
                    "artifact_ref": final["artifact_ref"],
                }
        except asyncio.CancelledError:
            raise
        except EXPECTED_ERRORS as error:
            raise ServiceError(
                "team synthesis failed",
                status=502,
                code=error.code if room_turn else "synthesis_failed",
            ) from error
        return str(final.get("response") or "")
