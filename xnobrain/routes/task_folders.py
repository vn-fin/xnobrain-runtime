"""Workspace-local task folder API routes."""

from ..models.task_folders import (
    TaskFolderCreate,
    TaskFolderDeleteResponse,
    TaskFolderItemResponse,
    TaskFoldersResponse,
    TaskFolderUpdate,
)
from .definition import route

ROUTES = (
    route(
        "GET",
        "/task-folders",
        "task_folders_list",
        tags=("Teams",),
        response_data=TaskFoldersResponse,
    ),
    route(
        "POST",
        "/task-folders",
        "task_folders_create",
        TaskFolderCreate,
        tags=("Teams",),
        response_data=TaskFolderItemResponse,
    ),
    route(
        "PATCH",
        "/task-folders/{folder_id}",
        "task_folders_update",
        TaskFolderUpdate,
        tags=("Teams",),
        response_data=TaskFolderItemResponse,
    ),
    route(
        "DELETE",
        "/task-folders/{folder_id}",
        "task_folders_delete",
        tags=("Teams",),
        response_data=TaskFolderDeleteResponse,
    ),
)
