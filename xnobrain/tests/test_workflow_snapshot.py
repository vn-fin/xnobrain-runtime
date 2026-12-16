"""Workflow-only community artifact export, inventory, and compatible import."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import yaml

from xnobrain.handlers.portability import _snapshot_inventory_header
from xnobrain.repositories.base import StoreError
from xnobrain.repositories.files import FileRepository
from xnobrain.services.portability import (
    LEGACY_COMMUNITY_SNAPSHOT_KIND,
    WORKFLOW_SNAPSHOT_KIND,
    PortabilityService,
)
from xnobrain.trusted_context import TrustedRequestContext

PUBLISHER = TrustedRequestContext(subject="publisher", tenant_id="tenant", organization_id="")
RECEIVER = "consumer\x00tenant\x00"


def _seed_workflow_profile(repository: FileRepository, profile: Path) -> None:
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "config.yaml").write_text(
        "model:\n"
        "  default: auto\n"
        "  provider: custom:xnobrain\n"
        "  selection_provider: openai\n"
        "  connection_id: conn_publisher_123\n"
        "  base_url: https://publisher.invalid/v1\n"
        "  assignment_id: publisher-assignment\n"
        "  api_key: synthetic-model-secret\n"
        "providers:\n"
        "  custom:\n"
        "    api_key: synthetic-provider-secret\n"
        "mcp_servers:\n"
        "  private_db:\n"
        "    url: https://private.invalid/mcp\n"
        "xnobrain_managed_mcp_servers:\n"
        "  internal_fin:\n"
        "    url: https://managed.invalid/mcp\n"
        "platforms:\n"
        "  telegram:\n"
        "    enabled: true\n"
        "    chat_id: '123456'\n"
        "gateway:\n"
        "  zalo:\n"
        "    bridge_port: 8899\n"
        "cron:\n"
        "  enabled: true\n",
        encoding="utf-8",
    )
    (profile / "agent.json").write_text(
        json.dumps(
            {
                "name": "research-agent",
                "display_name": "Research Workflow",
                "description": "Reusable research workflow",
                "owner_internal_note": "must not be exported",
            }
        ),
        encoding="utf-8",
    )
    (profile / "HERMES.md").write_text("System instructions\n", encoding="utf-8")
    (profile / "SOUL.md").write_text("Persona guidance\n", encoding="utf-8")
    (profile / "skills" / "analysis").mkdir(parents=True, exist_ok=True)
    (profile / "skills" / "analysis" / "SKILL.md").write_text(
        "# Analysis skill\n", encoding="utf-8"
    )
    (profile / "workspace" / "templates").mkdir(parents=True, exist_ok=True)
    (profile / "workspace" / "AGENTS.md").write_text("Workspace rules\n", encoding="utf-8")
    (profile / "workspace" / "templates" / "report.md").write_text(
        "Template with synthetic-env-secret\n", encoding="utf-8"
    )
    repository.atomic_json(
        profile / ".community-profile-owner.json",
        PortabilityService.owner_record(PUBLISHER),
    )


def _seed_private_state(profile: Path) -> None:
    with sqlite3.connect(profile / "state.db") as db:
        db.execute("CREATE TABLE sessions (id TEXT, message TEXT)")
        db.execute("INSERT INTO sessions VALUES ('s1', 'private conversation transcript')")
    (profile / "memories").mkdir(parents=True, exist_ok=True)
    (profile / "memories" / "MEMORY.md").write_text("Private memory\n", encoding="utf-8")
    (profile / "memory").mkdir(parents=True, exist_ok=True)
    (profile / "memory" / "USER.md").write_text("Private user notes\n", encoding="utf-8")
    (profile / "sessions").mkdir(parents=True, exist_ok=True)
    (profile / "sessions" / "chat-1.json").write_text('{"role":"user"}\n', encoding="utf-8")
    (profile / "conversations").mkdir(parents=True, exist_ok=True)
    (profile / "conversations" / "transcript.txt").write_text("Private chat\n", encoding="utf-8")
    (profile / "conversation-runs" / "run-1").mkdir(parents=True, exist_ok=True)
    (profile / "conversation-runs" / "run-1" / "events.json").write_text("{}\n", encoding="utf-8")
    (profile / ".env").write_text("API_KEY=synthetic-env-secret\n", encoding="utf-8")
    (profile / "auth.json").write_text('{"token":"synthetic-auth-token"}\n', encoding="utf-8")
    (profile / ".xnobrain" / "conversation-contexts").mkdir(parents=True, exist_ok=True)
    (profile / ".xnobrain" / "conversation-contexts" / "ctx.json").write_text(
        '{"actor":"publisher"}\n', encoding="utf-8"
    )
    # Nested private files inside allowed workspace/skills roots must also be excluded.
    (profile / "workspace" / "memories").mkdir(parents=True, exist_ok=True)
    (profile / "workspace" / "memories" / "nested.md").write_text(
        "Nested memory\n", encoding="utf-8"
    )
    (profile / "workspace" / "sessions").mkdir(parents=True, exist_ok=True)
    (profile / "workspace" / "sessions" / "nested.json").write_text("{}\n", encoding="utf-8")
    (profile / "workspace" / "cache.sqlite").write_bytes(b"SQLite format 3\x00")
    (profile / "workspace" / "private.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
    (profile / "workspace" / "credentials.json").write_text('{"secret":"x"}\n', encoding="utf-8")
    (profile / "workspace" / "prod.env").write_text("PROD_KEY=secret\n", encoding="utf-8")
    (profile / "skills" / "analysis" / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    (profile / "skills" / "analysis" / "id_rsa").write_text("SSH KEY\n", encoding="utf-8")


class WorkflowSnapshotTests(unittest.TestCase):
    def test_unmarked_personal_agent_is_exported_only_for_the_sole_owner(self):
        marker_name = ".community-profile-owner.json"
        stranger = TrustedRequestContext(subject="stranger", tenant_id="tenant", organization_id="")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ",
                {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": "", "RUNTIME_WORKSPACE_OWNER_KIND": "user"},
            ),
        ):
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            profile = repository.profile_path("research")
            _seed_workflow_profile(repository, profile)
            marker = profile / marker_name
            marker.unlink()
            portability = PortabilityService(repository, root / "hermes")
            target = root / "agent.zip"

            def denied(owner, organization=True):
                with self.assertRaises(StoreError) as error:
                    portability.export_shareable(
                        "research", target, owner=owner, organization=organization
                    )
                self.assertEqual(error.exception.status, 403)

            metadata = portability.export_shareable(
                "research", target, owner=PUBLISHER, organization=True
            )
            self.assertEqual(metadata["sha256"], portability._hash_file(target))
            self.assertFalse(marker.exists())

            # Community publishing still needs the recorded owner.
            denied(PUBLISHER, organization=False)
            with patch.dict("os.environ", {"RUNTIME_WORKSPACE_OWNER_KIND": "organization"}):
                denied(PUBLISHER)
            # An unreadable marker is not a missing one.
            marker.write_text("{broken", encoding="utf-8")
            denied(PUBLISHER)
            marker.unlink()
            # Another agent on this machine already names its owner.
            other = repository.profile_path("other")
            other.mkdir(parents=True)
            repository.atomic_json(other / marker_name, PortabilityService.owner_record(PUBLISHER))
            denied(stranger)
            portability.export_shareable("research", target, owner=PUBLISHER, organization=True)

    def test_workflow_export_includes_approved_assets_and_excludes_all_private_state(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": ""}),
        ):
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            profile = repository.profile_path("research")
            _seed_workflow_profile(repository, profile)
            _seed_private_state(profile)

            portability = PortabilityService(repository, root / "hermes")
            target = root / "workflow.zip"
            metadata = portability.export_shareable("research", target, owner=PUBLISHER)

            self.assertEqual(metadata["format_version"], WORKFLOW_SNAPSHOT_KIND)
            self.assertEqual(metadata["sha256"], portability._hash_file(target))
            inventory = metadata["inventory"]
            self.assertEqual(inventory["format_version"], WORKFLOW_SNAPSHOT_KIND)
            self.assertEqual(inventory["conversation_count"], 0)
            self.assertEqual(
                inventory["included_files"],
                [
                    "HERMES.md",
                    "SOUL.md",
                    "agent.json",
                    "config.yaml",
                    "skills/analysis/SKILL.md",
                    "workspace/AGENTS.md",
                    "workspace/templates/report.md",
                ],
            )
            self.assertEqual(inventory["file_count"], 7)
            self.assertEqual(
                inventory["category_counts"],
                {"configuration": 2, "instructions": 3, "skills": 1, "workspace": 1},
            )
            # Workflow-only artifacts must NOT leak private filenames in excluded_paths.
            self.assertEqual(inventory["excluded_paths"], [])

            with ZipFile(target) as archive:
                names = set(archive.namelist())
                manifest_raw = archive.read("manifest.json").decode("utf-8")
                manifest = json.loads(manifest_raw)
                self.assertEqual(manifest["snapshot_kind"], WORKFLOW_SNAPSHOT_KIND)
                self.assertEqual(manifest["excluded_paths"], [])
                for private_name in (
                    "state.db",
                    "MEMORY.md",
                    "USER.md",
                    "chat-1.json",
                    "transcript.txt",
                    ".env.local",
                    "credentials.json",
                    "prod.env",
                    "id_rsa",
                ):
                    self.assertNotIn(private_name, manifest_raw)
                self.assertNotIn("profiles/research/state.db", names)
                self.assertFalse(any("memories" in name or "memory/" in name for name in names))
                self.assertFalse(
                    any("sessions" in name or "conversations" in name for name in names)
                )
                self.assertFalse(
                    any(
                        ".env" in name
                        or "auth.json" in name
                        or "credentials.json" in name
                        or "id_rsa" in name
                        for name in names
                    )
                )
                self.assertFalse(any(name.endswith((".sqlite", ".pem")) for name in names))
                exported_config = yaml.safe_load(archive.read("profiles/research/config.yaml"))
                self.assertNotIn("providers", exported_config)
                self.assertNotIn("mcp_servers", exported_config)
                self.assertNotIn("xnobrain_managed_mcp_servers", exported_config)
                self.assertNotIn("platforms", exported_config)
                self.assertNotIn("gateway", exported_config)
                self.assertNotIn("provider", exported_config.get("model", {}))
                self.assertNotIn("selection_provider", exported_config.get("model", {}))
                self.assertNotIn("connection_id", exported_config.get("model", {}))
                self.assertNotIn("base_url", exported_config.get("model", {}))
                self.assertNotIn("assignment_id", exported_config.get("model", {}))
                self.assertNotIn("api_key", exported_config.get("model", {}))
                self.assertFalse(exported_config.get("cron", {}).get("enabled", False))
                exported_agent_json = json.loads(archive.read("profiles/research/agent.json"))
                self.assertNotIn("owner_internal_note", exported_agent_json)
                exported_template = archive.read("profiles/research/workspace/templates/report.md")
                self.assertNotIn(b"synthetic-env-secret", exported_template)

    def test_workflow_round_trip_import_and_legacy_import_compatibility(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": ""}),
        ):
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            profile = repository.profile_path("research")
            _seed_workflow_profile(repository, profile)
            _seed_private_state(profile)

            portability = PortabilityService(repository, root / "hermes")
            workflow_zip = root / "workflow.zip"
            legacy_zip = root / "legacy.zip"
            wf_meta = portability.export_shareable("research", workflow_zip, owner=PUBLISHER)
            legacy_meta = portability.export_shareable(
                "research", legacy_zip, owner=PUBLISHER, legacy_full_profile=True
            )
            self.assertEqual(wf_meta["format_version"], WORKFLOW_SNAPSHOT_KIND)
            self.assertEqual(legacy_meta["format_version"], LEGACY_COMMUNITY_SNAPSHOT_KIND)

            with patch(
                "xnobrain.integrations.llm_router_support.LLM_ROUTER_API_BASE_URL",
                "https://receiver.invalid/v1",
            ):
                wf_report = portability.apply_shareable_file(
                    workflow_zip,
                    operation_id="clone-workflow-1",
                    digest=wf_meta["sha256"],
                    recipient=RECEIVER,
                )
                wf_replay = portability.apply_shareable_file(
                    workflow_zip,
                    operation_id="clone-workflow-1",
                    digest=wf_meta["sha256"],
                    recipient=RECEIVER,
                )
                self.assertEqual(wf_report["agent_id_mappings"], wf_replay["agent_id_mappings"])

                wf_imported = repository.profile_path(wf_report["agent_id_mappings"]["research"])
                self.assertFalse((wf_imported / "state.db").exists())
                self.assertFalse((wf_imported / "memories").exists())
                self.assertTrue((wf_imported / "skills" / "analysis" / "SKILL.md").is_file())
                self.assertTrue((wf_imported / "workspace" / "AGENTS.md").is_file())
                wf_config = yaml.safe_load(
                    (wf_imported / "config.yaml").read_text(encoding="utf-8")
                )
                self.assertEqual(wf_config["model"]["base_url"], "https://receiver.invalid/v1")

                # Legacy full-profile snapshot remains importable for continuity.
                legacy_report = portability.apply_shareable_file(
                    legacy_zip,
                    operation_id="clone-legacy-1",
                    digest=legacy_meta["sha256"],
                    recipient=RECEIVER,
                )
                legacy_imported = repository.profile_path(
                    legacy_report["agent_id_mappings"]["research"]
                )
                self.assertTrue((legacy_imported / "state.db").is_file())

    def test_workflow_import_rejects_private_state_injected_into_workflow_archive(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": ""}),
        ):
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            profile = repository.profile_path("research")
            _seed_workflow_profile(repository, profile)

            portability = PortabilityService(repository, root / "hermes")
            target = root / "workflow.zip"
            portability.export_shareable("research", target, owner=PUBLISHER)

            # Construct a tampered archive that claims community-workflow-v1 but includes state.db.
            tampered = root / "tampered.zip"
            with ZipFile(target) as src, ZipFile(tampered, "w") as dst:
                manifest = json.loads(src.read("manifest.json"))
                checksums = json.loads(src.read("checksums.json"))
                for name in src.namelist():
                    if name in {"manifest.json", "checksums.json"}:
                        continue
                    dst.writestr(name, src.read(name))
                extra_name = "profiles/research/state.db"
                extra_bytes = b"private-db"
                checksums[extra_name] = {
                    "sha256": __import__("hashlib").sha256(extra_bytes).hexdigest(),
                    "size": len(extra_bytes),
                }
                manifest["file_inventory"][extra_name] = checksums[extra_name]
                dst.writestr(extra_name, extra_bytes)
                manifest_bytes = (json.dumps(manifest) + "\n").encode("utf-8")
                checksums["manifest.json"] = {
                    "sha256": __import__("hashlib").sha256(manifest_bytes).hexdigest(),
                    "size": len(manifest_bytes),
                }
                dst.writestr("manifest.json", manifest_bytes)
                dst.writestr("checksums.json", json.dumps(checksums) + "\n")

            with patch(
                "xnobrain.integrations.llm_router_support.LLM_ROUTER_API_BASE_URL",
                "https://receiver.invalid/v1",
            ):
                with self.assertRaises(StoreError):
                    portability.apply_shareable_file(
                        tampered,
                        operation_id="clone-tampered",
                        digest=portability._hash_file(tampered),
                        recipient=RECEIVER,
                    )

    def test_workflow_import_rejects_provider_or_channel_bindings_in_config(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": ""}),
        ):
            root = Path(directory)
            repository = FileRepository(root / "data", root / "profiles")
            profile = repository.profile_path("research")
            _seed_workflow_profile(repository, profile)

            portability = PortabilityService(repository, root / "hermes")
            target = root / "workflow.zip"
            portability.export_shareable("research", target, owner=PUBLISHER)

            tampered = root / "tampered-config.zip"
            with ZipFile(target) as src, ZipFile(tampered, "w") as dst:
                manifest = json.loads(src.read("manifest.json"))
                checksums = json.loads(src.read("checksums.json"))
                cfg_name = "profiles/research/config.yaml"
                bad_cfg = b"model:\n  default: auto\nplatforms:\n  telegram:\n    enabled: true\n"
                for name in src.namelist():
                    if name in {"manifest.json", "checksums.json", cfg_name}:
                        continue
                    dst.writestr(name, src.read(name))
                checksums[cfg_name] = {
                    "sha256": __import__("hashlib").sha256(bad_cfg).hexdigest(),
                    "size": len(bad_cfg),
                }
                manifest["file_inventory"][cfg_name] = checksums[cfg_name]
                dst.writestr(cfg_name, bad_cfg)
                manifest_bytes = (json.dumps(manifest) + "\n").encode("utf-8")
                checksums["manifest.json"] = {
                    "sha256": __import__("hashlib").sha256(manifest_bytes).hexdigest(),
                    "size": len(manifest_bytes),
                }
                dst.writestr("manifest.json", manifest_bytes)
                dst.writestr("checksums.json", json.dumps(checksums) + "\n")

            with patch(
                "xnobrain.integrations.llm_router_support.LLM_ROUTER_API_BASE_URL",
                "https://receiver.invalid/v1",
            ):
                with self.assertRaises(StoreError):
                    portability.apply_shareable_file(
                        tampered,
                        operation_id="clone-tampered-cfg",
                        digest=portability._hash_file(tampered),
                        recipient=RECEIVER,
                    )

    def test_inventory_header_bounds_large_included_and_excluded_lists(self):
        inventory = {
            "format_version": WORKFLOW_SNAPSHOT_KIND,
            "file_count": 150,
            "included_files": [f"workspace/asset-{'a' * 60}-{index}.md" for index in range(150)],
            "excluded_paths": [
                f"profiles/research/logs/run-{'b' * 60}-{index}.log" for index in range(150)
            ],
        }
        encoded = _snapshot_inventory_header(inventory)
        self.assertLessEqual(len(encoded.encode("ascii")), 8000)
        summary = json.loads(encoded)
        self.assertEqual(summary["included_file_count"], 150)
        self.assertEqual(summary["excluded_path_count"], 150)
        self.assertTrue(summary["excluded_paths_truncated"])
        self.assertTrue(summary["included_files_truncated"])


if __name__ == "__main__":
    unittest.main()
