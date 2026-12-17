"""Workspace-local workflow test-run snapshot persistence in SQLite."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from .base import StoreError


def _fail(code: str, status: int = 503) -> None:
    raise StoreError(code.replace("_", " "), status=status, code=code)


class TeamTestRunsRepository:
    """Persist and retrieve workflow test-run snapshots on the local runtime disk."""

    def __init__(self, files: Any) -> None:
        self.files = files
        self.path = files.data_dir / "workflow-test-runs.sqlite3"
        self._lock = threading.RLock()

    @contextmanager
    def _database(self, *, write: bool) -> Iterator[sqlite3.Connection | None]:
        storage_mount = getattr(self.files, "storage_mount", None)
        if storage_mount is not None:
            storage_mount.check()
        data_dir = self.files.data_dir
        if write and not data_dir.exists() and not data_dir.is_symlink():
            data_dir.mkdir(parents=True, exist_ok=True)
        if not data_dir.is_dir() or data_dir.is_symlink():
            _fail("test_run_storage_unavailable")
        if not write and not self.path.exists() and not self.path.is_symlink():
            yield None
            return
        for suffix in ("", "-journal", "-wal", "-shm"):
            candidate = self.path.with_name(self.path.name + suffix)
            if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
                _fail("test_run_storage_unavailable")
        if write:
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    _fail("test_run_storage_unavailable")
            finally:
                os.close(descriptor)

        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=2000")
            if write:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                _fail("test_run_schema_unsupported")
            if version == 0:
                if not write:
                    yield None
                    return
                db.executescript(
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS team_test_runs (
                        run_id TEXT PRIMARY KEY,
                        team_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        snapshot_json TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS team_test_runs_team_updated_idx
                        ON team_test_runs(team_id, updated_at DESC);
                    PRAGMA user_version=1;
                    COMMIT;
                    """
                )
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        except StoreError:
            if db is not None and db.in_transaction:
                db.rollback()
            raise
        except (OSError, sqlite3.Error) as error:
            if db is not None and db.in_transaction:
                db.rollback()
            raise StoreError(
                "test run storage unavailable",
                status=503,
                code="test_run_storage_unavailable",
            ) from error
        finally:
            if db is not None:
                db.close()

    def put_snapshot(self, snapshot: Mapping[str, Any], *, keep: int = 100) -> None:
        """Upsert one test-run snapshot and prune old terminal snapshots."""
        run_id = str(snapshot.get("test_run_id") or "").strip()
        team_id = str(snapshot.get("team_id") or "").strip()
        if not run_id or not team_id:
            return
        status = str(snapshot.get("status") or "pending").strip() or "pending"
        created_at = str(snapshot.get("created_at") or "").strip()
        updated_at = str(snapshot.get("updated_at") or created_at).strip()
        payload = json.dumps(dict(snapshot), ensure_ascii=False, separators=(",", ":"), default=str)

        with self._lock, self._database(write=True) as db:
            assert db is not None
            db.execute(
                """
                INSERT INTO team_test_runs (run_id, team_id, status, created_at, updated_at, snapshot_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    team_id = excluded.team_id,
                    status = excluded.status,
                    created_at = CASE WHEN team_test_runs.created_at = '' THEN excluded.created_at ELSE team_test_runs.created_at END,
                    updated_at = excluded.updated_at,
                    snapshot_json = excluded.snapshot_json
                """,
                (run_id, team_id, status, created_at, updated_at, payload),
            )
            if keep > 0:
                db.execute(
                    """
                    DELETE FROM team_test_runs
                    WHERE run_id IN (
                        SELECT run_id FROM team_test_runs
                        WHERE status IN ('completed', 'failed', 'cancelled')
                        ORDER BY updated_at DESC, created_at DESC, run_id DESC
                        LIMIT -1 OFFSET ?
                    )
                    """,
                    (int(keep),),
                )

    def get_snapshot(self, team_id: str, run_id: str) -> dict[str, Any] | None:
        """Return one persisted test-run snapshot if present, else None."""
        tid = str(team_id or "").strip()
        rid = str(run_id or "").strip()
        if not tid or not rid:
            return None
        with self._lock, self._database(write=False) as db:
            if db is None:
                return None
            row = db.execute(
                "SELECT snapshot_json FROM team_test_runs WHERE run_id = ? AND team_id = ?",
                (rid, tid),
            ).fetchone()
            if row is None:
                return None
            try:
                parsed = json.loads(str(row["snapshot_json"]))
            except (TypeError, ValueError):
                return None
            return parsed if isinstance(parsed, dict) else None

    def list_snapshots(self, team_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """List newest persisted test-run snapshots for one workflow team."""
        tid = str(team_id or "").strip()
        if not tid:
            return []
        capped = max(1, min(100, int(limit or 20)))
        with self._lock, self._database(write=False) as db:
            if db is None:
                return []
            rows = db.execute(
                """
                SELECT snapshot_json FROM team_test_runs
                WHERE team_id = ?
                ORDER BY updated_at DESC, created_at DESC, run_id DESC
                LIMIT ?
                """,
                (tid, capped),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    parsed = json.loads(str(row["snapshot_json"]))
                except (TypeError, ValueError):
                    continue
                if isinstance(parsed, dict):
                    out.append(parsed)
            return out
