"""Native organization department (phòng ban) tools bound to Brain chat runs."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..defaults import BRAIN_AGENT_ID
from ..services.base import ServiceError

TOOLSET = "xnobrain_departments"
_LOCK = threading.RLock()
_BINDINGS: dict[str, str] = {}
_SCHEMAS: dict[str, dict[str, Any]] = {}

DEPARTMENT_TOOLS_GUIDANCE = (
    "You have organization department (phòng ban) tools (`xnobrain_department_list`, `xnobrain_department_create`):\n"
    "- Use `xnobrain_department_list` to list or search active organization departments before creating one.\n"
    "- Use `xnobrain_department_create` when asked to create a new organization department (*phòng ban*): pass `name` and optional `purpose`.\n"
    "- Never fabricate departments via local task folders, workspace files, or CLI scripts.\n"
    "- If creation fails with `department_create_forbidden`, explain honestly that only an organization Owner or Admin can create departments."
)


class DepartmentListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        default="",
        max_length=200,
        description="Optional department name or purpose filter fragment.",
    )


class DepartmentCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(
        min_length=1,
        max_length=100,
        description="Department (phòng ban) name.",
    )
    purpose: str = Field(
        default="",
        max_length=2000,
        description="Optional short description of what this department handles.",
    )
    idempotency_key: str = Field(
        default="",
        max_length=128,
        description="Optional idempotency key for safe retries.",
    )


def _control_config(org: str) -> tuple[str, str, str]:
    from .control_mcp import control_url

    base = control_url()
    workspace = os.getenv("RUNTIME_WORKSPACE_ID", "").strip()
    token = os.getenv("RUNTIME_INTERNAL_SERVICE_TOKEN", "").strip()
    if not org or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", org):
        raise ServiceError(
            "Hiện chưa xác định được tổ chức để thao tác phòng ban.",
            status=400,
            code="organization_not_scoped",
        )
    if not (base and workspace and token):
        raise ServiceError(
            "Chưa có cấu hình kết nối Control để thao tác phòng ban.",
            status=503,
            code="department_control_unavailable",
        )
    return base, workspace, token


def _control_error(response: httpx.Response) -> dict[str, Any]:
    code = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            code = str(payload.get("message") or payload.get("code") or "").strip()
    except ValueError:
        pass
    if response.status_code == 403 or code in {
        "department_create_forbidden",
        "organization_admin_required",
    }:
        return {
            "success": False,
            "error": {
                "code": "department_create_forbidden",
                "message": "Chỉ Chủ sở hữu hoặc Quản trị tổ chức mới có quyền tạo phòng ban.",
            },
        }
    if response.status_code == 409:
        return {
            "success": False,
            "error": {
                "code": code or "department_already_exists",
                "message": "Phòng ban hoặc yêu cầu tạo phòng ban bị trùng.",
            },
        }
    if response.status_code == 400:
        return {
            "success": False,
            "error": {
                "code": "invalid_department_request",
                "message": "Tên hoặc mô tả phòng ban không hợp lệ.",
            },
        }
    return {
        "success": False,
        "error": {
            "code": code or "department_operation_failed",
            "message": "Không thể thao tác phòng ban trên Control lúc này.",
        },
    }


def _execute(org: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    base, workspace, token = _control_config(org)
    headers = {
        "X-XNOBrain-Workspace-ID": workspace,
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    url = f"{base}/xnobrain/api/control/internal/v2/organizations/{org}/brain/teams"
    if name == "xnobrain_department_list":
        parsed = DepartmentListInput.model_validate(args or {})
        response = httpx.get(
            url,
            params={"q": parsed.query.strip()} if parsed.query.strip() else None,
            headers=headers,
            timeout=10.0,
            follow_redirects=False,
            trust_env=False,
        )
        if response.status_code >= 400:
            return _control_error(response)
        envelope = response.json()
        if not isinstance(envelope, dict) or envelope.get("success") is not True:
            return _control_error(response)
        return {"success": True, "data": envelope.get("data") or {}}
    if name == "xnobrain_department_create":
        parsed = DepartmentCreateInput.model_validate(args or {})
        clean_name = parsed.name.strip()
        if not clean_name:
            raise ServiceError(
                "Tên phòng ban không được để trống.",
                status=400,
                code="invalid_department_request",
            )
        body = {
            "name": clean_name,
            "purpose": parsed.purpose.strip(),
            "idempotency_key": parsed.idempotency_key.strip() or uuid.uuid4().hex,
        }
        response = httpx.post(
            url,
            json=body,
            headers=headers,
            timeout=10.0,
            follow_redirects=False,
            trust_env=False,
        )
        if response.status_code >= 400:
            return _control_error(response)
        envelope = response.json()
        if not isinstance(envelope, dict) or envelope.get("success") is not True:
            return _control_error(response)
        return {"success": True, "data": envelope.get("data") or {}}
    raise ValueError("Unknown department operation")


def call(name: str, args: dict[str, Any] | None, **kwargs: Any) -> str:
    session = str(kwargs.get("session_id") or "")
    with _LOCK:
        org = _BINDINGS.get(session)
    if org is None:
        return json.dumps(
            {"success": False, "error": {"code": "department_authority_required"}},
            ensure_ascii=False,
        )
    try:
        return json.dumps(_execute(org, name, args or {}), ensure_ascii=False)
    except ValidationError as error:
        first_msg = error.errors()[0].get("msg") if error.errors() else "Invalid request"
        return json.dumps(
            {
                "success": False,
                "error": {
                    "code": "invalid_department_request",
                    "message": str(first_msg),
                    "fields": [list(item["loc"]) for item in error.errors()],
                },
            },
            ensure_ascii=False,
        )
    except ServiceError as error:
        return json.dumps(
            {"success": False, "error": {"code": error.code, "message": str(error)}},
            ensure_ascii=False,
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError):
        return json.dumps(
            {
                "success": False,
                "error": {
                    "code": "department_operation_failed",
                    "message": "Không thể kết nối Control để thao tác phòng ban.",
                },
            },
            ensure_ascii=False,
        )


def register_tools() -> None:
    from tools.registry import registry

    with _LOCK:
        if _SCHEMAS:
            return
        specs = (
            (
                "xnobrain_department_list",
                (
                    "List or search active organization departments (phòng ban) and check whether "
                    "the signed-in user has permission to create new ones (`can_create`)."
                ),
                DepartmentListInput,
            ),
            (
                "xnobrain_department_create",
                (
                    "Create a new organization department (phòng ban). List departments first to avoid "
                    "duplicates. Requires organization Owner or Admin role."
                ),
                DepartmentCreateInput,
            ),
        )
        for name, description, model in specs:
            function = {
                "name": name,
                "description": description,
                "parameters": model.model_json_schema(),
            }
            registry.register(
                name=name,
                toolset=TOOLSET,
                schema=function,
                handler=lambda args, _name=name, **kw: call(_name, args, **kw),
                check_fn=lambda: False,
            )
            _SCHEMAS[name] = {"type": "function", "function": function}


@contextmanager
def bind_run(agent: str, session: str, *, organization: str = ""):
    if str(agent or "").strip() != BRAIN_AGENT_ID:
        yield False
        return
    register_tools()
    with _LOCK:
        if session in _BINDINGS:
            raise ServiceError("Session already bound", status=409, code="department_session_busy")
        _BINDINGS[session] = str(organization or "").strip()
    try:
        yield True
    finally:
        with _LOCK:
            _BINDINGS.pop(session, None)


def install_tools(agent: Any, session: str) -> None:
    with _LOCK:
        if session not in _BINDINGS or int(getattr(agent, "_delegate_depth", 0) or 0):
            return
        schemas = copy.deepcopy(list(_SCHEMAS.values()))
    existing = {tool.get("function", {}).get("name") for tool in getattr(agent, "tools", [])}
    agent.tools = list(getattr(agent, "tools", []) or []) + [
        tool for tool in schemas if tool["function"]["name"] not in existing
    ]
    agent.valid_tool_names = set(getattr(agent, "valid_tool_names", set())) | set(_SCHEMAS)
    enabled = getattr(agent, "enabled_toolsets", None)
    if enabled is not None and TOOLSET not in enabled:
        agent.enabled_toolsets = sorted({*enabled, TOOLSET})
