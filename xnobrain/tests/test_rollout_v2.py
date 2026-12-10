"""Focused unit tests for lightweight v2 immutable container rollout endpoints."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if "hermes_constants" not in sys.modules:
    try:
        import hermes_constants  # noqa: F401
    except ModuleNotFoundError:
        stub = types.ModuleType("hermes_constants")
        stub.reset_hermes_home_override = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        stub.set_hermes_home_override = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        sys.modules["hermes_constants"] = stub

from xnobrain.integrations.rebalance_admission import (
    WorkspaceAdmissionMiddleware,
    storage_growth_request,
)
from xnobrain.repositories import system as system_repo
from xnobrain.repositories.runtime_update_gate import WorkspaceActivity
from xnobrain.services.base import ServiceError
from xnobrain.services.runtime_updates import RuntimeUpdateService
from xnobrain.services.system import health_status


class _FakeStorageMount:
    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok

    def check(self) -> None:
        if not self.ok:
            raise RuntimeError("data volume unmounted")


class _FakeKanban:
    def __init__(self, active: list[str] | None = None) -> None:
        self._active = active or []

    def active_agent_ids(self) -> list[str]:
        return list(self._active)


class _FakeTask:
    def __init__(self, *, done: bool = False) -> None:
        self._done = done

    def done(self) -> bool:
        return self._done


def _make_platform(tmp_dir: Path, *, active_runs: int = 0) -> SimpleNamespace:
    data_dir = tmp_dir / "xnobrain"
    profiles_root = tmp_dir / "profiles"
    root_profile = tmp_dir / "root"
    for directory in (data_dir, profiles_root, root_profile):
        directory.mkdir(parents=True, exist_ok=True)
    active = {
        f"run-{index}": SimpleNamespace(task=_FakeTask(done=False)) for index in range(active_runs)
    }
    repository = SimpleNamespace(
        data_dir=data_dir,
        profiles_root=profiles_root,
        storage_mount=_FakeStorageMount(ok=True),
    )
    config = SimpleNamespace(root_profile=root_profile)
    return SimpleNamespace(
        repository=repository,
        config=config,
        organization_connector=SimpleNamespace(dispatch_paused=False),
        kanban=_FakeKanban(),
        conversation_runs=SimpleNamespace(_active=active),
        team_runs=SimpleNamespace(_active={}),
        cron=SimpleNamespace(active_execution_count=0),
    )


class RolloutV2HealthTests(unittest.TestCase):
    def test_health_reports_installed_revision_version_and_volume_ready(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            root = Path(raw_dir)
            sha_file = root / "sha.txt"
            version_file = root / "version.txt"
            sha_value = "a" * 40
            sha_file.write_text(f"{sha_value}\n", encoding="ascii")
            version_file.write_text("0.0.28\n", encoding="ascii")
            service = SimpleNamespace(
                repository=SimpleNamespace(storage_mount=_FakeStorageMount(ok=True))
            )
            with (
                patch.object(system_repo, "SHA_FILE", sha_file),
                patch.object(system_repo, "VERSION_FILE", version_file),
            ):
                payload = health_status(time.time() - 5, service)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["installed_revision"], sha_value)
        self.assertEqual(payload["version"], "0.0.28")
        self.assertTrue(payload["data_volume_ready"])

    def test_health_degrades_when_storage_mount_check_fails(self) -> None:
        service = SimpleNamespace(
            repository=SimpleNamespace(storage_mount=_FakeStorageMount(ok=False))
        )
        payload = health_status(time.time(), service)
        self.assertEqual(payload["status"], "degraded")
        self.assertFalse(payload["data_volume_ready"])


class RolloutV2SoftDrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_soft_drain_succeeds_when_idle_and_blocks_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            platform = _make_platform(Path(raw_dir), active_runs=0)
            service = RuntimeUpdateService(platform)
            with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-123"}):
                result = await service.soft_drain(update_token="tok-123")
                self.assertTrue(result["drained"])
                self.assertFalse(result["busy"])
                self.assertEqual(result["active_tasks"], 0)
                self.assertTrue(result["dispatch_paused"])
                self.assertEqual(result["counts"]["total"], 0)
                self.assertTrue(service.dispatch_paused)
                self.assertTrue(platform.organization_connector.dispatch_paused)
                with self.assertRaises(ServiceError) as ctx:
                    service.require_dispatch(storage_growth=False)
                self.assertEqual(ctx.exception.code, "runtime_rollout_draining")

                resumed = await service.soft_resume(update_token="tok-123")
                self.assertEqual(resumed, {"resumed": True, "dispatch_paused": False})
                self.assertFalse(service.dispatch_paused)
                self.assertFalse(platform.organization_connector.dispatch_paused)

    async def test_soft_drain_ignores_passive_activity_but_blocks_business_activity(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            platform = _make_platform(Path(raw_dir), active_runs=0)
            service = RuntimeUpdateService(platform)
            with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-123"}):
                with WorkspaceActivity(platform.repository.data_dir, passive=True):
                    idle = await service.soft_drain(update_token="tok-123")
                self.assertTrue(idle["drained"])
                self.assertFalse(idle["busy"])
                await service.soft_resume(update_token="tok-123")

                with WorkspaceActivity(platform.repository.data_dir, passive=False):
                    busy = await service.soft_drain(update_token="tok-123")
                self.assertFalse(busy["drained"])
                self.assertTrue(busy["busy"])
                self.assertEqual(busy["counts"]["workspace_activity"], 1)

    async def test_soft_drain_defers_immediately_when_busy(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            platform = _make_platform(Path(raw_dir), active_runs=2)
            service = RuntimeUpdateService(platform)
            with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-123"}):
                result = await service.soft_drain(update_token="tok-123")
                self.assertFalse(result["drained"])
                self.assertTrue(result["busy"])
                self.assertEqual(result["active_tasks"], 2)
                self.assertFalse(result["dispatch_paused"])
                self.assertFalse(service.dispatch_paused)

    async def test_soft_drain_rejects_bad_token(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            platform = _make_platform(Path(raw_dir), active_runs=0)
            service = RuntimeUpdateService(platform)
            with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-123"}):
                with self.assertRaises(ServiceError) as ctx:
                    await service.soft_drain(update_token="wrong")
                self.assertEqual(ctx.exception.status, 401)

    async def test_rollout_routes_bypass_admission_activity_lease(self) -> None:
        self.assertFalse(storage_growth_request("POST", "/xnobrain/api/runtime/v1/rollout/drain"))
        self.assertFalse(storage_growth_request("POST", "/xnobrain/api/runtime/v1/rollout/resume"))
        with tempfile.TemporaryDirectory() as raw_dir:
            platform = _make_platform(Path(raw_dir), active_runs=0)
            service = RuntimeUpdateService(platform)
            observed: dict[str, object] = {}

            async def inner_app(_scope, _receive, _send):
                with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-123"}):
                    observed["result"] = await service.soft_drain(update_token="tok-123")

            middleware = WorkspaceAdmissionMiddleware(inner_app, platform.repository.data_dir)
            await middleware(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/xnobrain/api/runtime/v1/rollout/drain",
                },
                None,
                None,
            )
            self.assertTrue(observed["result"]["drained"])
            self.assertFalse(observed["result"]["busy"])

    async def test_soft_drain_auto_expires_after_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            platform = _make_platform(Path(raw_dir), active_runs=0)
            service = RuntimeUpdateService(platform)
            service._soft_drain_ttl_seconds = 0.05
            with patch.dict(os.environ, {"RUNTIME_INTERNAL_SERVICE_TOKEN": "tok-123"}):
                drained = await service.soft_drain(update_token="tok-123")
                self.assertTrue(drained["drained"])
                self.assertTrue(service.dispatch_paused)
                service._soft_drain_expires_at = 0.0
                self.assertFalse(service.dispatch_paused)
                self.assertFalse(platform.organization_connector.dispatch_paused)
                service.require_dispatch(storage_growth=False)


class RolloutV2ImageContractTests(unittest.TestCase):
    def test_incus_dockerfile_includes_messaging_gateway_and_uid_contract(self) -> None:
        dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile.incus-container"
        content = dockerfile.read_text(encoding="utf-8")
        for expected in (
            "COPY runtime/gateway-entrypoint.sh /usr/local/bin/xnobrain-gateway-entrypoint",
            "COPY runtime/xnobrain-gateway.service /etc/systemd/system/xnobrain-gateway.service",
            "/etc/systemd/system/multi-user.target.wants/xnobrain-gateway.service",
            "COPY runtime/patch-whatsapp-bridge.sh /tmp/patch-whatsapp-bridge.sh",
            "COPY runtime/hermes-plugins/platforms/zalo /usr/local/lib/hermes-agent/plugins/platforms/zalo",
            "'google-auth-httplib2==0.3.1'",
            "test \"$(id -u xnobrain)\" = \"1001\"",
            "test \"$(id -g xnobrain)\" = \"1002\"",
        ):
            self.assertIn(expected, content)
        self.assertNotIn("google-auth-httplib2==0.32.0", content)


if __name__ == "__main__":
    unittest.main()
