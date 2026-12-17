"""Tests for native organization department (phòng ban) tools."""

from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.integrations.department_tools import (
    TOOLSET,
    bind_run,
    call,
    install_tools,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class DepartmentToolsTests(unittest.TestCase):
    def _env(self):
        return patch.dict(
            os.environ,
            {
                "RUNTIME_CONTROL_URL": "http://control-api:3000",
                "RUNTIME_WORKSPACE_ID": "ws-1",
                "RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-1",
            },
        )

    def test_list_and_create_departments_and_child_isolation(self) -> None:
        with self._env():
            parent = SimpleNamespace(tools=[], valid_tool_names=set(), enabled_toolsets=[])
            child = SimpleNamespace(
                tools=[], valid_tool_names=set(), enabled_toolsets=[], _delegate_depth=1
            )
            with bind_run("big-brother", "sess-1", organization="org_123"):
                install_tools(parent, "sess-1")
                install_tools(child, "sess-1")
                self.assertEqual(
                    {t["function"]["name"] for t in parent.tools},
                    {"xnobrain_department_list", "xnobrain_department_create"},
                )
                self.assertIn(TOOLSET, parent.enabled_toolsets)
                self.assertEqual(child.tools, [])

                with patch("httpx.get") as get_mock:
                    get_mock.return_value = _FakeResponse(
                        200,
                        {
                            "success": True,
                            "data": {
                                "items": [{"id": "team_1", "name": "Phân tích"}],
                                "can_create": True,
                            },
                        },
                    )
                    res = json.loads(
                        call("xnobrain_department_list", {"query": "Phân tích"}, session_id="sess-1")
                    )
                self.assertTrue(res["success"])
                self.assertEqual(res["data"]["items"][0]["name"], "Phân tích")
                self.assertEqual(
                    get_mock.call_args.args[0],
                    "http://control-api:3000/xnobrain/api/control/internal/v2/organizations/org_123/brain/teams",
                )
                self.assertEqual(get_mock.call_args.kwargs["params"], {"q": "Phân tích"})
                self.assertEqual(
                    get_mock.call_args.kwargs["headers"]["X-XNOBrain-Workspace-ID"], "ws-1"
                )
                self.assertEqual(
                    get_mock.call_args.kwargs["headers"]["Authorization"], "Bearer tok-1"
                )

                with patch("httpx.post") as post_mock:
                    post_mock.return_value = _FakeResponse(
                        201,
                        {
                            "success": True,
                            "data": {
                                "id": "team_2",
                                "name": "Phòng Dữ liệu",
                                "purpose": "Dữ liệu thị trường",
                            },
                        },
                    )
                    created = json.loads(
                        call(
                            "xnobrain_department_create",
                            {"name": "Phòng Dữ liệu", "purpose": "Dữ liệu thị trường"},
                            session_id="sess-1",
                        )
                    )
                self.assertTrue(created["success"])
                self.assertEqual(created["data"]["id"], "team_2")
                body = post_mock.call_args.kwargs["json"]
                self.assertEqual(body["name"], "Phòng Dữ liệu")
                self.assertEqual(body["purpose"], "Dữ liệu thị trường")
                self.assertTrue(body["idempotency_key"])

    def test_handles_forbidden_conflict_and_unscoped_org(self) -> None:
        with self._env():
            with bind_run("big-brother", "sess-unscoped", organization=""):
                unscoped = json.loads(
                    call("xnobrain_department_list", {}, session_id="sess-unscoped")
                )
                self.assertFalse(unscoped["success"])
                self.assertEqual(unscoped["error"]["code"], "organization_not_scoped")

            with bind_run("big-brother", "sess-2", organization="org_123"):
                with patch("httpx.post") as post_mock:
                    post_mock.return_value = _FakeResponse(
                        403, {"success": False, "message": "department_create_forbidden"}
                    )
                    forbidden = json.loads(
                        call("xnobrain_department_create", {"name": "Ops"}, session_id="sess-2")
                    )
                self.assertFalse(forbidden["success"])
                self.assertEqual(forbidden["error"]["code"], "department_create_forbidden")

                with patch("httpx.post") as post_mock:
                    post_mock.return_value = _FakeResponse(
                        409, {"success": False, "message": "team_exists"}
                    )
                    conflict = json.loads(
                        call("xnobrain_department_create", {"name": "Ops"}, session_id="sess-2")
                    )
                self.assertFalse(conflict["success"])
                self.assertEqual(conflict["error"]["code"], "team_exists")


if __name__ == "__main__":
    unittest.main()
