"""Translate task-folder operations without blocking the ASGI event loop."""

import asyncio
from typing import Any, Callable

from ...trusted_context import from_request

Operation = tuple[Callable[[], Any], str, int]


def operations(handler: Any, request: Any, body: dict[str, Any]) -> dict[str, Operation]:
    p = request.path_params

    def call(operation: str) -> Any:
        service = handler.service.task_folders
        trusted = from_request(request)
        if operation == "list":
            return service.list_folders(trusted)
        if operation == "create":
            return service.create_folder(trusted, body)
        if operation == "update":
            return service.update_folder(trusted, p["folder_id"], body)
        if operation == "delete":
            return service.delete_folder(trusted, p["folder_id"])
        raise ValueError("unsupported task folder operation")

    return {
        "task_folders_list": (
            lambda: asyncio.to_thread(call, "list"),
            "task folders retrieved successfully",
            200,
        ),
        "task_folders_create": (
            lambda: asyncio.to_thread(call, "create"),
            "task folder created successfully",
            201,
        ),
        "task_folders_update": (
            lambda: asyncio.to_thread(call, "update"),
            "task folder updated successfully",
            200,
        ),
        "task_folders_delete": (
            lambda: asyncio.to_thread(call, "delete"),
            "task folder deleted successfully",
            200,
        ),
    }
