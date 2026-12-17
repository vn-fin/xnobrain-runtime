"""Private durable execution input and dispatch journal; never a public DTO."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Mapping
from contextlib import contextmanager
from typing import Any

from .base import StoreError
from .custom_page_locks import acquire, release

_logger = logging.getLogger(__name__)

CREDENTIAL_PAYLOAD_KEYS = frozenset(
    {
        "read_grant",
        "step_mcp_grants",
        "mcp_grant",
        "_mcp_grant",
        "xno_data_grant",
        "_xno_data_grant",
    }
)


def _collect_credential_metadata(
    value: Any,
    *,
    step_ids: set[str],
    flags: dict[str, bool],
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            if key_str == "step_mcp_grants" and isinstance(item, Mapping):
                if item:
                    flags["requires_fresh_mcp_grants"] = True
                for step_id in item:
                    cleaned = str(step_id or "").strip()
                    if cleaned:
                        step_ids.add(cleaned)
                continue
            if key_str == "read_grant" and isinstance(item, str) and item.strip():
                flags["requires_fresh_read_grant"] = True
                continue
            if key_str == "required_mcp_step_ids" and isinstance(item, (list, tuple, set)):
                for step_id in item:
                    cleaned = str(step_id or "").strip()
                    if cleaned:
                        step_ids.add(cleaned)
            elif key_str == "requires_fresh_mcp_grants" and bool(item):
                flags["requires_fresh_mcp_grants"] = True
            elif key_str == "requires_fresh_read_grant" and bool(item):
                flags["requires_fresh_read_grant"] = True
            _collect_credential_metadata(item, step_ids=step_ids, flags=flags)
    elif isinstance(value, list):
        for elem in value:
            _collect_credential_metadata(elem, step_ids=step_ids, flags=flags)


def _strip_credentials_recursive(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key) in CREDENTIAL_PAYLOAD_KEYS:
                continue
            cleaned[str(key)] = _strip_credentials_recursive(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_credentials_recursive(elem) for elem in value]
    return value


def scrub_team_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a sanitized copy of a team queue payload with all credentials stripped."""
    if not isinstance(payload, Mapping):
        raise StoreError(
            "Invalid team admission payload", status=500, code="admission_payload_invalid"
        )
    step_ids: set[str] = set()
    flags = {
        "requires_fresh_mcp_grants": False,
        "requires_fresh_read_grant": False,
    }
    _collect_credential_metadata(payload, step_ids=step_ids, flags=flags)
    sanitized = _strip_credentials_recursive(payload)
    if not isinstance(sanitized, dict):
        raise StoreError(
            "Invalid team admission payload", status=500, code="admission_payload_invalid"
        )
    raw_ctx = sanitized.get("execution_context")
    if isinstance(raw_ctx, dict):
        persisted_ctx = {
            k: v
            for k, v in raw_ctx.items()
            if not k.startswith("_") or k in {"_require_result_review", "_has_external_actions"}
        }
        if step_ids:
            persisted_ctx["required_mcp_step_ids"] = sorted(step_ids)
            flags["requires_fresh_mcp_grants"] = True
        if flags["requires_fresh_mcp_grants"]:
            persisted_ctx["requires_fresh_mcp_grants"] = True
        if flags["requires_fresh_read_grant"]:
            persisted_ctx["requires_fresh_read_grant"] = True
        sanitized["execution_context"] = persisted_ctx
    elif step_ids or flags["requires_fresh_mcp_grants"] or flags["requires_fresh_read_grant"]:
        ctx_stub: dict[str, Any] = {}
        if step_ids:
            ctx_stub["required_mcp_step_ids"] = sorted(step_ids)
            flags["requires_fresh_mcp_grants"] = True
        if flags["requires_fresh_mcp_grants"]:
            ctx_stub["requires_fresh_mcp_grants"] = True
        if flags["requires_fresh_read_grant"]:
            ctx_stub["requires_fresh_read_grant"] = True
        sanitized["execution_context"] = ctx_stub
    return sanitized


def assert_no_persisted_credentials(value: Any, *, path: str = "$") -> None:
    """Fail closed before SQLite serialization if any structured credential field remains."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            if (
                key_str in CREDENTIAL_PAYLOAD_KEYS
                and item is not None
                and item != ""
                and item != {}
            ):
                raise StoreError(
                    "Refusing to persist raw credentials in admission queue",
                    status=500,
                    code="admission_credential_persistence_blocked",
                )
            assert_no_persisted_credentials(item, path=f"{path}.{key_str}")
    elif isinstance(value, list):
        for idx, elem in enumerate(value):
            assert_no_persisted_credentials(elem, path=f"{path}[{idx}]")


class AdmissionRepository:
    def team_fence(self, identifier):
        name = ".capacity-team-" + hashlib.sha256(identifier.encode()).hexdigest() + ".lock"
        return acquire(self.root, name, shared=False)

    def team_active(self, identifier):
        try:
            descriptor = self.team_fence(identifier)
        except StoreError:
            return True
        release(descriptor)
        return False

    def __init__(self, root):
        self.root = root
        self.path = root / "agent-run-admission.sqlite"
        root.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS native_roots (id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, admission TEXT NOT NULL, updated REAL NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS native_sources (id TEXT PRIMARY KEY, source_key TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS pending_runs ("
                "id TEXT PRIMARY KEY, agent TEXT NOT NULL, conversation TEXT NOT NULL, "
                "state TEXT NOT NULL, payload TEXT NOT NULL, admission TEXT NOT NULL, "
                "created REAL NOT NULL)"
            )

    @contextmanager
    def connection(self):
        if self.path.is_symlink():
            raise StoreError(
                "Unsafe admission storage", code="capacity_storage_unavailable", status=503
            )
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)
        db = sqlite3.connect(self.path, timeout=2)
        try:
            with db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA busy_timeout=2000")
                yield db
        finally:
            db.close()

    def enqueue(self, record, payload):
        assert_no_persisted_credentials(payload)
        encoded = json.dumps(payload, ensure_ascii=False)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT id FROM pending_runs WHERE id=?", (record["id"],)
            ).fetchone()
            if existing:
                return
            count = db.execute(
                "SELECT (SELECT count(*) FROM pending_runs WHERE state IN ('prepared','waiting','claiming'))"
                " + (SELECT count(*) FROM native_roots WHERE state IN ('waiting','claiming'))"
            ).fetchone()[0]
            if count >= 100:
                raise StoreError("Task queue is full", status=429, code="capacity_queue_full")
            try:
                db.execute(
                    "INSERT INTO pending_runs VALUES(?,?,?,'prepared',?,'{}',?)",
                    (
                        record["id"],
                        record["agent_id"],
                        record["conversation_id"],
                        encoded,
                        time.time(),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StoreError(
                    "Conversation already has a queued task",
                    status=409,
                    code="conversation_running",
                ) from error

    def pending(self):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM pending_runs ORDER BY created,id").fetchall()
        return [
            dict(row)
            | {"payload": json.loads(row["payload"]), "admission": json.loads(row["admission"])}
            for row in rows
        ]

    def update(self, identifier, state, admission):
        with self.connection() as db:
            db.execute(
                "UPDATE pending_runs SET state=?,admission=? WHERE id=?",
                (state, json.dumps(admission), identifier),
            )

    def remove(self, identifier):
        with self.connection() as db:
            db.execute("DELETE FROM pending_runs WHERE id=?", (identifier,))

    def native_get(self, identifier):
        with self.connection() as db:
            row = db.execute("SELECT * FROM native_roots WHERE id=?", (identifier,)).fetchone()
        return dict(row) | {"admission": json.loads(row["admission"])} if row else None

    def native_put(self, identifier, kind, state, admission, source_key=""):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM native_roots WHERE id=?", (identifier,)).fetchone():
                count = db.execute(
                    "SELECT (SELECT count(*) FROM pending_runs WHERE state IN ('prepared','waiting','claiming'))"
                    " + (SELECT count(*) FROM native_roots WHERE state IN ('waiting','claiming'))"
                ).fetchone()[0]
                if count >= 100:
                    raise StoreError("Task queue is full", status=429, code="capacity_queue_full")
            db.execute(
                "INSERT INTO native_roots VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,admission=excluded.admission,updated=excluded.updated",
                (identifier, kind, state, json.dumps(admission), time.time()),
            )
            if source_key:
                db.execute(
                    "INSERT OR IGNORE INTO native_sources VALUES(?,?)", (identifier, source_key)
                )

    def native_source(self, identifier):
        with self.connection() as db:
            row = db.execute(
                "SELECT source_key FROM native_sources WHERE id=?", (identifier,)
            ).fetchone()
        return row[0] if row else ""

    def native_pending(self):
        with self.connection() as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT id FROM native_roots WHERE state IN ('waiting','claiming','starting','running','finished','cancelled') ORDER BY updated LIMIT 200"
                )
            ]

    def contains(self, identifier):
        with self.connection() as db:
            return (
                db.execute("SELECT 1 FROM pending_runs WHERE id=?", (identifier,)).fetchone()
                is not None
            )

    def migrate_scrub_team_credentials(self) -> int:
        """Atomically scrub legacy raw credentials from queued team payloads before recovery."""
        updated_count = 0
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = db.execute(
                    "SELECT id, state, payload, admission, created FROM pending_runs ORDER BY created, id"
                ).fetchall()
                initial_count = len(rows)
                seen_ids: set[str] = set()
                for row in rows:
                    row_id = str(row["id"])
                    if row_id in seen_ids:
                        raise StoreError(
                            "Duplicate pending_runs id during credential migration",
                            status=500,
                            code="admission_migration_failed",
                        )
                    seen_ids.add(row_id)
                    try:
                        decoded = json.loads(row["payload"])
                    except (TypeError, ValueError) as exc:
                        _logger.error(
                            "Failed to decode pending_runs payload during credential migration",
                            extra={
                                "event": "run_admission_migration_failed",
                                "run_id": row_id,
                                "error_code": "invalid_json",
                            },
                        )
                        raise StoreError(
                            "Admission queue migration failed",
                            status=500,
                            code="admission_migration_failed",
                        ) from exc
                    if not isinstance(decoded, dict):
                        _logger.error(
                            "Invalid pending_runs payload shape during credential migration",
                            extra={
                                "event": "run_admission_migration_failed",
                                "run_id": row_id,
                                "error_code": "invalid_shape",
                            },
                        )
                        raise StoreError(
                            "Admission queue migration failed",
                            status=500,
                            code="admission_migration_failed",
                        )
                    if decoded.get("_kind") != "team":
                        continue
                    sanitized = scrub_team_payload(decoded)
                    assert_no_persisted_credentials(sanitized)
                    encoded = json.dumps(sanitized, ensure_ascii=False)
                    if encoded != row["payload"]:
                        db.execute(
                            "UPDATE pending_runs SET payload=? WHERE id=?",
                            (encoded, row_id),
                        )
                        updated_count += 1
                final_count = db.execute("SELECT count(*) FROM pending_runs").fetchone()[0]
                distinct_count = db.execute(
                    "SELECT count(DISTINCT id) FROM pending_runs"
                ).fetchone()[0]
                if final_count != initial_count or distinct_count != initial_count:
                    raise StoreError(
                        "Admission queue migration invariant violated",
                        status=500,
                        code="admission_migration_failed",
                    )
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
        return updated_count

    def is_waiting(self, identifier):
        with self.connection() as db:
            return (
                db.execute(
                    "SELECT 1 FROM pending_runs WHERE id=? AND state IN ('prepared','waiting','claiming')",
                    (identifier,),
                ).fetchone()
                is not None
            )
