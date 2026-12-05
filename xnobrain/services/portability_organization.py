"""Replace adopted content with recoverable, idempotent refresh operations."""

import fcntl
import hashlib
import json
import os
import re
import shutil
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

import yaml

from ..defaults import BIG_BROTHER_AGENT_ID
from ..repositories.base import StoreError
from .citations import (
    canonical_team_bundle_payload,
    compute_task_bundle_digest,
    sanitize_organization_config_bytes,
    team_bundled_agent_ids,
)
from .portability import BUNDLE_FORMAT, BUNDLE_VERSION, MAX_SHAREABLE_FILES

CONTENT_NAMES = ("config.yaml", "agent.json", "HERMES.md", "AGENTS.md", "skills", "workspace")
BASELINE = ".organization-content-baseline.json"
TASK_BUNDLE_SNAPSHOT_KIND = "organization-task-bundle-v1"
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def content_fingerprint(target):
    """Hash replaceable content only; never export destination data or history."""
    digest = hashlib.sha256()
    total = 0
    count = 0
    for name in CONTENT_NAMES:
        root = target / name
        if root.is_symlink():
            raise StoreError("unsafe refresh path", code="invalid_bundle")
        paths = [root, *sorted(root.rglob("*"))] if root.is_dir() else [root]
        for path in paths:
            if path.is_symlink():
                raise StoreError("unsafe refresh path", code="invalid_bundle")
            if not path.is_file():
                continue
            count += 1
            if count > 20000:
                raise StoreError("agent content is too large", code="invalid_bundle")
            file_digest = hashlib.sha256()
            with path.open("rb") as source:
                while chunk := source.read(512 * 1024):
                    total += len(chunk)
                    if total > 8 * 1024**3:
                        raise StoreError("agent content is too large", code="invalid_bundle")
                    file_digest.update(chunk)
            digest.update(path.relative_to(target).as_posix().encode() + b"\x00")
            digest.update(file_digest.digest())
    return digest.hexdigest()


def save_content_baseline(repository, target):
    repository.atomic_json(target / BASELINE, {"fingerprint": content_fingerprint(target)})


def organization_target(service, target_id, recipient):
    service.repository._id(target_id, "agent id")
    target = service.repository.profile_path(target_id)
    if not target.is_dir() or target.is_symlink():
        raise StoreError("organization agent unavailable", code="invalid_bundle")
    try:
        owner = json.loads((target / ".community-profile-owner.json").read_text())
    except (OSError, ValueError) as error:
        raise StoreError(
            "organization ownership unavailable", status=403, code="permission_denied"
        ) from error
    organization = recipient.split("\x00")[2]
    if not organization or owner.get("organization_id") != organization:
        raise StoreError("organization ownership mismatch", status=403, code="permission_denied")
    return target


def inspect_organization_profile(service, target_id, recipient):
    target = organization_target(service, target_id, recipient)
    with service.task_store.publication_lock():
        fingerprint = content_fingerprint(target)
        try:
            baseline = json.loads((target / BASELINE).read_text())["fingerprint"]
        except (OSError, ValueError, KeyError):
            baseline = ""
        return {
            "fingerprint": fingerprint,
            "baseline_known": bool(baseline),
            "locally_modified": bool(baseline and baseline != fingerprint),
        }


@contextmanager
def idle_profile(service, target_id):
    manager = getattr(service, "agent_manager", None)
    if manager is None:
        yield
        return
    # Run admission marks activity under this same registry lock.
    with manager._registry_lock:
        active = manager.active_agent_ids() | service.active_kanban_agents()
        if target_id in active:
            raise StoreError("Stop the active run before updating", status=409, code="agent_busy")
        yield


def organization_refresh_receipt(service, target_id, recipient, operation_id, digest):
    service.repository._id(operation_id, "refresh operation id")
    organization_target(service, target_id, recipient)
    key = hashlib.sha256((recipient + "\x00" + operation_id).encode()).hexdigest()
    journal_path = (
        service.repository.data_dir / "snapshots" / target_id / ("refresh-" + key) / "refresh.json"
    )
    descriptor = os.open(
        service.repository.data_dir / ".organization-refresh.lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if not journal_path.exists():
            return {"state": "missing"}
        journal = json.loads(journal_path.read_text())
        operation = journal["operation"]
        if operation["recipient"] != recipient or operation["digest"] != digest:
            raise StoreError("refresh operation conflicts", status=409, code="clone_conflict")
        return {
            "state": journal["state"],
            "agent_id_mappings": {operation["source_id"]: target_id},
            "sha256": digest,
        }
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _rollback(target, backup, moves):
    for name, existed in reversed(moves):
        current = target / name
        if existed:
            if (backup / name).exists():
                _remove(current)
                os.replace(backup / name, current)
        else:
            _remove(current)


def refresh_organization_profile(
    service,
    archive,
    target_id,
    source_id,
    operation_id,
    digest,
    recipient,
    expected_fingerprint=None,
):
    service.repository._id(target_id, "agent id")
    service.repository._id(operation_id, "refresh operation id")
    target = service.repository.profile_path(target_id)
    if not target.is_dir() or target.is_symlink():
        raise StoreError("organization agent unavailable", code="invalid_bundle")
    try:
        owner = json.loads((target / ".community-profile-owner.json").read_text())
    except (OSError, ValueError) as error:
        raise StoreError("organization ownership unavailable", code="permission_denied") from error
    if not recipient.split("\x00")[2] or owner.get("organization_id") != recipient.split("\x00")[2]:
        raise StoreError("organization ownership mismatch", status=403, code="permission_denied")
    operation = {
        "target_id": target_id,
        "source_id": source_id,
        "operation_id": operation_id,
        "digest": digest,
        "recipient": recipient,
    }
    key = hashlib.sha256((recipient + "\x00" + operation_id).encode()).hexdigest()
    backup = service.repository.data_dir / "snapshots" / target_id / ("refresh-" + key)
    backup.mkdir(parents=True, exist_ok=True)
    journal_path = backup / "refresh.json"
    descriptor = os.open(
        service.repository.data_dir / ".organization-refresh.lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if journal_path.exists():
            journal = json.loads(journal_path.read_text())
            if journal["operation"] != operation:
                raise StoreError("refresh operation conflicts", status=409, code="clone_conflict")
            if journal["state"] == "completed":
                return {"agent_id_mappings": {source_id: target_id}, "sha256": digest}
            with service.task_store.publication_lock(), idle_profile(service, target_id):
                _rollback(target, backup, journal["moves"])
                _remove(service.repository.profile_path(journal["staged_id"]))
        report = service.apply_shareable_file(
            archive,
            operation_id=operation_id,
            digest=digest,
            recipient=recipient,
            organization=True,
        )
        staged = service.repository.profile_path(report["agent_id_mappings"][source_id])
        if staged == target:
            raise StoreError("refresh target conflicts", status=409, code="clone_conflict")
        journal = {
            "operation": operation,
            "state": "applying",
            "staged_id": staged.name,
            "moves": [],
        }
        service.repository.atomic_json(journal_path, journal)
        try:
            with service.task_store.publication_lock(), idle_profile(service, target_id):
                try:
                    if expected_fingerprint and content_fingerprint(target) != expected_fingerprint:
                        raise StoreError(
                            "Agent changed after preview", status=409, code="target_changed"
                        )
                    for name in (*CONTENT_NAMES, BASELINE):
                        previous, incoming = target / name, staged / name
                        if previous.is_symlink() or incoming.is_symlink():
                            raise StoreError("unsafe refresh path", code="invalid_bundle")
                        existed = previous.exists()
                        journal["moves"].append((name, existed))
                        service.repository.atomic_json(journal_path, journal)
                        if existed:
                            os.replace(previous, backup / name)
                        if incoming.exists():
                            os.replace(incoming, previous)
                    service._reset_imported_identity(
                        target, source_id=staged.name, target_id=target_id
                    )
                    save_content_baseline(service.repository, target)
                    journal["state"] = "completed"
                    service.repository.atomic_json(journal_path, journal)
                except Exception:
                    _rollback(target, backup, journal["moves"])
                    journal["moves"] = []
                    service.repository.atomic_json(journal_path, journal)
                    raise
        finally:
            shutil.rmtree(staged, ignore_errors=True)
        return {"agent_id_mappings": {source_id: target_id}, "sha256": digest}
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _validate_task_bundle_recipient(recipient: str) -> tuple[str, str, str]:
    parts = recipient.split("\x00")
    if len(recipient) > 512 or len(parts) != 3 or not parts[0] or not parts[2]:
        raise StoreError(
            "verified organization recipient required", status=403, code="permission_denied"
        )
    return parts[0], parts[1], parts[2]


def _next_available_id(candidate: str, digest: str, exists_fn) -> tuple[str, bool]:
    base = candidate.strip()[:80]
    if not exists_fn(base):
        return base, False
    short = digest[:8] if digest else "copy"
    stemmed = f"{base[:64]}-{short}"
    if not exists_fn(stemmed):
        return stemmed, True
    counter = 1
    while True:
        alt = f"{base[:56]}-{short}-{counter}"
        if not exists_fn(alt):
            return alt, True
        counter += 1


def export_organization_task_bundle(
    service,
    team_id: str,
    target: Path,
    *,
    owner,
) -> dict[str, object]:
    """Export one clean team plus all attached non-coordinator agents without secrets/memory."""
    if not str(getattr(owner, "subject", "") or "").strip():
        raise StoreError("verified owner required", status=403, code="permission_denied")
    team_id = service.repository._id(team_id, "team id")
    team = service.repository.get_team(team_id)
    agent_ids = team_bundled_agent_ids(team)

    secrets = service._known_secret_values()
    excluded_paths: list[str] = []
    entries: list[tuple[str, Path, Path]] = []
    agents_meta: list[dict[str, object]] = []

    for agent_id in agent_ids:
        service.repository._id(agent_id, "agent id")
        profile = service.repository.profile_path(agent_id)
        if not profile.is_dir() or profile.is_symlink():
            raise StoreError(
                f"attached agent not found: {agent_id}", status=404, code="agent_not_found"
            )
        secrets.update(service._credential_values(profile))
        meta = service._metadata(profile, agent_id)
        agents_meta.append(
            {
                key: value
                for key, value in meta.items()
                if key in {"id", "name", "display_name", "title"}
            }
        )
        for item in sorted(profile.rglob("*")):
            if item.is_symlink():
                raise StoreError("agent contains a symlink", status=422, code="bundle_rejected")
            relative = item.relative_to(profile)
            if item.is_dir():
                continue
            if not item.is_file() or item.stat().st_nlink != 1:
                raise StoreError(
                    "agent contains unsupported profile content",
                    status=422,
                    code="bundle_rejected",
                )
            if service._shareable_excluded(relative) or service._organization_excluded(relative):
                excluded_paths.append(f"profiles/{agent_id}/{relative.as_posix()}")
                continue
            if relative.as_posix() == BASELINE:
                excluded_paths.append(f"profiles/{agent_id}/{relative.as_posix()}")
                continue
            entries.append((f"profiles/{agent_id}/{relative.as_posix()}", item, profile))

    team_payload = canonical_team_bundle_payload(team)
    team_yaml = yaml.safe_dump(team_payload, sort_keys=False, allow_unicode=True).encode("utf-8")
    bundle_digest = compute_task_bundle_digest(
        team, portability=service, repository=service.repository
    )
    created_at = datetime.now(timezone.utc).isoformat()
    manifest: dict[str, object] = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "snapshot_kind": TASK_BUNDLE_SNAPSHOT_KIND,
        "source_version": "0.2.0",
        "created_at": created_at,
        "team": {"id": team_id, "name": str(team.get("name") or team_id)},
        "teams": [{"id": team_id, "name": str(team.get("name") or team_id)}],
        "agents": agents_meta,
        "included": ["team_definition", "agent_profiles"],
        "required_capabilities": [],
        "required_environment": [],
        "credentials_included": False,
        "bundle_digest": bundle_digest,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    checksums: dict[str, dict[str, object]] = {}
    with ZipFile(target, "w", allowZip64=True) as archive:
        for name, source, profile in sorted(entries, key=lambda row: row[0]):
            if source.name == "config.yaml" and source.parent == profile:
                config_bytes = sanitize_organization_config_bytes(source, service)
                checksums[name] = service._write_zip_payload(archive, name, config_bytes, secrets)
            elif source.name == "agent.json" and source.parent == profile:
                try:
                    raw_meta = json.loads(source.read_text(encoding="utf-8"))
                except (OSError, ValueError) as error:
                    raise StoreError(
                        "agent metadata is invalid", status=422, code="bundle_rejected"
                    ) from error
                if not isinstance(raw_meta, dict):
                    raise StoreError(
                        "agent metadata is invalid", status=422, code="bundle_rejected"
                    )
                allow_meta = {
                    k: v
                    for k, v in raw_meta.items()
                    if k in {"name", "profile_name", "display_name", "title", "description"}
                }
                checksums[name] = service._write_zip_payload(
                    archive, name, json.dumps(allow_meta).encode("utf-8"), set()
                )
            else:
                checksums[name] = service._write_zip_file(archive, name, source, secrets)
        checksums[f"teams/{team_id}.yaml"] = service._write_zip_payload(
            archive, f"teams/{team_id}.yaml", team_yaml, secrets
        )
        manifest["file_inventory"] = dict(sorted(checksums.items()))
        manifest["excluded_paths"] = sorted(set(excluded_paths))
        manifest_payload = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
        checksums["manifest.json"] = service._write_zip_payload(
            archive, "manifest.json", manifest_payload, set()
        )
        archive.writestr("checksums.json", json.dumps(checksums, indent=2) + "\n")
        service._archive_files(archive, max_files=MAX_SHAREABLE_FILES)

    size = target.stat().st_size
    sha256 = service._hash_file(target)
    return {
        "sha256": sha256,
        "size": size,
        "bundle_digest": bundle_digest,
        "inventory": {
            "snapshot_kind": TASK_BUNDLE_SNAPSHOT_KIND,
            "file_count": len(checksums) + 1,
            "compressed_size_bytes": size,
            "bundle_digest": bundle_digest,
            "excluded_paths": manifest["excluded_paths"],
        },
    }


def _validated_task_bundle_archive(
    service, path: Path, *, digest: str | None = None
) -> tuple[dict, dict, list[str], list[str]]:
    if digest is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or service._hash_file(path) != digest:
            raise StoreError("task bundle digest mismatch", status=422, code="bundle_rejected")
    try:
        archive, files, _ = service._validated_archive_file(path, max_files=MAX_SHAREABLE_FILES)
    except StoreError as error:
        raise StoreError(str(error), status=422, code="bundle_rejected") from error

    with archive:
        manifest = json.loads(archive.read("manifest.json"))
        checksums = json.loads(archive.read("checksums.json"))
        if manifest.get("snapshot_kind") != TASK_BUNDLE_SNAPSHOT_KIND:
            raise StoreError("not an organization task bundle", status=422, code="bundle_rejected")
        team_meta = manifest.get("team")
        agents_meta = manifest.get("agents")
        if (
            not isinstance(team_meta, dict)
            or not isinstance(agents_meta, list)
            or not isinstance(manifest.get("file_inventory"), dict)
            or not isinstance(manifest.get("excluded_paths"), list)
        ):
            raise StoreError("task bundle manifest is invalid", status=422, code="bundle_rejected")
        src_team_id = str(team_meta.get("id") or "").strip()
        if not _SAFE_SEGMENT.fullmatch(src_team_id):
            raise StoreError("task bundle team id is invalid", status=422, code="bundle_rejected")
        team_entry = f"teams/{src_team_id}.yaml"
        if team_entry not in files:
            raise StoreError("task definition missing in bundle", status=422, code="bundle_rejected")

        agent_ids: list[str] = []
        seen_agents: set[str] = set()
        for entry in agents_meta:
            if not isinstance(entry, dict):
                raise StoreError("agent entry is invalid", status=422, code="bundle_rejected")
            aid = str(entry.get("id") or "").strip()
            if not _SAFE_SEGMENT.fullmatch(aid) or aid == BIG_BROTHER_AGENT_ID or aid in seen_agents:
                raise StoreError("bundled agent id is invalid", status=422, code="bundle_rejected")
            seen_agents.add(aid)
            agent_ids.append(aid)

        expected_prefixes = tuple(f"profiles/{aid}/" for aid in agent_ids)
        inventory_names: dict[str, dict] = {}
        for name in files:
            if name in {"manifest.json", "checksums.json"}:
                continue
            inventory_names[name] = checksums[name]
            if name == team_entry:
                continue
            matched = next((p for p in expected_prefixes if name.startswith(p)), None)
            if not matched:
                raise StoreError(
                    f"unexpected bundle path: {name}", status=422, code="bundle_rejected"
                )
            rel = Path(name[len(matched) :])
            if (
                service._shareable_excluded(rel)
                or service._organization_excluded(rel)
                or rel.as_posix() == BASELINE
            ):
                raise StoreError(
                    f"bundle contains prohibited state: {name}", status=422, code="bundle_rejected"
                )

        if manifest["file_inventory"] != inventory_names:
            raise StoreError("bundle inventory mismatch", status=422, code="bundle_rejected")

        for aid in agent_ids:
            cfg_name = f"profiles/{aid}/config.yaml"
            if cfg_name in files:
                try:
                    config = yaml.safe_load(archive.read(cfg_name)) or {}
                except yaml.YAMLError as error:
                    raise StoreError(
                        "invalid agent config yaml", status=422, code="bundle_rejected"
                    ) from error
                if not isinstance(config, dict) or service._sanitize_value(config) != config:
                    raise StoreError(
                        "bundle contains secret config values", status=422, code="bundle_rejected"
                    )
                if "providers" in config or "fallback_providers" in config or "mcp_servers" in config:
                    raise StoreError(
                        "bundle contains provider authority", status=422, code="bundle_rejected"
                    )
                model = config.get("model")
                if isinstance(model, dict) and any(
                    key in model for key in ("base_url", "assignment_id", "api_key")
                ):
                    raise StoreError(
                        "bundle contains router authority", status=422, code="bundle_rejected"
                    )

        try:
            team_doc = yaml.safe_load(archive.read(team_entry))
        except yaml.YAMLError as error:
            raise StoreError("invalid team yaml", status=422, code="bundle_rejected") from error
        if not isinstance(team_doc, dict):
            raise StoreError("team definition must be a mapping", status=422, code="bundle_rejected")

        profile_files = [
            name for name in sorted(files) if name.startswith("profiles/")
        ]
        return manifest, team_doc, agent_ids, profile_files


def inspect_organization_task_bundle(
    service,
    path: Path,
    *,
    digest: str | None = None,
) -> dict[str, object]:
    """Validate an organization-task-bundle-v1 ZIP and preview ID collision remaps."""
    computed_digest = digest or service._hash_file(path)
    manifest, team_doc, agent_ids, _ = _validated_task_bundle_archive(
        service, path, digest=computed_digest
    )
    src_team_id = str(manifest["team"]["id"])
    remapped_team_id, team_collision = _next_available_id(
        src_team_id,
        computed_digest,
        lambda cand: (service.repository.teams_root / f"{cand}.yaml").exists(),
    )
    remapped_agents: dict[str, str] = {}
    colliding_agents: list[str] = []
    for aid in agent_ids:
        target_id, collided = _next_available_id(
            aid,
            computed_digest,
            lambda cand: service.repository.profile_path(cand).exists(),
        )
        remapped_agents[aid] = target_id
        if collided:
            colliding_agents.append(aid)
    return {
        "valid": True,
        "snapshot_kind": TASK_BUNDLE_SNAPSHOT_KIND,
        "team_id": src_team_id,
        "team_name": str(team_doc.get("name") or src_team_id),
        "agent_ids": agent_ids,
        "collisions": {"team": team_collision, "agents": colliding_agents},
        "remapped_team_id": remapped_team_id,
        "remapped_agents": remapped_agents,
        "bundle_digest": str(manifest.get("bundle_digest") or ""),
    }


def _rewrite_team_bundle_references(
    team_doc: dict,
    *,
    target_team_id: str,
    agent_mappings: dict[str, str],
    department_id: str,
) -> dict:
    updated = dict(team_doc)
    now_iso = datetime.now(timezone.utc).isoformat()
    updated["id"] = target_team_id
    updated["department_id"] = department_id.strip() or None
    updated["folder_id"] = None
    updated.setdefault("created_at", now_iso)
    updated["updated_at"] = now_iso

    def remap(raw: object) -> str:
        text = str(raw or "").strip()
        if not text or text == BIG_BROTHER_AGENT_ID:
            return text
        return agent_mappings.get(text, text)

    if updated.get("orchestrator_id"):
        updated["orchestrator_id"] = remap(updated["orchestrator_id"])
    if updated.get("synthesis_agent_id"):
        updated["synthesis_agent_id"] = remap(updated["synthesis_agent_id"])

    members = []
    for item in updated.get("members", []) or []:
        if isinstance(item, dict):
            copied = dict(item)
            copied["agent_id"] = remap(copied.get("agent_id"))
            copied.pop("external_agent", None)
            members.append(copied)
    updated["members"] = members

    workflow = []
    for step in updated.get("workflow", []) or []:
        if isinstance(step, dict):
            copied = dict(step)
            if copied.get("agent_id"):
                copied["agent_id"] = remap(copied.get("agent_id"))
            workflow.append(copied)
    updated["workflow"] = workflow
    return updated


def import_organization_task_bundle(
    service,
    path: Path,
    *,
    operation_id: str,
    digest: str,
    recipient: str,
    department_id: str = "",
) -> dict[str, object]:
    """Atomically install one clean team and its attached agents into an Org VM."""
    subject, tenant_id, org_id = _validate_task_bundle_recipient(recipient)
    service.repository._id(operation_id, "operation id")
    receipt_key = hashlib.sha256((recipient + "\x00" + operation_id).encode()).hexdigest()
    receipt_path = service.repository.data_dir / "snapshots" / "task-bundles" / f"{receipt_key}.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = service.repository.data_dir / ".organization-task-bundle.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if receipt.get("digest") != digest or receipt.get("department_id") != (
                department_id.strip() or None
            ):
                raise StoreError("task bundle operation conflicts", status=409, code="clone_conflict")
            return receipt["result"]

        manifest, team_doc, agent_ids, profile_files = _validated_task_bundle_archive(
            service, path, digest=digest
        )
        src_team_id = str(manifest["team"]["id"])
        op_salt = hashlib.sha256((operation_id + "\x00" + digest).encode()).hexdigest()
        target_team_id, _ = _next_available_id(
            src_team_id,
            op_salt,
            lambda cand: (service.repository.teams_root / f"{cand}.yaml").exists(),
        )
        agent_mappings: dict[str, str] = {}
        for aid in agent_ids:
            dst_aid, _ = _next_available_id(
                aid,
                op_salt,
                lambda cand: cand in agent_mappings.values()
                or service.repository.profile_path(cand).exists(),
            )
            agent_mappings[aid] = dst_aid

        created_dirs: list[Path] = []
        team_written = False
        try:
            for src_aid, dst_aid in agent_mappings.items():
                dst_dir = service.repository.profile_path(dst_aid)
                dst_dir.mkdir(parents=True, exist_ok=False)
                created_dirs.append(dst_dir)

            with ZipFile(path) as archive:
                for entry_name in profile_files:
                    parts = PurePosixPath(entry_name).parts
                    src_aid = parts[1]
                    rel_parts = parts[2:]
                    if not rel_parts:
                        continue
                    dst_dir = service.repository.profile_path(agent_mappings[src_aid])
                    out_file = dst_dir.joinpath(*rel_parts)
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    out_file.write_bytes(archive.read(entry_name))

            for src_aid, dst_aid in agent_mappings.items():
                dst_dir = service.repository.profile_path(dst_aid)
                service._reset_imported_identity(dst_dir, source_id=src_aid, target_id=dst_aid)
                service.repository.atomic_json(
                    dst_dir / ".community-profile-owner.json",
                    {"subject": subject, "tenant_id": tenant_id, "organization_id": org_id},
                )
                save_content_baseline(service.repository, dst_dir)

            rewritten_team = _rewrite_team_bundle_references(
                team_doc,
                target_team_id=target_team_id,
                agent_mappings=agent_mappings,
                department_id=department_id,
            )
            service.repository.put_team(rewritten_team)
            team_written = True

            result: dict[str, object] = {
                "team_id": target_team_id,
                "source_team_id": src_team_id,
                "department_id": rewritten_team.get("department_id"),
                "agent_id_mappings": agent_mappings,
                "bundle_digest": str(manifest.get("bundle_digest") or ""),
                "sha256": digest,
            }
            service.repository.atomic_json(
                receipt_path,
                {
                    "digest": digest,
                    "department_id": rewritten_team.get("department_id"),
                    "result": result,
                },
            )
            return result
        except Exception:
            if team_written:
                with suppress(Exception):
                    service.repository.delete_team(target_team_id)
            for created in reversed(created_dirs):
                shutil.rmtree(created, ignore_errors=True)
            raise
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
