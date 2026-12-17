"""Team definition and synchronous run orchestration."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import Any

from ..defaults import BRAIN_AGENT_ID
from ..integrations import AgentAPIError
from ..integrations.llm_router_support import inherits_model
from ..repositories import StoreError
from .base import ServiceError, iso
from .constants import (
    DEFAULT_TEAM_COORDINATOR_PROMPT,
    DEFAULT_TEAM_SYNTHESIS_PROMPT,
    SAFE_TOOLSETS,
)


def _is_scoped_read_only_mcp_tool(tool: str) -> bool:
    from ..integrations.workflow_mcp_tools import (
        WORKFLOW_MCP_TOOLSET,
        is_read_only_catalog_tool,
    )

    cleaned = str(tool or "").strip()
    if not cleaned:
        return False
    if cleaned == WORKFLOW_MCP_TOOLSET:
        return True
    lower = cleaned.lower()
    if lower.startswith(
        ("xno_mcp__", "xno-data:", "xno_data:", "xno-financial-statements:", "vn-")
    ):
        return is_read_only_catalog_tool(cleaned)
    return False


def enabled_team_agent_ids(team: Mapping[str, Any]) -> list[str]:
    coordinator = team["orchestrator_id"]
    members = {row["agent_id"]: row.get("enabled", True) for row in team.get("members", [])}
    participants = dict.fromkeys(
        (coordinator, *members, team.get("synthesis_agent_id") or coordinator)
    )
    return [agent_id for agent_id in participants if members.get(agent_id, True)]


def resolve_team_lead(team: Mapping[str, Any]) -> str:
    """Resolve the lead specialist agent ID for a team without picking Brain if avoidable."""
    orchestrator_id = str(team.get("orchestrator_id") or "").strip()
    if orchestrator_id and orchestrator_id != BRAIN_AGENT_ID:
        return orchestrator_id
    synthesis_agent_id = str(team.get("synthesis_agent_id") or "").strip()
    if synthesis_agent_id and synthesis_agent_id != BRAIN_AGENT_ID:
        return synthesis_agent_id
    for step in reversed(list(team.get("workflow") or ())):
        if isinstance(step, Mapping):
            step_agent = str(step.get("agent_id") or "").strip()
            if step_agent and step_agent != BRAIN_AGENT_ID:
                return step_agent
    members = list(team.get("members") or ())
    for member in members:
        if isinstance(member, Mapping) and member.get("enabled", True):
            member_id = str(member.get("agent_id") or "").strip()
            if member_id and member_id != BRAIN_AGENT_ID:
                return member_id
    for member in members:
        if isinstance(member, Mapping):
            member_id = str(member.get("agent_id") or "").strip()
            if member_id and member_id != BRAIN_AGENT_ID:
                return member_id
    return orchestrator_id


def _default_team_description(team: Mapping[str, Any]) -> str:
    count = len(enabled_team_agent_ids(team))
    unit = "agent" if count == 1 else "agents"
    return f"A coordinated team of {count} {unit} for multi-stage work."


class TeamsServiceMixin:
    @staticmethod
    def _team_stage_model(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or len(value.strip()) > 200:
            raise ServiceError(
                "stage model must be at most 200 characters", code="validation_failed"
            )
        return None if inherits_model(value) else value.strip()

    @staticmethod
    def _team_with_description(team: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(team)
        if not str(result.get("description") or "").strip():
            result["description"] = _default_team_description(result)
        from .personal_resource_definitions import team_definition

        result["source_revision"] = team_definition(str(result["id"]), result)["source_revision"]
        return result

    def _team_agents_index(self) -> dict[str, Mapping[str, Any]]:
        list_agents = getattr(self, "list_agents", None)
        if not callable(list_agents):
            return {}
        try:
            return {
                str(item["id"]): item
                for item in list_agents()
                if isinstance(item, Mapping) and item.get("id")
            }
        except Exception:
            return {}

    @staticmethod
    def _bundled_agents_for_team(
        team: Mapping[str, Any], agents_by_id: Mapping[str, Mapping[str, Any]]
    ) -> list[dict[str, str]]:
        bundled: list[dict[str, str]] = []
        seen: set[str] = set()
        ids = enabled_team_agent_ids(team)
        has_specialist = any(agent_id and agent_id != BRAIN_AGENT_ID for agent_id in ids)
        for agent_id in ids:
            if not agent_id or agent_id in seen:
                continue
            if has_specialist and agent_id == BRAIN_AGENT_ID:
                continue
            seen.add(agent_id)
            meta = agents_by_id.get(agent_id) or {}
            title = (
                str(meta.get("display_name") or meta.get("title") or agent_id).strip() or agent_id
            )
            bundled.append({"id": agent_id, "title": title})
        return bundled

    def _team_dto(
        self,
        team: Mapping[str, Any],
        *,
        agents_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        result = self._team_with_description(team)
        resolved = agents_by_id if agents_by_id is not None else self._team_agents_index()
        result["bundled_agents"] = self._bundled_agents_for_team(result, resolved)
        return result

    def list_teams(
        self,
        *,
        folder_id: str | None = None,
        department_id: str | None = None,
    ) -> list[dict[str, Any]]:
        teams = self.repository.list_teams()
        if folder_id is not None:
            teams = [team for team in teams if team.get("folder_id") == folder_id]
        if department_id is not None:
            teams = [team for team in teams if team.get("department_id") == department_id]
        agents_by_id = self._team_agents_index()
        return [self._team_dto(team, agents_by_id=agents_by_id) for team in teams]

    def get_team(self, team_id: str) -> dict[str, Any]:
        return self._team_dto(self.repository.get_team(team_id))

    def _get_team_with_room_revision(self, team_id: str) -> tuple[dict[str, Any], int]:
        team, revision = self.repository.get_team_with_room_revision(team_id)
        return self._team_dto(team), revision

    def create_team(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._put_team(uuid.uuid4().hex, body, created_at=iso())

    def update_team(self, team_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        current = self.repository.get_team(team_id)
        payload = dict(body)
        if "description" not in payload:
            payload["description"] = current.get("description")
        return self._put_team(team_id, payload, created_at=current["created_at"], previous=current)

    def delete_team(self, team_id: str) -> dict[str, Any]:
        if not self.repository.delete_team(team_id):
            raise ServiceError("team not found", status=404, code="not_found")
        self.repository.delete_team_runs(team_id)
        return {"deleted": True}

    def _build_team_workflow(
        self, team: Mapping[str, Any], body: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Build and validate the executable workflow for a team run.

        Shared by the legacy sync ``run_team`` and the async ``TeamRunService`` so
        both paths schedule one identical DAG. Raises the same synchronous 400s as
        before on invalid workflows.
        """
        task = str(body.get("task") or "").strip()
        if any(m.get("external_agent") for m in team.get("members", [])) and not getattr(
            self, "distributed_workers", False
        ):
            raise ServiceError(
                "delegated team requires Control admission",
                status=409,
                code="managed_execution_required",
            )
        raw_workflow = body.get("workflow") or team.get("workflow") or []
        if not task and not raw_workflow:
            raise ServiceError("task or workflow is required")
        members = [item for item in team["members"] if item.get("enabled", True)]
        configured = {
            str(item["agent_id"]): {
                "agent_id": str(item["agent_id"]),
                "role": str(item["role"]),
                "allowed_tools": [
                    tool
                    for tool in item.get("allowed_tools", [])
                    if tool in SAFE_TOOLSETS or _is_scoped_read_only_mcp_tool(str(tool))
                ],
            }
            for item in members
        }
        # Organization work steps require explicit enabled membership.
        if not getattr(self, "organization_id", None):
            configured.setdefault(
                str(team["orchestrator_id"]),
                {
                    "agent_id": str(team["orchestrator_id"]),
                    "role": "coordinator",
                    "allowed_tools": ["todo"],
                },
            )
        if raw_workflow:
            workflow = self._team_workflow(raw_workflow, configured, members, task)
        else:
            if not members:
                raise ServiceError(
                    "team has no enabled workers", status=409, code="team_has_no_workers"
                )
            workflow = [
                {
                    "id": f"worker-{index + 1}",
                    "task": task,
                    "needs": [],
                    "skills": self._enabled_team_skills(str(member["agent_id"])),
                    **configured[str(member["agent_id"])],
                }
                for index, member in enumerate(members)
            ]
        self._validate_team_workflow(workflow)
        return workflow

    async def run_team(
        self, team_id: str, body: Mapping[str, Any], *, trusted_context: Any = None
    ) -> dict[str, Any]:
        """Legacy synchronous run: execute the DAG inline via the shared engine and
        return the historical response dict. Sync runs also persist a run record."""
        record = await self.team_runs.run_sync(team_id, body, trusted_context=trusted_context)
        results = [self._legacy_step_result(step) for step in record["steps"]]
        return {
            "team_id": team_id,
            "member_results": results,
            "workflow_results": results,
            "orchestrator_summary": record["orchestrator_summary"],
            "started_at": record["started_at"],
            "completed_at": record["ended_at"],
        }

    async def test_run_team(
        self, team_id: str, body: Mapping[str, Any], *, trusted_context: Any = None
    ) -> dict[str, Any]:
        """Run an ephemeral team verification test and return signed citations."""
        return await self.team_runs.test_run(team_id, body, trusted_context=trusted_context)

    @staticmethod
    def _legacy_step_result(step: Mapping[str, Any]) -> dict[str, Any]:
        base = {
            "id": step["id"],
            "agent_id": step["agent_id"],
            "role": step["role"],
            "needs": list(step["needs"]),
            "status": step["status"],
        }
        if step["status"] == "failed":
            base["error"] = step["error"]
        else:
            base["summary"] = step["summary"]
        return base

    def _team_workflow(
        self,
        raw_workflow: Any,
        configured: Mapping[str, Mapping[str, Any]],
        members: list[Mapping[str, Any]],
        parent_task: str,
    ) -> list[dict[str, Any]]:
        if not isinstance(raw_workflow, list) or not raw_workflow or len(raw_workflow) > 64:
            raise ServiceError(
                "workflow must contain between 1 and 64 steps", code="invalid_workflow"
            )
        workers = [str(item["agent_id"]) for item in members]
        external_ids = {str(item["agent_id"]) for item in members if item.get("external_agent")}
        workflow: list[dict[str, Any]] = []
        for index, raw in enumerate(raw_workflow):
            if not isinstance(raw, Mapping):
                raise ServiceError("workflow steps must be objects", code="invalid_workflow")
            step_id = str(raw.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", step_id):
                raise ServiceError("workflow step id is invalid", code="invalid_workflow")
            step_task = str(raw.get("task") or raw.get("goal") or parent_task).strip()
            if not step_task:
                raise ServiceError("workflow step task is required", code="invalid_workflow")
            requested_agent = str(raw.get("agent_id") or "").strip()
            requested_role = str(raw.get("role") or "").strip()
            if not requested_agent and requested_role:
                requested_agent = next(
                    (
                        agent_id
                        for agent_id, item in configured.items()
                        if item["role"] == requested_role
                    ),
                    "",
                )
            if not requested_agent:
                if not workers:
                    raise ServiceError(
                        "workflow has no available worker", status=409, code="team_has_no_workers"
                    )
                requested_agent = workers[index % len(workers)]
            assignment = configured.get(requested_agent)
            if assignment is None:
                raise ServiceError(
                    "workflow references an agent outside the team", code="invalid_workflow_agent"
                )
            allowed = list(assignment["allowed_tools"])
            requested_tools = raw.get("allowed_tools")
            if requested_tools is not None:
                if not isinstance(requested_tools, list):
                    raise ServiceError("allowed_tools must be a list", code="invalid_workflow")
                safe_non_mcp: list[str] = []
                scoped_mcp: list[str] = []
                for tool_item in requested_tools:
                    tool_str = str(tool_item).strip()
                    if not tool_str:
                        continue
                    if _is_scoped_read_only_mcp_tool(tool_str):
                        scoped_mcp.append(tool_str)
                    elif tool_str in SAFE_TOOLSETS:
                        safe_non_mcp.append(tool_str)
                    else:
                        raise ServiceError(
                            "workflow step contains a privileged toolset",
                            code="invalid_workflow_tools",
                        )
                if allowed and any(tool not in allowed for tool in safe_non_mcp):
                    raise ServiceError(
                        "workflow step exceeds its assigned tool policy",
                        code="invalid_workflow_tools",
                    )
                allowed = sorted({*safe_non_mcp, *scoped_mcp})
            needs = raw.get("needs") or []
            if not isinstance(needs, list):
                raise ServiceError("workflow needs must be a list", code="invalid_workflow")
            raw_timeout = raw.get("timeout_seconds")
            timeout_seconds: int | None = None
            if raw_timeout is not None:
                try:
                    timeout_seconds = int(raw_timeout)
                except (TypeError, ValueError) as error:
                    raise ServiceError(
                        "timeout_seconds must be an integer", code="invalid_workflow"
                    ) from error
                if timeout_seconds < 1 or timeout_seconds > 1800:
                    raise ServiceError(
                        "timeout_seconds must be between 1 and 1800", code="invalid_workflow"
                    )
            raw_branch_key = str(raw.get("branch_key") or "").strip()[:64] or None
            workflow.append(
                {
                    "id": step_id,
                    "task": step_task,
                    "model": self._team_stage_model(raw.get("model")),
                    "agent_id": requested_agent,
                    "role": requested_role or str(assignment["role"]),
                    "allowed_tools": allowed,
                    "skills": (
                        (
                            []
                            if requested_agent in external_ids
                            else self._enabled_team_skills(requested_agent)
                        )
                        if raw.get("skills") is None
                        else self._team_step_skills(raw.get("skills"))
                    ),
                    "needs": [str(item).strip() for item in needs if str(item).strip()],
                    "timeout_seconds": timeout_seconds,
                    "branch_key": raw_branch_key,
                }
            )
        return workflow

    @staticmethod
    def _validate_team_workflow(workflow: list[Mapping[str, Any]]) -> None:
        ids = [str(step["id"]) for step in workflow]
        if len(set(ids)) != len(ids):
            raise ServiceError("workflow step ids must be unique", code="invalid_workflow")
        known = set(ids)
        remaining = set(ids)
        completed: set[str] = set()
        by_id = {str(step["id"]): step for step in workflow}
        for step in workflow:
            needs = list(step.get("needs") or [])
            if len(set(needs)) != len(needs) or str(step["id"]) in needs:
                raise ServiceError("workflow dependencies are invalid", code="invalid_workflow")
            if any(need not in known for need in needs):
                raise ServiceError(
                    "workflow dependency does not exist", code="invalid_workflow_dependency"
                )
        while remaining:
            ready = {
                step_id
                for step_id in remaining
                if all(need in completed for need in by_id[step_id].get("needs", []))
            }
            if not ready:
                raise ServiceError("workflow contains a dependency cycle", code="workflow_cycle")
            completed.update(ready)
            remaining.difference_update(ready)

    def _put_team(
        self,
        team_id: str,
        body: Mapping[str, Any],
        *,
        created_at: str,
        allow_external: bool = False,
        previous: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        orchestrator = str(body.get("orchestrator_id") or "").strip()
        if not name or not orchestrator:
            raise ServiceError("name and orchestrator_id are required")
        self.agents.describe_agent(orchestrator, include_memory=False)
        synthesis_agent = str(body.get("synthesis_agent_id") or orchestrator).strip()
        self.agents.describe_agent(synthesis_agent, include_memory=False)
        seen: set[str] = set()
        members = []
        for raw in body.get("members") or []:
            agent_id = str(raw.get("agent_id") or "").strip()
            role = str(raw.get("role") or "").strip()
            if not agent_id or not role or agent_id in seen:
                raise ServiceError("team members require unique agent_id and role")
            external = raw.get("external_agent")
            if external:
                if not allow_external:
                    raise ServiceError(
                        "external references require Control validation",
                        status=403,
                        code="managed_definition_required",
                    )
                if agent_id in {orchestrator, synthesis_agent}:
                    raise ServiceError("external alias shadows local coordinator")
                from ..models.personal_resource_definitions import ExternalAgentReference

                external = ExternalAgentReference.model_validate(external).model_dump()
            else:
                self.agents.describe_agent(agent_id, include_memory=False)
            seen.add(agent_id)
            raw_tools = raw.get("allowed_tools")
            tools = sorted(set(raw_tools if raw_tools is not None else []))
            if any(tool not in SAFE_TOOLSETS for tool in tools):
                raise ServiceError("team member contains a privileged toolset")
            members.append(
                {
                    "agent_id": agent_id,
                    "role": role,
                    "allowed_tools": tools,
                    "enabled": bool(raw.get("enabled", True)),
                }
            )
            if external:
                members[-1]["external_agent"] = external
        disabled = {row["agent_id"] for row in members if not row["enabled"]}
        if disabled:
            previous = previous or {}
            previous_lead = previous.get("orchestrator_id")
            previous_synthesis = previous.get("synthesis_agent_id") or previous_lead
            previously_disabled = {
                row["agent_id"]
                for row in previous.get("members", [])
                if not row.get("enabled", True)
            }
            # A legacy conflicting row can still be saved with its existing role.
            if any(
                agent_id in disabled
                and (agent_id != existing or agent_id not in previously_disabled)
                for agent_id, existing in (
                    (orchestrator, previous_lead),
                    (synthesis_agent, previous_synthesis),
                )
            ):
                raise ServiceError("Team roles require enabled agents", code="invalid_team_role")
        configured = {
            str(item["agent_id"]): {
                "agent_id": str(item["agent_id"]),
                "role": str(item["role"]),
                "allowed_tools": list(item["allowed_tools"]),
            }
            for item in members
        }
        configured.setdefault(
            orchestrator,
            {
                "agent_id": orchestrator,
                "role": "coordinator",
                "allowed_tools": ["todo"],
            },
        )
        workflow = []
        if body.get("workflow"):
            workflow = self._team_workflow(body["workflow"], configured, members, "")
            self._validate_team_workflow(workflow)
        team = {
            "id": team_id,
            "user_id": "local",
            "name": name,
            "description": str(body.get("description") or "").strip(),
            "orchestrator_id": orchestrator,
            "coordinator_model": self._team_stage_model(body.get("coordinator_model")),
            "synthesis_model": self._team_stage_model(body.get("synthesis_model")),
            "coordinator_prompt": (
                str(body.get("coordinator_prompt") or "").strip() or DEFAULT_TEAM_COORDINATOR_PROMPT
            ),
            "coordinator_allowed_tools": self._team_toolsets(body.get("coordinator_allowed_tools")),
            "coordinator_skills": (
                self._enabled_team_skills(orchestrator)
                if body.get("coordinator_skills") is None
                else self._team_step_skills(body.get("coordinator_skills"))
            ),
            "synthesis_agent_id": synthesis_agent,
            "synthesis_allowed_tools": self._team_toolsets(body.get("synthesis_allowed_tools")),
            "synthesis_skills": (
                self._enabled_team_skills(synthesis_agent)
                if body.get("synthesis_skills") is None
                else self._team_step_skills(body.get("synthesis_skills"))
            ),
            "members": members,
            "workflow": workflow,
            "shared_workspace": bool(body.get("shared_workspace", False)),
            "communication_level": max(0, min(3, int(body.get("communication_level", 1)))),
            "synthesis_instruction": (
                str(body.get("synthesis_instruction") or "").strip()
                or DEFAULT_TEAM_SYNTHESIS_PROMPT
            ),
            "max_parallel": max(1, int(body.get("max_parallel") or 1)),
            "max_depth": max(1, int(body.get("max_depth") or 1)),
            "enabled": bool(body.get("enabled", True)),
            "created_at": created_at,
            "updated_at": iso(),
        }
        if body.get("result_review") is not None:
            policy = str(body.get("result_review") or "").strip().casefold()
            if policy not in {"required", "inherit"}:
                raise ServiceError(
                    "result_review must be 'required' or 'inherit'",
                    code="invalid_workflow",
                )
            team["result_review"] = policy
        if not team["description"]:
            team["description"] = _default_team_description(team)
        raw_folder_id = (
            body["folder_id"] if "folder_id" in body else (previous or {}).get("folder_id")
        )
        raw_department_id = (
            body["department_id"]
            if "department_id" in body
            else (previous or {}).get("department_id")
        )
        folder_id = str(raw_folder_id).strip() or None if raw_folder_id is not None else None
        department_id = (
            str(raw_department_id).strip() or None if raw_department_id is not None else None
        )
        if folder_id is not None:
            team["folder_id"] = folder_id
        if department_id is not None:
            team["department_id"] = department_id
        return self._team_dto(self.repository.put_team(team, track_room_revision=True))

    @staticmethod
    def _team_step_skills(value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ServiceError("skills must be a list", code="invalid_workflow")
        skills = sorted({str(item).strip() for item in value if str(item).strip()})
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", skill) for skill in skills):
            raise ServiceError("workflow skill id is invalid", code="invalid_workflow")
        return skills

    def _enabled_team_skills(self, agent_id: str) -> list[str]:
        try:
            skills = self.agents.list_skills(agent_id).get("skills", [])
        except (AgentAPIError, StoreError):
            return []
        return sorted(
            {
                str(item.get("skill_id") or "").strip()
                for item in skills
                if item.get("enabled", True) and str(item.get("skill_id") or "").strip()
            }
        )

    @staticmethod
    def _team_toolsets(value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ServiceError("allowed tools must be a list", code="invalid_workflow")
        tools = sorted({str(item).strip() for item in value if str(item).strip()})
        if any(tool not in SAFE_TOOLSETS for tool in tools):
            raise ServiceError(
                "team role contains a privileged toolset", code="invalid_workflow_tools"
            )
        return tools
