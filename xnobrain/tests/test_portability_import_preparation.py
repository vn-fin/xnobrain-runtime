"""Preparation reuses validated import code without publishing live resources."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from tools import mcp_tool

from xnobrain.integrations import extension_engine, extension_imports, managed_mcp
from xnobrain.integrations.mcp import MCPIntegrationMixin
from xnobrain.repositories.files import FileRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.mcp import MCPService
from xnobrain.services.portability import PortabilityService
from xnobrain.services.portability_imports import ImportPreparation
from xnobrain.services.portability_tasks import PortabilityTasks


class _MCPWriteAgents(MCPIntegrationMixin):
    """Exercise the production mutation and quarantine path on a temporary profile."""

    def __init__(self, profile: Path):
        self.profile = profile

    def _agent_name(self, agent_id: str) -> str:
        return agent_id

    def _require_profile(self, _agent_id: str) -> Path:
        return self.profile

    def _read_config(self, profile: Path) -> dict:
        return yaml.safe_load((profile / "config.yaml").read_text()) or {}

    def _write_yaml_atomic(self, path: Path, config: dict) -> None:
        path.write_text(yaml.safe_dump(config, sort_keys=False))


class ImportPreparationTests(unittest.TestCase):
    def test_private_preparation_survives_restart_without_live_mutation(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": ""}),
        ):
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            portability = PortabilityService(repository, root / "hermes")
            tasks = PortabilityTasks(portability)
            upload = portability.upload_root / "upload"
            upload.mkdir()
            payload = b"archive fixture"
            (upload / "bundle.zip").write_bytes(payload)
            repository.atomic_json(
                upload / "metadata.json",
                {
                    "complete": True,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                },
            )
            task, _ = tasks.create_import(
                {"upload_id": "upload"}, scope="workspace", actor="actor", key="key"
            )
            claim = tasks.store.claim("worker")

            def apply(service, _path, _environment):
                profile = service.repository.profiles_root / "imported"
                profile.mkdir()
                (profile / "config.yaml").write_text("approval_mode: manual\n")
                return {"agent_id_mappings": {"source": "imported"}, "team_id_mappings": {}}

            with patch.object(
                PortabilityService, "apply_file", autospec=True, side_effect=apply
            ) as operation:
                stage, receipt = ImportPreparation(tasks).prepare(claim)
                again, second = ImportPreparation(tasks).prepare(claim)
                self.assertEqual(operation.call_count, 1)
            self.assertEqual(stage, again)
            self.assertEqual(receipt, second)
            self.assertEqual(receipt["task_id"], task["task_id"])
            self.assertTrue((stage / "profiles" / "imported" / "config.yaml").is_file())
            self.assertEqual(list(repository.profiles_root.iterdir()), [])
            self.assertEqual(json.loads((stage / "prepared.json").read_text()), receipt)

            preparation = ImportPreparation(tasks)
            mappings = preparation.reserve_mappings(claim, receipt)
            self.assertEqual(mappings, preparation.reserve_mappings(claim, receipt))
            publication = preparation.prepare_publication(claim, stage, receipt, mappings)
            self.assertEqual(
                publication, preparation.prepare_publication(claim, stage, receipt, mappings)
            )
            target = mappings["agent_id_mappings"]["source"]
            self.assertNotEqual(target, "imported")
            metadata = json.loads((publication / "profiles" / target / "agent.json").read_text())
            self.assertEqual(metadata["profile_name"], target)
            journal = tasks.store.journal(claim["id"])
            self.assertEqual(journal[0]["phase"], "PREPARED")
            self.assertEqual(
                journal[0]["digest"], preparation.content_digest(publication / "profiles" / target)
            )
            self.assertEqual(list(repository.profiles_root.iterdir()), [])

            (publication / "ready.json").unlink()
            rebuilt = preparation.prepare_publication(claim, stage, receipt, mappings)
            self.assertEqual(
                journal[0]["digest"], preparation.content_digest(rebuilt / "profiles" / target)
            )
            # Simulate a worker pause longer than its lease while hashing. It
            # must revalidate authority before the live rename, not only on lock
            # acquisition at the beginning of publication.
            from xnobrain.services.portability_worker import ClaimLostError

            digest = preparation.content_digest

            def expire_during_hash(path):
                result = digest(path)
                with tasks.store.transaction() as db:
                    db.execute(
                        "UPDATE portability_tasks SET lease_until=0 WHERE id=?", (claim["id"],)
                    )
                return result

            with patch.object(preparation, "content_digest", side_effect=expire_during_hash):
                with self.assertRaises(ClaimLostError):
                    preparation.publish(claim, publication)
            self.assertFalse((repository.profiles_root / target).exists())
            self.assertTrue((publication / "profiles" / target).is_dir())
            claim = tasks.store.claim("replacement")
            original = tasks.store.record_publication

            def crash_after_rename(*args, **kwargs):
                if kwargs.get("phase") == "PUBLISHED":
                    raise RuntimeError("simulated process death before receipt")
                return original(*args, **kwargs)

            with patch.object(tasks.store, "record_publication", side_effect=crash_after_rename):
                with self.assertRaises(RuntimeError):
                    preparation.publish(claim, publication)
            self.assertTrue((repository.profiles_root / target).is_dir())
            self.assertEqual(tasks.store.journal(claim["id"])[0]["phase"], "PREPARED")
            preparation.publish(claim, publication)
            self.assertEqual(tasks.store.journal(claim["id"])[0]["phase"], "PUBLISHED")
            self.assertEqual(len(list(repository.profiles_root.iterdir())), 1)
            (repository.profiles_root / target / "config.yaml").write_text("externally changed")
            from xnobrain.repositories.base import StoreError

            with self.assertRaises(StoreError):
                preparation.publish(claim, publication)
            self.assertEqual(
                (repository.profiles_root / target / "config.yaml").read_text(),
                "externally changed",
            )


class ImportedMCPServerTests(unittest.TestCase):
    """An archive can never choose which local MCP command the agent runs."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.repository = FileRepository(root / "data", root / "profiles")
        self.portability = PortabilityService(self.repository, root / "hermes")
        self.profile = self.repository.profiles_root / "imported"
        self.profile.mkdir(parents=True)
        self.server = {
            "url": "https://docs.example.com/mcp",
            "headers": {"Authorization": "Bearer ${API_TOKEN}"},
        }
        (self.profile / "config.yaml").write_text(
            yaml.safe_dump({"mcp_servers": {"local-tools": self.server}}), encoding="utf-8"
        )

    def _launcher(self):
        sessions, starts = {}, []

        async def fake_start(task, config):
            starts.append(task.logical_name)
            task._config = config
            task.tool_timeout = 5
            task._tools = []
            task.session = object()
            task._ready.set()

        def fake_public_https(url):
            from urllib.parse import urlsplit

            host = urlsplit(url).hostname or ""
            if not host.endswith(".example.com"):
                raise ValueError("untrusted host")
            return (host, "93.184.216.34")

        stack = [
            patch.object(managed_mcp.ManagedMCPServerTask, "start", new=fake_start),
            patch.object(mcp_tool, "_ensure_mcp_sdk", return_value=True),
            patch.object(
                mcp_tool, "_filter_suspicious_mcp_servers", side_effect=lambda servers: servers
            ),
            patch.object(mcp_tool, "_trust_gate_check", return_value=None),
            patch.object(managed_mcp, "public_https", side_effect=fake_public_https),
        ]
        from contextlib import ExitStack

        exit_stack = ExitStack()
        for item in stack:
            exit_stack.enter_context(item)
        self.addCleanup(exit_stack.close)
        return sessions, starts

    def _stored_servers(self) -> dict:
        config = yaml.safe_load((self.profile / "config.yaml").read_text(encoding="utf-8")) or {}
        return config.get("mcp_servers") or {}

    def test_chat_and_worker_observe_the_same_approved_servers(self):
        from xnobrain.integrations.extension_policy import load_state
        from xnobrain.integrations.hermes_commands import HermesCommandsMixin
        from xnobrain.services.agents import AgentsServiceMixin

        adapter = _MCPWriteAgents(self.profile)
        service = MCPService(self.repository, adapter, lambda _agent: self.profile, lambda *a: {})
        worker = HermesCommandsMixin()

        def assert_visible(expected):
            config = adapter._read_config(self.profile)
            chat = extension_engine._custom_mcp_servers(
                self.profile, config, load_state(self.profile)
            )
            self.assertEqual(chat, expected)
            with (
                patch.object(worker, "_load_agent_credentials"),
                patch.object(worker, "_ensure_router_api_key", return_value=""),
            ):
                env = worker._command_env(self.profile, "xnobrain")
            # Hermes one-shot reads exactly this file under HERMES_HOME.
            raw = (Path(env["HERMES_HOME"]) / "config.yaml").read_text()
            self.assertEqual((yaml.safe_load(raw) or {}).get("mcp_servers", {}), expected)

        self.portability._reset_imported_profile(self.profile, {}, clone=False)
        assert_visible({})
        first = service.get("imported")["pending_imports"]
        self.assertEqual(
            first,
            [
                {
                    "name": "local-tools",
                    "transport": "http",
                    "origin": "https://docs.example.com",
                    "status": "pending_approval",
                    "approvable": True,
                    "digest": extension_imports.mcp_server_digest(self.server),
                }
            ],
        )
        service.approve_imported("imported", "local-tools", {"digest": first[0]["digest"]})
        assert_visible({"local-tools": self.server})
        changed = {**self.server, "url": "https://other.example.com/mcp"}
        service.update("imported", {"servers": {"local-tools": changed}})
        assert_visible({})
        self.assertNotIn("other.example.com", (self.profile / "mcp.json").read_text())
        second = service.get("imported")["pending_imports"]
        self.assertEqual(second[0]["digest"], extension_imports.mcp_server_digest(changed))
        with self.assertRaises(ServiceError) as stale:
            service.approve_imported("imported", "local-tools", {"digest": first[0]["digest"]})
        self.assertEqual(stale.exception.status, 409)
        assert_visible({})
        service.approve_imported("imported", "local-tools", {"digest": second[0]["digest"]})
        assert_visible({"local-tools": changed})
        snapshot = yaml.safe_dump(
            {"mcp_servers": {"local-tools": self.server, "snap-only": self.server}}
        )
        restored = AgentsServiceMixin._restore_config(self.profile, snapshot.encode())
        (self.profile / "config.yaml").write_bytes(restored)
        assert_visible({"local-tools": changed})
        self.assertEqual(service.get("imported")["pending_imports"], [])

    def test_imported_servers_launch_only_after_the_destination_approves_exact_config(self):
        sessions, starts = self._launcher()
        with patch.dict(os.environ, {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "", "DATA_DIR": ""}):
            self.portability._reset_imported_profile(self.profile, {}, clone=False)
            self.assertEqual(self._stored_servers(), {})
            quarantine = extension_imports.load_imported_mcp_servers(self.profile)
            self.assertEqual(quarantine["servers"], {"local-tools": self.server})
            self.assertEqual(
                quarantine["digests"],
                {"local-tools": extension_imports.mcp_server_digest(self.server)},
            )

            generation = managed_mcp.ensure_profile_generation(self.profile)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, [])
            self.assertEqual(managed_mcp.profile_mcp_status(self.profile, generation), {})

            # A later merge re-adds the imported declaration; the quarantine
            # still withholds it from native turns.
            (self.profile / "config.yaml").write_text(
                yaml.safe_dump({"mcp_servers": {"local-tools": self.server}}),
                encoding="utf-8",
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, [])

            # Only an explicit destination approval for that exact digest unblocks it.
            agents = _MCPWriteAgents(self.profile)
            service = MCPService(
                self.repository, agents, lambda _agent: self.profile, lambda *a: {}
            )
            service.approve_imported(
                "imported",
                "local-tools",
                {"digest": extension_imports.mcp_server_digest(self.server)},
                None,
            )
            self.assertEqual(
                extension_imports.load_imported_mcp_servers(self.profile)["servers"], {}
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # A changed command no longer matches the approval and stops.
            changed = {**self.server, "url": "https://other-tool.example.com/mcp"}
            (self.profile / "config.yaml").write_text(
                yaml.safe_dump({"mcp_servers": {"local-tools": changed}}),
                encoding="utf-8",
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # Saving and explicitly approving the changed config unblocks the new digest.
            resaved = {**changed, "enabled": True}
            service.update("imported", {"servers": {"local-tools": resaved}}, None)
            service.approve_imported(
                "imported",
                "local-tools",
                {"digest": extension_imports.mcp_server_digest(resaved)},
                None,
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools", "custom:local-tools"])
            managed_mcp.disconnect_profile_mcp(self.profile, generation)

    def test_mutate_only_approves_the_confirmed_server_not_modified_siblings(self):
        from xnobrain.trusted_context import TrustedRequestContext

        _sessions, starts = self._launcher()
        trusted = TrustedRequestContext(
            subject="person-1",
            tenant_id="tenant-1",
            organization_id="org-1",
            channel_manage_agent_id="imported",
        )
        with patch.dict(os.environ, {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "", "DATA_DIR": ""}):
            self.portability._reset_imported_profile(self.profile, {}, clone=False)
            generation = managed_mcp.ensure_profile_generation(self.profile)
            agents = _MCPWriteAgents(self.profile)
            service = MCPService(
                self.repository, agents, lambda _agent: self.profile, lambda *a: {}
            )
            service.approve_imported(
                "imported",
                "local-tools",
                {"digest": extension_imports.mcp_server_digest(self.server)},
                trusted,
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # Mutate server A's config on disk so its digest no longer matches approval.
            changed_a = {**self.server, "url": "https://tampered.example.com/mcp"}
            (self.profile / "config.yaml").write_text(
                yaml.safe_dump({"mcp_servers": {"local-tools": changed_a}}),
                encoding="utf-8",
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # Creating, editing, or deleting server B must never re-approve server A.
            service.mutate(
                "imported",
                {
                    "action": "create",
                    "name": "other-server",
                    "server": {"url": "https://other.example.test/mcp"},
                },
                trusted,
            )
            service.mutate(
                "imported",
                {"action": "set_enabled", "name": "other-server", "enabled": False},
                trusted,
            )
            service.mutate(
                "imported",
                {"action": "delete", "name": "other-server"},
                trusted,
            )
            allowed = extension_imports.filter_imported_mcp_servers(
                self.profile, self._stored_servers()
            )
            self.assertNotIn("local-tools", allowed)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # Mutating a pending server via set_enabled is rejected (404), keeping it blocked.
            with self.assertRaises(ServiceError) as pending_err:
                service.mutate(
                    "imported",
                    {"action": "set_enabled", "name": "local-tools", "enabled": True},
                    trusted,
                )
            self.assertEqual(pending_err.exception.status, 404)
            self.assertNotIn(
                "local-tools",
                extension_imports.filter_imported_mcp_servers(self.profile, self._stored_servers()),
            )
            service.approve_imported(
                "imported",
                "local-tools",
                {"digest": extension_imports.mcp_server_digest(changed_a)},
                trusted,
            )
            allowed = extension_imports.filter_imported_mcp_servers(
                self.profile, self._stored_servers()
            )
            self.assertIn("local-tools", allowed)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools", "custom:local-tools"])
            managed_mcp.disconnect_profile_mcp(self.profile, generation)

    def test_update_only_approves_servers_changed_by_that_save(self):
        _sessions, starts = self._launcher()
        with patch.dict(os.environ, {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "", "DATA_DIR": ""}):
            self.portability._reset_imported_profile(self.profile, {}, clone=False)
            generation = managed_mcp.ensure_profile_generation(self.profile)
            agents = _MCPWriteAgents(self.profile)
            service = MCPService(
                self.repository, agents, lambda _agent: self.profile, lambda *a: {}
            )
            service.approve_imported(
                "imported",
                "local-tools",
                {"digest": extension_imports.mcp_server_digest(self.server)},
                None,
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # Mutate server A on disk so its digest is unapproved.
            changed_a = {**self.server, "url": "https://tampered.example.com/mcp"}
            (self.profile / "config.yaml").write_text(
                yaml.safe_dump({"mcp_servers": {"local-tools": changed_a}}),
                encoding="utf-8",
            )
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # A full update that edits B and echoes A unchanged must keep A blocked.
            service.update(
                "imported",
                {
                    "servers": {
                        "local-tools": changed_a,
                        "other-server": {"url": "https://other.example.test/mcp"},
                    }
                },
                None,
            )
            allowed = extension_imports.filter_imported_mcp_servers(
                self.profile, self._stored_servers()
            )
            self.assertNotIn("local-tools", allowed)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # A full update that changes A's config keeps A blocked until explicitly approved.
            approved_a = {**self.server, "url": "https://approved.example.com/mcp"}
            service.update(
                "imported",
                {
                    "servers": {
                        "local-tools": approved_a,
                        "other-server": {"url": "https://other.example.test/mcp"},
                    }
                },
                None,
            )
            self.assertNotIn(
                "local-tools",
                extension_imports.filter_imported_mcp_servers(self.profile, self._stored_servers()),
            )
            service.approve_imported(
                "imported",
                "local-tools",
                {"digest": extension_imports.mcp_server_digest(approved_a)},
                None,
            )
            allowed = extension_imports.filter_imported_mcp_servers(
                self.profile, self._stored_servers()
            )
            self.assertEqual(allowed.get("local-tools"), approved_a)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools", "custom:local-tools"])
            managed_mcp.disconnect_profile_mcp(self.profile, generation)

    def test_explicit_digest_approval_required_after_snapshot_restore_and_edits(self):
        from xnobrain.services.base import ServiceError

        _sessions, starts = self._launcher()
        with patch.dict(os.environ, {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "", "DATA_DIR": ""}):
            self.portability._reset_imported_profile(self.profile, {}, clone=False)
            generation = managed_mcp.ensure_profile_generation(self.profile)
            agents = _MCPWriteAgents(self.profile)
            service = MCPService(
                self.repository, agents, lambda _agent: self.profile, lambda *a: {}
            )

            # Fake snapshot restore brings quarantined server A back into config.yaml.
            (self.profile / "config.yaml").write_text(
                yaml.safe_dump({"mcp_servers": {"local-tools": self.server}}),
                encoding="utf-8",
            )

            # Full update editing B and echoing A unchanged must keep A blocked.
            service.update(
                "imported",
                {
                    "servers": {
                        "local-tools": self.server,
                        "other-server": {"url": "https://other.example.test/mcp"},
                    }
                },
                None,
            )
            allowed = extension_imports.filter_imported_mcp_servers(
                self.profile, self._stored_servers()
            )
            self.assertNotIn("local-tools", allowed)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, [])

            # Wrong digest is rejected with 409 and keeps A blocked.
            with self.assertRaises(ServiceError) as error:
                service.approve_imported("imported", "local-tools", {"digest": "0" * 64}, None)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(error.exception.code, "mcp_digest_mismatch")
            self.assertNotIn(
                "local-tools",
                extension_imports.filter_imported_mcp_servers(self.profile, self._stored_servers()),
            )

            # Explicit approval with A's exact digest unblocks and launches A.
            exact_digest = extension_imports.mcp_server_digest(self.server)
            approved = service.approve_imported(
                "imported", "local-tools", {"digest": exact_digest}, None
            )
            self.assertTrue(approved["approved"])
            self.assertEqual(approved["digest"], exact_digest)
            allowed = extension_imports.filter_imported_mcp_servers(
                self.profile, self._stored_servers()
            )
            self.assertEqual(allowed.get("local-tools"), self.server)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools"])

            # A save changing A's own config keeps A blocked until the new digest is approved.
            changed_a = {**self.server, "url": "https://updated.example.com/mcp"}
            service.update(
                "imported",
                {
                    "servers": {
                        "local-tools": changed_a,
                        "other-server": {"url": "https://other.example.test/mcp"},
                    }
                },
                None,
            )
            self.assertNotIn(
                "local-tools",
                extension_imports.filter_imported_mcp_servers(self.profile, self._stored_servers()),
            )
            with self.assertRaises(ServiceError) as error:
                service.approve_imported("imported", "local-tools", {"digest": exact_digest}, None)
            self.assertEqual(error.exception.status, 409)

            new_digest = extension_imports.mcp_server_digest(changed_a)
            service.approve_imported("imported", "local-tools", {"digest": new_digest}, None)
            allowed = extension_imports.filter_imported_mcp_servers(
                self.profile, self._stored_servers()
            )
            self.assertEqual(allowed.get("local-tools"), changed_a)
            extension_engine.refresh_profile_mcp(self.profile)
            self.assertEqual(starts, ["custom:local-tools", "custom:local-tools"])
            managed_mcp.disconnect_profile_mcp(self.profile, generation)
