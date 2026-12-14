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
    AgentAPIError,
    AgentManager,
    ConfigAPIError,
    GlobalConfigManager,
    LLMRouterAPIError,
    LLMRouterClient,
)
from ..repositories import FileRepository, StoreError
from .agent_api import AgentAPIService
from .agent_blueprints import AgentBlueprintsServiceMixin
from .agent_projects import AgentProjectsService
from .agents import AgentsServiceMixin
from .analytics import AnalyticsService
from .automation import AutomationServiceMixin
from .base import ServiceError
from .blends import BlendService
from .channels import ChannelsService
from .checkpoints import CheckpointService, CheckpointsServiceMixin
from .conversation_runs import ConversationRunService
from .conversations import ConversationsServiceMixin
from .cron import CronService, CronServiceError
from .custom_page import CustomPageService
from .errors import EXPECTED_ERRORS
from .helpers import MemoryCache
from .hosted import HostedRuntimeService
from .kanban import KanbanService
from .marketplace import MarketplaceService
from .mcp import MCPService
from .organization_artifacts import OrganizationArtifactsServiceMixin
from .organization_connector import OrganizationConnector
from .portability import PortabilityService, PortabilityServiceMixin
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
from .workspace_preview import WorkspacePreviewError, WorkspacePreviewService
from .workspace_upload import WorkspaceUploadError, WorkspaceUploadService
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
        from .kanban import KanbanService

        self.kanban = KanbanService(agents, repository)
        self.portability.agent_manager = agents
        self.portability.active_kanban_agents = self.kanban.active_agent_ids
        self.cron.kanban = self.kanban
        from .analytics import AnalyticsService

        self.analytics = AnalyticsService(agents, router, repository)
        self.agent_api = AgentAPIService(self)
        self.skill_optimizations = SkillOptimizationService(self)
        self.skill_doctor = SkillDoctorService(self)
        from .blends import BlendService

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
        from .team_runs import TeamRunService

        self.team_runs = TeamRunService(repository, agents, self, self.analytics)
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
                model["default"] = DEFAULT_PROFILE_MODEL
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
