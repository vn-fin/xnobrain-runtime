"""Team execution and guidance service for direct Team chat and Brain team calls."""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import nullcontext
from typing import Any, Mapping

from ..defaults import BIG_BROTHER_AGENT_ID
from ..models.team_chat import TeamCallMember, TeamRunWorkflow
from ..repositories.base import StoreError
from .base import ServiceError
from .constants import DEFAULT_TEAM_SYNTHESIS_PROMPT, SAFE_TOOLSETS
from .errors import EXPECTED_ERRORS
from .teams import enabled_team_agent_ids, resolve_team_lead


class TeamChatService:
    """Runs saved Team workflows and individual Team members inside active chats."""

    def __init__(self, platform: Any) -> None:
        self.platform = platform
        self.repository = platform.repository

    def _require_team(self, team_id: str) -> dict[str, Any]:
        try:
            team = self.platform.get_team(team_id)
        except StoreError as error:
            if getattr(error, "status", 0) == 404:
                raise ServiceError("team not found", status=404, code="team_not_found") from error
            raise
        if not team.get("enabled", True):
            raise ServiceError("team is disabled", status=409, code="team_disabled")
        return team

    def _member_directory(self, team: Mapping[str, Any]) -> list[dict[str, Any]]:
        agents_by_id = self.platform._team_agents_index()
        by_id: dict[str, dict[str, Any]] = {}
        ordered_ids: list[str] = []

        def ensure_entry(agent_id: str, role: str, tools: list[str]) -> dict[str, Any]:
            if agent_id not in by_id:
                meta = agents_by_id.get(agent_id) or {}
                display_name = (
                    str(meta.get("display_name") or meta.get("title") or agent_id).strip()
                    or agent_id
                )
                model = str(meta.get("model") or (meta.get("config") or {}).get("model") or "")
                by_id[agent_id] = {
                    "agent_id": agent_id,
                    "display_name": display_name,
                    "role": role,
                    "model": model,
                    "allowed_tools": [tool for tool in tools if tool in SAFE_TOOLSETS],
                }
                ordered_ids.append(agent_id)
            return by_id[agent_id]

        for member in team.get("members") or []:
            if not isinstance(member, Mapping) or not member.get("enabled", True):
                continue
            aid = str(member.get("agent_id") or "").strip()
            if not aid or aid == BIG_BROTHER_AGENT_ID:
                continue
            ensure_entry(
                aid,
                str(member.get("role") or "specialist").strip() or "specialist",
                [str(tool) for tool in (member.get("allowed_tools") or [])],
            )

        for step in team.get("workflow") or []:
            if not isinstance(step, Mapping):
                continue
            aid = str(step.get("agent_id") or "").strip()
            if not aid or aid == BIG_BROTHER_AGENT_ID:
                continue
            ensure_entry(
                aid,
                str(step.get("role") or step.get("id") or "specialist").strip() or "specialist",
                [str(tool) for tool in (step.get("allowed_tools") or [])],
            )

        for key, fallback_role in (
            ("orchestrator_id", "lead"),
            ("synthesis_agent_id", "synthesis"),
        ):
            aid = str(team.get(key) or "").strip()
            if not aid or aid == BIG_BROTHER_AGENT_ID:
                continue
            ensure_entry(aid, fallback_role, [])

        return [by_id[aid] for aid in ordered_ids]

    def build_guidance(self, team_id: str, current_agent_id: str) -> str | None:
        try:
            team = self.platform.get_team(team_id)
        except (StoreError, ServiceError):
            return None

        members = self._member_directory(team)
        member_lines = [
            (
                f"- `{item['agent_id']}` ({item['display_name']}, role: {item['role']}"
                + (f", model: {item['model']}" if item["model"] else "")
                + (f", tools: {', '.join(item['allowed_tools'])}" if item["allowed_tools"] else "")
                + ")"
            )
            for item in members
        ]
        workflow_lines = [
            (
                f"- Stage `{step.get('id')}` -> agent `{step.get('agent_id')}` "
                f"({step.get('role') or 'specialist'})"
                + (f" [needs: {', '.join(step['needs'])}]" if step.get("needs") else "")
                + f": {step.get('task') or ''}"
            )
            for step in (team.get("workflow") or [])
            if isinstance(step, Mapping)
        ]

        sections = [
            f"You are speaking directly with the user on behalf of Team `{team['name']}` "
            f"(ID: `{team['id']}`). Your active profile is `{current_agent_id}`. "
            "Brain is NOT part of this team conversation — coordinate and execute strictly as this Team.",
        ]
        if team.get("description"):
            sections.append(f"Team description: {team['description']}")
        if member_lines:
            sections.append("Team members:\n" + "\n".join(member_lines))
        if workflow_lines:
            sections.append("Configured Team workflow:\n" + "\n".join(workflow_lines))
        sections.append(
            "How to respond in this Team conversation:\n"
            "- When the user asks the Team to perform a substantive task, analysis, lookup, or deliverable "
            "covered by the Team's workflow, call `team_run_workflow(task=...)` so the specialist stages "
            "execute across their configured profiles, tools, and models.\n"
            "- When consulting or re-running a single specialist teammate, call "
            "`team_call_member(agent_id=..., task=..., context=...)`.\n"
            "- For brief conversational greetings, clarifications, or questions about prior results in this "
            "thread, reply directly without unnecessary workflow runs.\n"
            "- Never fabricate teammate outputs or claim a teammate checked live sources unless you invoked "
            "`team_run_workflow` or `team_call_member` and inspected its returned results."
        )
        return "\n\n".join(sections)

    def _emit_worker(self, emit_worker_event: Any, event_type: str, **kwargs: Any) -> None:
        if not callable(emit_worker_event):
            return
        preview = str(kwargs.get("goal") or kwargs.get("summary") or "")
        emit_worker_event(event_type, None, preview, None, **kwargs)

    async def _require_budgets(self, agent_ids: set[str]) -> None:
        analytics = getattr(self.platform, "analytics", None)
        if analytics is None:
            return
        for agent_id in sorted(aid for aid in agent_ids if aid):
            await analytics.require_execution_budget(agent_id)

    def _enabled_skills(self, agent_id: str) -> list[str]:
        team_runs = getattr(self.platform, "team_runs", None)
        if team_runs is not None and callable(getattr(team_runs, "_enabled_agent_skills", None)):
            return list(team_runs._enabled_agent_skills(agent_id))
        return []

    async def _chat_member(
        self,
        agent_id: str,
        request: dict[str, Any],
        *,
        admission: Any = None,
    ) -> dict[str, Any]:
        from ..integrations.run_admission import admitted_root

        scope = admitted_root(admission) if admission is not None else nullcontext()
        with scope:
            result = await self.platform.agents.chat(agent_id, request)
        if (
            result.get("failed")
            or result.get("exit_code", 0) != 0
            or not str(result.get("response") or "").strip()
        ):
            raise ServiceError("Team worker did not complete", status=502, code="worker_failed")
        return result

    async def execute_team_workflow(
        self,
        team_id: str,
        task: str,
        *,
        parent_run_id: str,
        synthesis_instruction: str | None = None,
        emit_worker_event: Any = None,
        admission: Any = None,
        tool_name: str = "team_run_workflow",
        synthesize_parallel_leaves: bool = False,
    ) -> dict[str, Any]:
        del tool_name
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()

        team = self._require_team(team_id)
        workflow = self.platform._build_team_workflow(team, {"task": task})
        agents_by_id = self.platform._team_agents_index()
        synth_candidate = resolve_team_lead(team)
        has_non_brain_synth = bool(synth_candidate and synth_candidate != BIG_BROTHER_AGENT_ID)

        budget_ids = {str(step["agent_id"]) for step in workflow}
        if synthesize_parallel_leaves and has_non_brain_synth:
            budget_ids.add(synth_candidate)
        await self._require_budgets(budget_ids)

        communication_level = max(0, min(3, int(team.get("communication_level", 1))))
        max_parallel = max(1, int(team.get("max_parallel") or 1))
        semaphore = asyncio.Semaphore(max_parallel)
        agent_locks: dict[str, asyncio.Lock] = {}
        index_by_step = {str(step["id"]): idx for idx, step in enumerate(workflow)}
        invocation_token = uuid.uuid4().hex[:8]
        total_workers = len(workflow)

        def display_name_for(agent_id: str) -> str:
            meta = agents_by_id.get(agent_id) or {}
            return (
                str(meta.get("display_name") or meta.get("title") or agent_id).strip() or agent_id
            )

        async def run_step(
            step: Mapping[str, Any], completed: Mapping[str, Mapping[str, Any]]
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            step_id = str(step["id"])
            step_idx = index_by_step[step_id]
            member_id = str(step["agent_id"])
            display_name = display_name_for(member_id)
            child_run_id = f"{parent_run_id}:team:{invocation_token}:{step_id}"

            if any(completed[dep]["status"] != "completed" for dep in step["needs"]):
                err = "Upstream dependency failed"
                self._emit_worker(
                    emit_worker_event,
                    "subagent.complete",
                    task_index=step_idx,
                    task_count=total_workers,
                    concurrency=max_parallel,
                    child_run_id=child_run_id,
                    agent_id=member_id,
                    subagent_id=display_name,
                    handoff_label=str(step["role"]),
                    goal=str(step["task"]),
                    status="error",
                    duration_seconds=0.0,
                    summary=err,
                )
                return (
                    {
                        "id": step_id,
                        "agent_id": member_id,
                        "agent_name": display_name,
                        "role": step["role"],
                        "needs": list(step["needs"]),
                        "status": "failed",
                        "error": "dependency_failed",
                    },
                    {
                        "task_index": step_idx,
                        "child_run_id": child_run_id,
                        "agent_id": member_id,
                        "subagent_id": display_name,
                        "handoff_label": str(step["role"]),
                        "goal": str(step["task"]),
                        "status": "error",
                        "error": err,
                        "duration_seconds": 0.0,
                    },
                )

            agent_lock = agent_locks.setdefault(member_id, asyncio.Lock())
            async with agent_lock, semaphore:
                started = time.monotonic()
                self._emit_worker(
                    emit_worker_event,
                    "subagent.start",
                    task_index=step_idx,
                    task_count=total_workers,
                    concurrency=max_parallel,
                    child_run_id=child_run_id,
                    agent_id=member_id,
                    subagent_id=display_name,
                    handoff_label=str(step["role"]),
                    goal=str(step["task"]),
                )
                upstream = []
                for dep in step["needs"]:
                    dep_res = completed[dep]
                    value = dep_res.get("summary") or f"Failed with {dep_res.get('error', 'error')}"
                    upstream.append(f"[{dep}] {value}")

                prompt_parts = [
                    f"Team: {team['name']}",
                    f"Role: {step['role']} (stage: {step_id})",
                    "Do not ask for clarification or write long-term memory. Return a focused, factual result for your stage.",
                    f"User request:\n{task}",
                    f"Stage task:\n{step['task']}",
                ]
                if upstream and communication_level >= 1:
                    prompt_parts.append("Upstream stage outputs:\n" + "\n\n".join(upstream))
                stage_request: dict[str, Any] = {
                    "message": "\n\n".join(prompt_parts),
                    "parent_run_id": parent_run_id,
                }
                if step.get("model"):
                    stage_request["model"] = step["model"]
                if step["allowed_tools"]:
                    stage_request["toolsets"] = list(step["allowed_tools"])
                if step.get("skills"):
                    stage_request["skills"] = list(step["skills"])

                try:
                    res = await self._chat_member(
                        member_id,
                        stage_request,
                        admission=admission,
                    )
                    duration = round(time.monotonic() - started, 3)
                    summary = str(res.get("response") or "").strip()
                    child_session_id = str(res.get("conversation_id") or "").strip() or None
                    self._emit_worker(
                        emit_worker_event,
                        "subagent.complete",
                        task_index=step_idx,
                        task_count=total_workers,
                        concurrency=max_parallel,
                        child_run_id=child_run_id,
                        agent_id=member_id,
                        subagent_id=display_name,
                        child_session_id=child_session_id or "",
                        handoff_label=str(step["role"]),
                        goal=str(step["task"]),
                        status="completed",
                        duration_seconds=duration,
                        summary=summary[:4_000],
                    )
                    return (
                        {
                            "id": step_id,
                            "agent_id": member_id,
                            "agent_name": display_name,
                            "role": step["role"],
                            "needs": list(step["needs"]),
                            "status": "completed",
                            "child_session_id": child_session_id,
                            "duration_seconds": duration,
                            "summary": summary,
                        },
                        {
                            "task_index": step_idx,
                            "child_run_id": child_run_id,
                            "agent_id": member_id,
                            "subagent_id": display_name,
                            "child_session_id": child_session_id,
                            "handoff_label": str(step["role"]),
                            "goal": str(step["task"]),
                            "status": "completed",
                            "summary": summary[:4_000],
                            "duration_seconds": duration,
                        },
                    )
                except asyncio.CancelledError:
                    raise
                except (*EXPECTED_ERRORS, ServiceError) as error:
                    duration = round(time.monotonic() - started, 3)
                    err_text = str(error) or str(getattr(error, "code", "worker_failed"))
                    self._emit_worker(
                        emit_worker_event,
                        "subagent.complete",
                        task_index=step_idx,
                        task_count=total_workers,
                        concurrency=max_parallel,
                        child_run_id=child_run_id,
                        agent_id=member_id,
                        subagent_id=display_name,
                        handoff_label=str(step["role"]),
                        goal=str(step["task"]),
                        status="error",
                        duration_seconds=duration,
                        summary=err_text[:4_000],
                    )
                    return (
                        {
                            "id": step_id,
                            "agent_id": member_id,
                            "agent_name": display_name,
                            "role": step["role"],
                            "needs": list(step["needs"]),
                            "status": "failed",
                            "error": str(getattr(error, "code", "worker_failed")),
                            "detail": err_text,
                            "duration_seconds": duration,
                        },
                        {
                            "task_index": step_idx,
                            "child_run_id": child_run_id,
                            "agent_id": member_id,
                            "subagent_id": display_name,
                            "handoff_label": str(step["role"]),
                            "goal": str(step["task"]),
                            "status": "error",
                            "error": err_text[:4_000],
                            "duration_seconds": duration,
                        },
                    )

        pending = {str(step["id"]): step for step in workflow}
        completed: dict[str, dict[str, Any]] = {}
        worker_by_id: dict[str, dict[str, Any]] = {}
        while pending:
            ready = [
                step for step in pending.values() if all(dep in completed for dep in step["needs"])
            ]
            if not ready:
                raise ServiceError("workflow contains a dependency cycle", code="workflow_cycle")
            batch = await asyncio.gather(*(run_step(step, completed) for step in ready))
            for step_result, worker_entry in batch:
                completed[step_result["id"]] = step_result
                worker_by_id[step_result["id"]] = worker_entry
                pending.pop(step_result["id"], None)

        ordered_steps = [completed[str(step["id"])] for step in workflow]
        ordered_workers = [worker_by_id[str(step["id"])] for step in workflow]

        failed_steps = [item for item in ordered_steps if item["status"] != "completed"]
        if failed_steps:
            failed_names = ", ".join(item["id"] for item in failed_steps)
            return {
                "team_id": str(team["id"]),
                "team_name": str(team["name"]),
                "status": "failed",
                "error": f"Stage(s) failed: {failed_names}",
                "final_output": "",
                "steps": ordered_steps,
                "workers": ordered_workers,
            }

        referenced_deps = {str(dep) for step in workflow for dep in step["needs"]}
        leaves = [item for item in ordered_steps if item["id"] not in referenced_deps]
        if len(leaves) == 1:
            final_output = str(leaves[0].get("summary") or "")
        elif synthesize_parallel_leaves and has_non_brain_synth:
            synth_idx = len(ordered_workers)
            synth_name = display_name_for(synth_candidate)
            synth_child_id = f"{parent_run_id}:team:{invocation_token}:synthesis"
            instruction = (
                str(synthesis_instruction or "").strip()
                or str(team.get("synthesis_instruction") or "").strip()
                or DEFAULT_TEAM_SYNTHESIS_PROMPT
            )
            synth_prompt = f"{instruction}\n\nUser request:\n{task}\n\n" + "\n\n".join(
                f"[{item['id']} · {item['role']}]\n{item.get('summary') or ''}"
                for item in ordered_steps
            )
            synth_req: dict[str, Any] = {"message": synth_prompt, "parent_run_id": parent_run_id}
            if team.get("synthesis_model"):
                synth_req["model"] = team["synthesis_model"]
            synth_skills = team.get("synthesis_skills")
            if synth_skills is None:
                synth_skills = self._enabled_skills(synth_candidate)
            if synth_skills:
                synth_req["skills"] = list(synth_skills)
            if team.get("synthesis_allowed_tools"):
                synth_req["toolsets"] = list(team["synthesis_allowed_tools"])

            started = time.monotonic()
            self._emit_worker(
                emit_worker_event,
                "subagent.start",
                task_index=synth_idx,
                task_count=synth_idx + 1,
                concurrency=max_parallel,
                child_run_id=synth_child_id,
                agent_id=synth_candidate,
                subagent_id=synth_name,
                handoff_label="synthesis",
                goal="Synthesize parallel team outputs",
            )
            try:
                synth_res = await self._chat_member(
                    synth_candidate,
                    synth_req,
                    admission=admission,
                )
                duration = round(time.monotonic() - started, 3)
                final_output = str(synth_res.get("response") or "").strip()
                synth_session_id = str(synth_res.get("conversation_id") or "").strip() or None
                self._emit_worker(
                    emit_worker_event,
                    "subagent.complete",
                    task_index=synth_idx,
                    task_count=synth_idx + 1,
                    concurrency=max_parallel,
                    child_run_id=synth_child_id,
                    agent_id=synth_candidate,
                    subagent_id=synth_name,
                    child_session_id=synth_session_id or "",
                    handoff_label="synthesis",
                    goal="Synthesize parallel team outputs",
                    status="completed",
                    duration_seconds=duration,
                    summary=final_output[:4_000],
                )
                ordered_workers.append(
                    {
                        "task_index": synth_idx,
                        "child_run_id": synth_child_id,
                        "agent_id": synth_candidate,
                        "subagent_id": synth_name,
                        "child_session_id": synth_session_id,
                        "handoff_label": "synthesis",
                        "goal": "Synthesize parallel team outputs",
                        "status": "completed",
                        "summary": final_output[:4_000],
                        "duration_seconds": duration,
                    }
                )
            except (*EXPECTED_ERRORS, ServiceError) as error:
                duration = round(time.monotonic() - started, 3)
                err_text = str(error) or "synthesis failed"
                self._emit_worker(
                    emit_worker_event,
                    "subagent.complete",
                    task_index=synth_idx,
                    task_count=synth_idx + 1,
                    concurrency=max_parallel,
                    child_run_id=synth_child_id,
                    agent_id=synth_candidate,
                    subagent_id=synth_name,
                    handoff_label="synthesis",
                    goal="Synthesize parallel team outputs",
                    status="error",
                    duration_seconds=duration,
                    summary=err_text[:4_000],
                )
                final_output = "\n\n".join(
                    f"[{item['id']} · {item['role']}]\n{item.get('summary') or ''}"
                    for item in leaves
                )
        else:
            final_output = "\n\n".join(
                f"[{item['id']} · {item['role']}]\n{item.get('summary') or ''}" for item in leaves
            )

        return {
            "team_id": str(team["id"]),
            "team_name": str(team["name"]),
            "status": "completed",
            "final_output": final_output,
            "steps": ordered_steps,
            "workers": ordered_workers,
        }

    async def call_team_member(
        self,
        team_id: str,
        member_agent_id: str,
        task: str,
        *,
        context: str | None = None,
        parent_run_id: str,
        emit_worker_event: Any = None,
        admission: Any = None,
    ) -> dict[str, Any]:
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()

        target_id = str(member_agent_id or "").strip()
        if target_id == BIG_BROTHER_AGENT_ID:
            raise ServiceError(
                "Brain (big-brother) cannot be called as a member inside a Team.",
                status=422,
                code="brain_not_allowed_in_team",
            )
        team = self._require_team(team_id)
        participant_ids = {
            aid for aid in enabled_team_agent_ids(team) if aid and aid != BIG_BROTHER_AGENT_ID
        }
        for step in team.get("workflow") or []:
            if isinstance(step, Mapping):
                aid = str(step.get("agent_id") or "").strip()
                if aid and aid != BIG_BROTHER_AGENT_ID:
                    participant_ids.add(aid)
        if target_id not in participant_ids:
            raise ServiceError(
                f"Agent '{target_id}' is not an enabled member of Team '{team['name']}'.",
                status=422,
                code="invalid_team_member",
            )

        await self._require_budgets({target_id})

        member_entry = next(
            (item for item in self._member_directory(team) if item["agent_id"] == target_id),
            None,
        )
        display_name = member_entry["display_name"] if member_entry else target_id
        role = member_entry["role"] if member_entry else "specialist"
        allowed_tools = list(member_entry["allowed_tools"]) if member_entry else []
        matching_step = next(
            (
                step
                for step in (team.get("workflow") or [])
                if isinstance(step, Mapping)
                and str(step.get("agent_id") or "").strip() == target_id
            ),
            None,
        )
        step_skills = (
            list(matching_step["skills"])
            if matching_step and matching_step.get("skills") is not None
            else self._enabled_skills(target_id)
        )

        request_parts = [
            f"Team: {team['name']}",
            f"Role: {role}",
            "Do not ask for clarification or write long-term memory. Return a focused, factual result.",
            f"Task:\n{task}",
        ]
        if context and context.strip():
            request_parts.append(f"Additional context:\n{context.strip()}")
        request: dict[str, Any] = {
            "message": "\n\n".join(request_parts),
            "parent_run_id": parent_run_id,
        }
        if matching_step and matching_step.get("model"):
            request["model"] = matching_step["model"]
        if allowed_tools:
            request["toolsets"] = allowed_tools
        if step_skills:
            request["skills"] = step_skills

        child_run_id = f"{parent_run_id}:member:{uuid.uuid4().hex[:8]}:{target_id}"
        started = time.monotonic()
        self._emit_worker(
            emit_worker_event,
            "subagent.start",
            task_index=0,
            task_count=1,
            concurrency=1,
            child_run_id=child_run_id,
            agent_id=target_id,
            subagent_id=display_name,
            handoff_label=role,
            goal=task,
        )
        try:
            res = await self._chat_member(target_id, request, admission=admission)
            duration = round(time.monotonic() - started, 3)
            summary = str(res.get("response") or "").strip()
            child_session_id = str(res.get("conversation_id") or "").strip() or None
            self._emit_worker(
                emit_worker_event,
                "subagent.complete",
                task_index=0,
                task_count=1,
                concurrency=1,
                child_run_id=child_run_id,
                agent_id=target_id,
                subagent_id=display_name,
                child_session_id=child_session_id or "",
                handoff_label=role,
                goal=task,
                status="completed",
                duration_seconds=duration,
                summary=summary[:4_000],
            )
            return {
                "team_id": str(team["id"]),
                "team_name": str(team["name"]),
                "agent_id": target_id,
                "agent_name": display_name,
                "role": role,
                "status": "completed",
                "child_session_id": child_session_id,
                "duration_seconds": duration,
                "summary": summary,
                "workers": [
                    {
                        "task_index": 0,
                        "child_run_id": child_run_id,
                        "agent_id": target_id,
                        "subagent_id": display_name,
                        "child_session_id": child_session_id,
                        "handoff_label": role,
                        "goal": task,
                        "status": "completed",
                        "summary": summary[:4_000],
                        "duration_seconds": duration,
                    }
                ],
            }
        except (*EXPECTED_ERRORS, ServiceError) as error:
            duration = round(time.monotonic() - started, 3)
            err_text = str(error) or str(getattr(error, "code", "worker_failed"))
            self._emit_worker(
                emit_worker_event,
                "subagent.complete",
                task_index=0,
                task_count=1,
                concurrency=1,
                child_run_id=child_run_id,
                agent_id=target_id,
                subagent_id=display_name,
                handoff_label=role,
                goal=task,
                status="error",
                duration_seconds=duration,
                summary=err_text[:4_000],
            )
            return {
                "team_id": str(team["id"]),
                "team_name": str(team["name"]),
                "agent_id": target_id,
                "agent_name": display_name,
                "role": role,
                "status": "failed",
                "error": err_text,
                "duration_seconds": duration,
                "workers": [
                    {
                        "task_index": 0,
                        "child_run_id": child_run_id,
                        "agent_id": target_id,
                        "subagent_id": display_name,
                        "handoff_label": role,
                        "goal": task,
                        "status": "error",
                        "error": err_text[:4_000],
                        "duration_seconds": duration,
                    }
                ],
            }

    def authority(self, agent: str, session: str, run_id: str, team_id: str) -> dict[str, Any]:
        run = self.repository.get_conversation_run(agent, session, run_id)
        if run["status"] not in {"queued", "running"} or (run.get("cancellation") or {}).get(
            "requested"
        ):
            raise ServiceError(
                "Chat run is no longer active",
                status=403,
                code="team_chat_run_inactive",
            )
        return self._require_team(team_id)

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        *,
        agent: str,
        session: str,
        run_id: str,
        team_id: str,
        tool_progress_callback: Any = None,
        admission: Any = None,
    ) -> dict[str, Any]:
        self.authority(agent, session, run_id, team_id)

        if name == "team_run_workflow":
            body = TeamRunWorkflow.model_validate(args)
            return await self.execute_team_workflow(
                team_id,
                body.task,
                parent_run_id=run_id,
                synthesis_instruction=body.synthesis_instruction,
                emit_worker_event=tool_progress_callback,
                admission=admission,
                tool_name="team_run_workflow",
                synthesize_parallel_leaves=False,
            )

        if name == "team_call_member":
            body = TeamCallMember.model_validate(args)
            return await self.call_team_member(
                team_id,
                body.agent_id,
                body.task,
                context=body.context,
                parent_run_id=run_id,
                emit_worker_event=tool_progress_callback,
                admission=admission,
            )

        raise ValueError(f"Unknown team chat operation: {name}")
