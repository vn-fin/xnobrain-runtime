"""Brain workspace service for editing active agents and managing tasks/folders."""

from __future__ import annotations

import base64
from dataclasses import replace
from typing import Any

from ..defaults import BIG_BROTHER_AGENT_ID
from ..integrations import AgentAPIError, LLMRouterAPIError
from ..models.brain_workspace import (
    BrainAgentInspect,
    BrainAgentUpdate,
    BrainTaskDelete,
    BrainTaskFolderDelete,
    BrainTaskFolderSave,
    BrainTaskList,
    BrainTaskRun,
    BrainTaskSave,
)
from ..repositories.base import StoreError
from .base import ServiceError
from .constants import SAFE_TOOLSETS
from .conversation_authority import require_run
from .teams import resolve_team_lead


class BrainWorkspaceService:
    """Authorized Brain operations for active agents, tasks (teams), and task folders."""

    def __init__(self, platform: Any) -> None:
        self.platform = platform
        self.repository = platform.repository

    def authority(self, agent: str, session: str, run_id: str, trusted: Any) -> Any:
        if agent != BIG_BROTHER_AGENT_ID:
            raise ServiceError(
                "Brain workspace tools are available to Brain only",
                status=403,
                code="brain_workspace_authority_required",
            )
        run = self.repository.get_conversation_run(agent, session, run_id)
        context = require_run(self.repository, agent, session, run, trusted)
        if run["status"] not in {"queued", "running"} or (run.get("cancellation") or {}).get(
            "requested"
        ):
            raise ServiceError(
                "Chat run is no longer active",
                status=403,
                code="brain_workspace_run_inactive",
            )
        ownership = self.platform._public_context(context)
        return replace(trusted, ownership_context=ownership)

    async def _optional_model_catalog(self) -> dict[str, Any] | None:
        try:
            return await self.platform.router.list_models()
        except LLMRouterAPIError:
            return None

    async def _require_model_available(self, model: str) -> None:
        if model == "auto":
            return
        try:
            catalog = await self.platform.router.list_models()
        except LLMRouterAPIError as error:
            raise ServiceError(
                "Model catalog is unavailable. Retry inspection before changing the model.",
                status=503,
                code="brain_workspace_model_catalog_unavailable",
            ) from error
        if not any(item.get("id") == model for item in catalog.get("data", [])):
            raise ServiceError(
                "Model is unavailable. Call brain_agent_inspect to see available model IDs, or use 'auto'.",
                status=422,
                code="brain_workspace_model_unavailable",
            )

    def _read_agents_md(self, agent_id: str) -> str:
        try:
            result = self.platform.read_workspace(agent_id, {"path": "AGENTS.md"})
        except (AgentAPIError, StoreError, ServiceError):
            return ""
        encoded = result.get("content_base64")
        if isinstance(encoded, str) and encoded:
            try:
                return base64.b64decode(encoded).decode("utf-8", errors="replace")
            except Exception:
                return ""
        return str(result.get("content") or "")

    def _safe_list_folders(self, verified: Any) -> list[dict[str, Any]]:
        try:
            return list(self.platform.task_folders.list_folders(verified).get("folders") or [])
        except ServiceError:
            return []

    def _require_dispatch(self) -> None:
        updates = getattr(self.platform, "runtime_updates", None)
        if updates is not None:
            updates.require_dispatch()

    @staticmethod
    def _reject_brain_in_team_inputs(body: BrainTaskSave, provided: set[str]) -> None:
        if any(member.agent_id.strip() == BIG_BROTHER_AGENT_ID for member in (body.members or [])):
            raise ServiceError(
                "Brain (big-brother) cannot be a member of a Task/Team. Only specialist agents belong inside a Team; Brain works with teams using brain_task_run.",
                status=422,
                code="brain_not_allowed_in_team",
            )
        if any(
            (step.agent_id or "").strip() == BIG_BROTHER_AGENT_ID for step in (body.workflow or [])
        ):
            raise ServiceError(
                "Workflow steps inside a Task/Team cannot use Brain (big-brother). Assign specialist agents only.",
                status=422,
                code="brain_not_allowed_in_team",
            )
        if (
            "orchestrator_id" in provided
            and (body.orchestrator_id or "").strip() == BIG_BROTHER_AGENT_ID
        ) or (
            "synthesis_agent_id" in provided
            and (body.synthesis_agent_id or "").strip() == BIG_BROTHER_AGENT_ID
        ):
            raise ServiceError(
                "Teams cannot use Brain (big-brother) as orchestrator_id or synthesis_agent_id. Select a specialist agent or omit orchestrator_id to pick one automatically.",
                status=422,
                code="brain_not_allowed_in_team",
            )

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        *,
        agent: str,
        session: str,
        run_id: str,
        trusted: Any,
        tool_progress_callback: Any = None,
        admission: Any = None,
    ) -> dict[str, Any]:
        def guard() -> Any:
            return self.authority(agent, session, run_id, trusted)

        verified = guard()

        if name == "brain_agent_inspect":
            body = BrainAgentInspect.model_validate(args)
            if body.agent_id:
                detail = self.platform.get_agent(body.agent_id)
                return {
                    "agent": {
                        **detail,
                        "agents_instructions": self._read_agents_md(body.agent_id),
                    }
                }
            catalog = await self._optional_model_catalog()
            guard()
            agents = [
                {
                    "id": item.get("id"),
                    "display_name": item.get("display_name") or item.get("title") or item.get("id"),
                    "description": item.get("description") or "",
                    "model": item.get("model") or (item.get("config") or {}).get("model") or "",
                    "provider": item.get("provider")
                    or (item.get("config") or {}).get("provider")
                    or "",
                    "reasoning_effort": item.get("reasoning_effort")
                    or (item.get("config") or {}).get("reasoning_effort")
                    or "",
                    "status": item.get("status") or "",
                }
                for item in self.platform.list_agents()
            ]
            return {"agents": agents, "model_catalog": catalog}

        if name == "brain_agent_update":
            body = BrainAgentUpdate.model_validate(args)
            self._require_dispatch()
            self.platform.get_agent(body.agent_id)
            if body.model is not None:
                await self._require_model_available(body.model.strip())
                guard()
            updated_fields: list[str] = []
            meta_patch: dict[str, Any] = {}
            if body.display_name is not None:
                meta_patch["display_name"] = body.display_name.strip()
                updated_fields.append("display_name")
            if body.description is not None:
                meta_patch["description"] = body.description.strip()
                updated_fields.append("description")
            if meta_patch:
                self.platform.update_agent_metadata(body.agent_id, meta_patch)

            config_patch: dict[str, Any] = {}
            if body.model is not None:
                config_patch["model"] = body.model.strip()
                updated_fields.append("model")
            if body.provider is not None:
                config_patch["provider"] = body.provider.strip()
                updated_fields.append("provider")
            if body.reasoning_effort is not None:
                config_patch["reasoning_effort"] = body.reasoning_effort
                updated_fields.append("reasoning_effort")
            if body.soul is not None:
                config_patch["soul"] = body.soul
                updated_fields.append("soul")
            if config_patch:
                self.platform.update_agent_config(body.agent_id, config_patch)

            if body.agents_instructions is not None:
                self.platform.write_workspace(
                    body.agent_id,
                    {"path": "AGENTS.md", "content": body.agents_instructions},
                )
                updated_fields.append("agents_instructions")

            if body.enable_skills:
                for skill_id in body.enable_skills:
                    cleaned = skill_id.strip()
                    if cleaned:
                        self.platform.set_skill_enabled(body.agent_id, cleaned, {"enabled": True})
                updated_fields.append("enable_skills")

            if body.disable_skills:
                for skill_id in body.disable_skills:
                    cleaned = skill_id.strip()
                    if cleaned:
                        self.platform.set_skill_enabled(body.agent_id, cleaned, {"enabled": False})
                updated_fields.append("disable_skills")

            detail = self.platform.get_agent(body.agent_id)
            return {
                "agent": {
                    **detail,
                    "agents_instructions": self._read_agents_md(body.agent_id),
                },
                "updated_fields": updated_fields,
            }

        if name == "brain_task_list":
            body = BrainTaskList.model_validate(args)
            tasks = self.platform.list_teams(
                folder_id=body.folder_id,
                department_id=body.department_id,
            )
            folders = self._safe_list_folders(verified)
            agents = [
                {
                    "id": item.get("id"),
                    "display_name": item.get("display_name") or item.get("title") or item.get("id"),
                    "description": item.get("description") or "",
                    "model": item.get("model") or (item.get("config") or {}).get("model") or "",
                }
                for item in self.platform.list_agents()
            ]
            return {
                "tasks": tasks,
                "folders": folders,
                "agents": agents,
                "safe_toolsets": sorted(SAFE_TOOLSETS),
            }

        if name == "brain_task_save":
            body = BrainTaskSave.model_validate(args)
            self._require_dispatch()
            provided = body.model_fields_set
            self._reject_brain_in_team_inputs(body, provided)
            known_folders = {str(item["id"]) for item in self._safe_list_folders(verified)}
            if body.task_id is None:
                folder_id = (body.folder_id or "").strip()
                if not folder_id:
                    raise ServiceError(
                        "A Task folder is required before creating a Task. Call brain_task_folder_save first, then pass its folder_id.",
                        status=422,
                        code="task_folder_required",
                    )
                if folder_id not in known_folders:
                    raise ServiceError(
                        f"Task folder '{folder_id}' was not found. Call brain_task_list or brain_task_folder_save first.",
                        status=404,
                        code="task_folder_not_found",
                    )
            elif "folder_id" in provided:
                folder_id = (body.folder_id or "").strip()
                if not folder_id:
                    raise ServiceError(
                        "Every Task must belong to a Task folder; folder_id cannot be cleared.",
                        status=422,
                        code="task_folder_required",
                    )
                if folder_id not in known_folders:
                    raise ServiceError(
                        f"Task folder '{folder_id}' was not found. Call brain_task_list or brain_task_folder_save first.",
                        status=404,
                        code="task_folder_not_found",
                    )

            if body.task_id is None:
                member_dicts = [member.model_dump(mode="json") for member in (body.members or [])]
                workflow_dicts = [
                    step.model_dump(mode="json", exclude_none=True)
                    for step in (body.workflow or [])
                ]
                lead_id = resolve_team_lead(
                    {
                        "orchestrator_id": (body.orchestrator_id or "").strip(),
                        "synthesis_agent_id": (body.synthesis_agent_id or "").strip(),
                        "members": member_dicts,
                        "workflow": workflow_dicts,
                    }
                )
                if not lead_id or lead_id == BIG_BROTHER_AGENT_ID:
                    raise ServiceError(
                        "Create at least one specialist agent first. Teams cannot include or consist only of Brain (big-brother).",
                        status=422,
                        code="team_requires_specialist_member",
                    )
                payload: dict[str, Any] = {
                    "name": (body.name or "").strip(),
                    "orchestrator_id": lead_id,
                    "members": member_dicts,
                }
                if body.description is not None:
                    payload["description"] = body.description
                if body.synthesis_agent_id is not None:
                    payload["synthesis_agent_id"] = body.synthesis_agent_id.strip()
                if body.coordinator_prompt is not None:
                    payload["coordinator_prompt"] = body.coordinator_prompt
                if body.synthesis_instruction is not None:
                    payload["synthesis_instruction"] = body.synthesis_instruction
                if body.workflow is not None:
                    payload["workflow"] = workflow_dicts
                if body.folder_id:
                    payload["folder_id"] = body.folder_id.strip()
                if body.department_id:
                    payload["department_id"] = body.department_id.strip()
                if body.shared_workspace is not None:
                    payload["shared_workspace"] = body.shared_workspace
                if body.communication_level is not None:
                    payload["communication_level"] = body.communication_level
                if body.max_parallel is not None:
                    payload["max_parallel"] = body.max_parallel
                if body.max_depth is not None:
                    payload["max_depth"] = body.max_depth
                if body.enabled is not None:
                    payload["enabled"] = body.enabled
                created = self.platform.create_team(payload)
                return {"task": created, "created": True}

            existing = self.repository.get_team(body.task_id)
            merged: dict[str, Any] = dict(existing)
            if "name" in provided and body.name is not None:
                merged["name"] = body.name.strip()
            if "description" in provided:
                merged["description"] = body.description or ""
            if "orchestrator_id" in provided and body.orchestrator_id is not None:
                merged["orchestrator_id"] = body.orchestrator_id.strip()
            if "synthesis_agent_id" in provided and body.synthesis_agent_id is not None:
                merged["synthesis_agent_id"] = body.synthesis_agent_id.strip()
            if "coordinator_prompt" in provided and body.coordinator_prompt is not None:
                merged["coordinator_prompt"] = body.coordinator_prompt
            if "synthesis_instruction" in provided and body.synthesis_instruction is not None:
                merged["synthesis_instruction"] = body.synthesis_instruction
            if "members" in provided and body.members is not None:
                merged["members"] = [member.model_dump(mode="json") for member in body.members]
            if "workflow" in provided and body.workflow is not None:
                merged["workflow"] = [
                    step.model_dump(mode="json", exclude_none=True) for step in body.workflow
                ]
            if "folder_id" in provided:
                merged["folder_id"] = (body.folder_id or "").strip() or None
            if "department_id" in provided:
                merged["department_id"] = (body.department_id or "").strip() or None
            if "shared_workspace" in provided and body.shared_workspace is not None:
                merged["shared_workspace"] = body.shared_workspace
            if "communication_level" in provided and body.communication_level is not None:
                merged["communication_level"] = body.communication_level
            if "max_parallel" in provided and body.max_parallel is not None:
                merged["max_parallel"] = body.max_parallel
            if "max_depth" in provided and body.max_depth is not None:
                merged["max_depth"] = body.max_depth
            if "enabled" in provided and body.enabled is not None:
                merged["enabled"] = body.enabled
            non_brain_members = [
                member
                for member in (merged.get("members") or [])
                if str((member or {}).get("agent_id") or "").strip() != BIG_BROTHER_AGENT_ID
            ]
            if non_brain_members:
                merged["members"] = non_brain_members
            resolved_lead = resolve_team_lead(merged)
            if resolved_lead and resolved_lead != BIG_BROTHER_AGENT_ID:
                if merged.get("orchestrator_id") == BIG_BROTHER_AGENT_ID:
                    merged["orchestrator_id"] = resolved_lead
                if merged.get("synthesis_agent_id") == BIG_BROTHER_AGENT_ID:
                    merged["synthesis_agent_id"] = resolved_lead
            updated = self.platform.update_team(body.task_id, merged)
            return {"task": updated, "created": False}

        if name == "brain_task_run":
            body = BrainTaskRun.model_validate(args)
            self._require_dispatch()
            return await self.platform.team_chat.execute_team_workflow(
                body.task_id,
                body.prompt,
                parent_run_id=run_id,
                synthesis_instruction=body.synthesis_instruction,
                emit_worker_event=tool_progress_callback,
                admission=admission,
                tool_name="brain_task_run",
                synthesize_parallel_leaves=True,
            )

        if name == "brain_task_delete":
            body = BrainTaskDelete.model_validate(args)
            self._require_dispatch()
            result = self.platform.delete_team(body.task_id)
            return {"deleted": bool(result.get("deleted")), "task_id": body.task_id}

        if name == "brain_task_folder_save":
            body = BrainTaskFolderSave.model_validate(args)
            if body.folder_id is None:
                folder_payload: dict[str, Any] = {"name": (body.name or "").strip()}
                if body.sort_order is not None:
                    folder_payload["sort_order"] = body.sort_order
                created = self.platform.task_folders.create_folder(verified, folder_payload)
                return {**created, "created": True}
            patch_payload: dict[str, Any] = {}
            if body.name is not None:
                patch_payload["name"] = body.name.strip()
            if body.sort_order is not None:
                patch_payload["sort_order"] = body.sort_order
            updated = self.platform.task_folders.update_folder(
                verified, body.folder_id, patch_payload
            )
            return {**updated, "created": False}

        if name == "brain_task_folder_delete":
            body = BrainTaskFolderDelete.model_validate(args)
            return self.platform.task_folders.delete_folder(verified, body.folder_id)

        raise ValueError(f"Unknown Brain workspace operation: {name}")
