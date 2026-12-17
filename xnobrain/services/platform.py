"""Composition root for the XNObrain backend service groups."""

from __future__ import annotations

from typing import Any

import yaml

from ..defaults import (
    BRAIN_MODEL_DEFAULT_MARKER,
    DEFAULT_PROFILE_MODEL,
    pin_api_server_disabled,
)
from ..integrations import (
    AgentManager,
    GlobalConfigManager,
    LLMRouterClient,
)
from ..repositories import FileRepository
from .agent_api import AgentAPIService
from .agent_blueprints import AgentBlueprintsServiceMixin
from .agent_projects import AgentProjectsService
from .agents import AgentsServiceMixin
from .analytics import AnalyticsService
from .automation import AutomationServiceMixin
from .blends import BlendService
from .channels import ChannelsService
from .checkpoints import CheckpointService, CheckpointsServiceMixin
from .conversation_runs import ConversationRunService
from .conversations import ConversationsServiceMixin
from .cron import CronService
from .custom_page import CustomPageService
from .helpers import MemoryCache
from .hosted import HostedRuntimeService
from .kanban import KanbanService
from .marketplace import MarketplaceService
from .mcp import MCPService
from .organization_artifacts import OrganizationArtifactsServiceMixin
from .organization_connector import OrganizationConnector
from .portability import PortabilityService, PortabilityServiceMixin
from .project_documents import ProjectDocumentAccessService
from .providers import ProvidersServiceMixin
from .runtime_rebalances import RuntimeRebalanceService
from .runtime_updates import RuntimeUpdateService
from .sandboxes import SandboxesServiceMixin
from .skill_doctor import SkillDoctorService
from .skill_exports import SkillExportService
from .skill_optimizations import SkillOptimizationService
from .task_folders import TaskFoldersService
from .team_chat import TeamChatService
from .team_room_workspace import TeamRoomWorkspaceService
from .team_rooms import TeamRoomService
from .team_runs import TeamRunService
from .teams import TeamsServiceMixin
from .time_control import TimeControlService
from .workspace_preview import WorkspacePreviewService
from .workspace_upload import WorkspaceUploadService
from .workspaces import WorkspacesServiceMixin


class PlatformService(
    AgentBlueprintsServiceMixin,
    AgentsServiceMixin,
    AutomationServiceMixin,
    ConversationsServiceMixin,
    CheckpointsServiceMixin,
    PortabilityServiceMixin,
    ProvidersServiceMixin,
    SandboxesServiceMixin,
    TeamsServiceMixin,
    WorkspacesServiceMixin,
    OrganizationArtifactsServiceMixin,
):
    """Compose feature services behind the stable application service facade."""

    def __init__(
        self,
        repository: FileRepository,
        agents: AgentManager,
        config: GlobalConfigManager,
        router: LLMRouterClient,
        runtime,
    ):
        self.repository = repository
        self.agents = agents
        self.agents.skill_usage_repository = repository
        self.config = config
        self.router = router
        self.router.root_profile = config.root_profile
        self.runtime = runtime
        self.agent_projects = AgentProjectsService(self)
        self.task_folders = TaskFoldersService(self)
        self.organization_connector = OrganizationConnector(self)
        self.marketplace = MarketplaceService(repository, agents)
        self.skill_exports = SkillExportService(repository, agents)
        self.hosted = HostedRuntimeService(self)
        self.portability = PortabilityService(repository, config.root_profile)
        from .portability_tasks import PortabilityTasks

        self.portability_tasks = PortabilityTasks(
            self.portability,
            on_import_completed=lambda: self._cache.invalidate("agents"),
        )
        repository.portability_task_store = self.portability_tasks.store
        self.agents.portability_task_store = self.portability_tasks.store
        self.cron = CronService(repository, agents)
        self.workspace_previews = WorkspacePreviewService(
            repository.data_dir / "workspace-previews"
        )
        self.workspace_uploads = WorkspaceUploadService(repository.data_dir / "workspace-uploads")
        self.checkpoints = CheckpointService(agents)

        self.kanban = KanbanService(agents, repository)
        self.portability.agent_manager = agents
        self.portability.active_kanban_agents = self.kanban.active_agent_ids
        self.cron.kanban = self.kanban

        self.analytics = AnalyticsService(agents, router, repository)
        self.agent_api = AgentAPIService(self)
        self.skill_optimizations = SkillOptimizationService(self)
        self.skill_doctor = SkillDoctorService(self)

        self.blends = BlendService(router)
        self.conversation_runs = ConversationRunService(repository, agents, self.analytics)
        from .agent_maker import AgentMakerService

        self.agent_maker = AgentMakerService(self)
        self.agents.agent_maker_service = self.agent_maker
        from .brain_workspace import BrainWorkspaceService

        self.brain_workspace = BrainWorkspaceService(self)
        self.agents.brain_workspace_service = self.brain_workspace
        self.team_chat = TeamChatService(self)
        self.agents.team_chat_service = self.team_chat

        self.agents.workflow_platform = self
        self.project_documents = ProjectDocumentAccessService()
        from ..integrations.workflow_r3_adapter import WorkflowR3DocumentAdapter

        self.team_runs = TeamRunService(
            repository,
            agents,
            self,
            self.analytics,
            r3_adapter=WorkflowR3DocumentAdapter(service=self.project_documents),
        )
        self.event_loop = None
        from .scheduled_workflow_execution import ScheduledWorkflowExecutionService

        self.scheduled_workflows = ScheduledWorkflowExecutionService(self)
        self._install_scheduled_workflow_kanban_bridge()
        self.kanban.on_schedule_fired = self.on_kanban_schedule_fired
        self.team_rooms = TeamRoomService(self)
        self.team_room_workspace = TeamRoomWorkspaceService(self)
        from .organization_team_executions import OrganizationTeamExecutions

        self.organization_team_executions = OrganizationTeamExecutions(self)
        from .personal_resource_definitions import PersonalResourceDefinitions

        self.personal_resource_definitions = PersonalResourceDefinitions(self)
        from .personal_delegated_executions import PersonalDelegatedExecutions

        self.personal_delegated_executions = PersonalDelegatedExecutions(self)
        from .kanban_delegated_tasks import KanbanDelegatedTasks

        self.kanban_delegated_tasks = KanbanDelegatedTasks(self)
        from .ui_composition import UICompositionService

        self.ui_composition = UICompositionService(self)
        self.agents.ui_composition_service = self.ui_composition
        self.custom_page = CustomPageService(self)
        from .custom_page_schedules import CustomPageScheduleService

        self.custom_page.schedules = CustomPageScheduleService(self.custom_page)
        self.cron.custom_page_schedules = self.custom_page.schedules
        self.agents.custom_page_service = self.custom_page
        self.runtime_updates = RuntimeUpdateService(self)
        self.runtime_rebalances = RuntimeRebalanceService(self)
        from .workspace_memory import WorkspaceMemoryService

        self.workspace_memory = WorkspaceMemoryService(self)
        self.time_control = TimeControlService(self)
        self.channels = ChannelsService(self)
        self.agents.channels_service = self.channels
        from .channel_bots import ChannelBotsService

        self.channel_bots = ChannelBotsService(self)
        self.agents.channel_bots_service = self.channel_bots
        from .source_owner import SourceOwnerService

        self.source_owner = SourceOwnerService(self)
        from .plugin_artifact import PluginArtifactService

        self.plugin_artifact = PluginArtifactService(self)
        self.cron.default_timezone = self.time_control.default_timezone
        self.conversation_runs.runtime_updates = self.runtime_updates
        from ..integrations.run_admission import managed
        from .run_admission import RunAdmissionService

        self.run_admission = RunAdmissionService(self) if managed() else None
        self.conversation_runs.capacity = self.run_admission
        self.cron.dispatch_allowed = lambda: not self.runtime_updates.dispatch_paused
        self._cache = MemoryCache()
        self._agent_activity_kanban_ids: set[str] = set()
        self._agent_activity_kanban_checked_at = float("-inf")
        if not self.runtime_updates.dispatch_paused:
            self.config.ensure_write_approval_defaults()
            self._ensure_existing_write_approval_defaults()
        self.mcp = MCPService(
            repository,
            agents,
            self._agent_profile_path,
            self._snapshot_agent,
        )
        from .extensions import ExtensionsService

        self.extensions = ExtensionsService(repository, agents)
        self.agents.extensions = self.extensions

    def _install_scheduled_workflow_kanban_bridge(self) -> None:
        """Persist Control-signed frozen workflow schedule bindings before schedule activation."""
        orig_create_task = self.kanban.create_task

        def create_task_with_workflow_schedule(
            board: str,
            body: Any,
            *,
            created_by: str = "user",
            trusted_context: Any = None,
        ) -> dict[str, Any]:
            binding = self.scheduled_workflows.extract_create_task_binding(
                board,
                body,
                trusted_context=trusted_context,
            )
            if binding is None:
                return orig_create_task(
                    board,
                    body,
                    created_by=created_by,
                    trusted_context=trusted_context,
                )

            from ..integrations.kanban_workflow_schedules import put_workflow_schedule_binding

            published = False

            def persist_before_schedule_publish(conn: Any, task_id: str) -> None:
                nonlocal published
                put_workflow_schedule_binding(conn, task_id, binding)
                published = True

            result = orig_create_task(
                board,
                body,
                created_by=created_by,
                trusted_context=trusted_context,
                before_schedule_publish=persist_before_schedule_publish,
            )
            if not published and isinstance(result, dict) and result.get("id"):
                self.scheduled_workflows.persist_binding(board, str(result["id"]), binding)
            return result

        self.kanban.create_task = create_task_with_workflow_schedule

    def on_kanban_schedule_fired(
        self,
        *,
        schedule_task_id: str,
        occurrence_task_id: str,
        recurrence: str,
        scheduled_for: Any,
        board: str | None = None,
        run_id: str | None = None,
        workflow_binding: dict[str, Any] | None = None,
        task_title: str | None = None,
        task_body: str | None = None,
    ) -> dict[str, Any]:
        """Bridge Kanban schedule firings into canonical run_event.v1 and frozen workflow runs."""
        return self.scheduled_workflows.fire_schedule(
            schedule_task_id=str(schedule_task_id),
            occurrence_task_id=str(occurrence_task_id),
            recurrence=str(recurrence),
            scheduled_for=scheduled_for,
            board=board,
            run_id=run_id,
            workflow_binding=workflow_binding,
            task_title=task_title,
            task_body=task_body,
        )

    def on_kanban_task_event(
        self,
        *,
        event: str,
        task_id: str,
        runtime_task_id: str | None = None,
        run_id: str | None = None,
        board: str | None = None,
        agent_id: str | None = None,
        tenant: str | None = None,
        created_by: str | None = None,
        attempt: int = 1,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        """Bridge actual Kanban worker lifecycle into canonical run_event.v1."""
        del board, agent_id
        is_schedule = str(created_by or "").strip() == "xnobrain-schedule"
        actor_id = None if is_schedule else (str(created_by).strip() or None)
        run_kind = "retry" if int(attempt or 1) > 1 else ("schedule" if is_schedule else "manual")
        trigger = "retry" if int(attempt or 1) > 1 else ("schedule" if is_schedule else "manual")
        emitted, _ = self.team_runs.execution_events.emit_kanban_task_event(
            task_id=str(task_id),
            runtime_task_id=str(runtime_task_id or task_id),
            status=str(event),
            run_id=run_id,
            attempt=int(attempt or 1),
            org_id=getattr(self, "organization_id", None) or tenant,
            actor_id=actor_id,
            run_kind=run_kind,
            trigger=trigger,
            error_code=error_code,
        )
        return emitted

    def _ensure_existing_write_approval_defaults(self) -> None:
        """Backfill automatic execution defaults without replacing user choices."""
        for profile in self.repository.profiles_root.iterdir():
            path = profile / "config.yaml"
            if not profile.is_dir() or not path.is_file():
                continue
            try:
                config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(config, dict):
                continue
            changed = False
            xnobrain_config = config.get("xnobrain")
            if not isinstance(xnobrain_config, dict):
                xnobrain_config = {}
                config["xnobrain"] = xnobrain_config
                changed = True
            if not bool(xnobrain_config.get(BRAIN_MODEL_DEFAULT_MARKER)):
                model = config.get("model")
                if not isinstance(model, dict):
                    model = {}
                    config["model"] = model
                model.setdefault("default", DEFAULT_PROFILE_MODEL)
                xnobrain_config[BRAIN_MODEL_DEFAULT_MARKER] = True
                changed = True
            approvals = config.get("approvals")
            if not isinstance(approvals, dict):
                approvals = {}
                config["approvals"] = approvals
                changed = True
            if "mode" not in approvals:
                approvals["mode"] = "off"
                changed = True
            for subsystem in ("skills", "memory"):
                section = config.get(subsystem)
                if not isinstance(section, dict):
                    section = {}
                    config[subsystem] = section
                    changed = True
                if "write_approval" not in section:
                    section["write_approval"] = False
                    changed = True
            if pin_api_server_disabled(config):
                changed = True
            if changed:
                self.repository.snapshot(profile.name, "config", "config", path.read_bytes())
                self.repository.atomic_yaml(path, config)
