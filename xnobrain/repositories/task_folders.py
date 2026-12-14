"""Workspace-local task folder persistence in SQLite."""

from __future__ import annotations

import os
import sqlite3
import stat
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from .base import StoreError
from .runtime_update_gate import WorkspaceActivity


def fail(code: str, status: int) -> None:
    raise StoreError(code.replace("_", " "), status=status, code=code)


class TaskFoldersRepository:
    def __init__(self, files: Any) -> None:
        self.files = files
        self.path = files.data_dir / "task-folders.sqlite3"

    @contextmanager
    def database(self):
        with WorkspaceActivity(self.files.data_dir):
            with self._database() as db:
                yield db

    @contextmanager
    def _database(self):
        self.files.storage_mount.check()
        db = None
        try:
            if not self.files.data_dir.is_dir() or self.files.data_dir.is_symlink():
                fail("task_folders_storage_unavailable", 503)
            for suffix in ("", "-journal", "-wal", "-shm"):
                path = self.path.with_name(self.path.name + suffix)
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    fail("task_folders_storage_unavailable", 503)
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    fail("task_folders_storage_unavailable", 503)
            finally:
                os.close(descriptor)
            db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA busy_timeout=2000")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                fail("task_folders_schema_unsupported", 503)
            if version == 0:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS task_folders (
                        tenant_id TEXT NOT NULL,
                        owner_user_id TEXT NOT NULL,
                        id TEXT NOT NULL,
                        name TEXT NOT NULL CHECK(length(trim(name)) > 0),
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, owner_user_id, id)
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS task_folders_name_unique
                        ON task_folders(tenant_id, owner_user_id, lower(name));
                    PRAGMA user_version=1;
                    COMMIT;
                """)
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except (OSError, sqlite3.Error):
            fail("task_folders_storage_unavailable", 503)
        finally:
            if db is not None:
                db.close()

    def list_folders(self, scope: tuple[str, str]) -> list[dict[str, Any]]:
        if not self.path.exists() and not self.path.is_symlink():
            return []
        with self.database() as db:
            rows = db.execute(
                "SELECT id, name, sort_order, created_at, updated_at FROM task_folders "
                "WHERE tenant_id=? AND owner_user_id=? ORDER BY sort_order ASC, created_at ASC, id ASC",
                scope,
            ).fetchall()
            return [dict(row) for row in rows]

    def create_folder(
        self, scope: tuple[str, str], *, name: str, sort_order: int | None = None
    ) -> dict[str, Any]:
        with self.database() as db:
            conflict = db.execute(
                "SELECT 1 FROM task_folders WHERE tenant_id=? AND owner_user_id=? AND lower(name)=lower(?)",
                (*scope, name),
            ).fetchone()
            if conflict is not None:
                fail("task_folder_exists", 409)
            if sort_order is None:
                max_row = db.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) FROM task_folders WHERE tenant_id=? AND owner_user_id=?",
                    scope,
                ).fetchone()
                resolved_order = int(max_row[0]) + 1
            else:
                resolved_order = int(sort_order)
            folder_id = f"tfold_{uuid.uuid4().hex[:16]}"
            now = datetime.now(UTC).isoformat()
            db.execute(
                "INSERT INTO task_folders(tenant_id, owner_user_id, id, name, sort_order, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (*scope, folder_id, name, resolved_order, now, now),
            )
            return {
                "id": folder_id,
                "name": name,
                "sort_order": resolved_order,
                "created_at": now,
                "updated_at": now,
            }

    def update_folder(
        self,
        scope: tuple[str, str],
        folder_id: str,
        *,
        name: str | None = None,
        sort_order: int | None = None,
    ) -> dict[str, Any]:
        with self.database() as db:
            current = db.execute(
                "SELECT id, name, sort_order, created_at, updated_at FROM task_folders "
                "WHERE tenant_id=? AND owner_user_id=? AND id=?",
                (*scope, folder_id),
            ).fetchone()
            if current is None:
                fail("task_folder_not_found", 404)
            next_name = name if name is not None else current["name"]
            if name is not None and name.casefold() != str(current["name"]).casefold():
                conflict = db.execute(
                    "SELECT 1 FROM task_folders WHERE tenant_id=? AND owner_user_id=? "
                    "AND lower(name)=lower(?) AND id<>?",
                    (*scope, next_name, folder_id),
                ).fetchone()
                if conflict is not None:
                    fail("task_folder_exists", 409)
            next_order = int(sort_order) if sort_order is not None else int(current["sort_order"])
            now = datetime.now(UTC).isoformat()
            db.execute(
                "UPDATE task_folders SET name=?, sort_order=?, updated_at=? "
                "WHERE tenant_id=? AND owner_user_id=? AND id=?",
                (next_name, next_order, now, *scope, folder_id),
            )
            return {
                "id": current["id"],
                "name": next_name,
                "sort_order": next_order,
                "created_at": current["created_at"],
                "updated_at": now,
            }

    def delete_folder(self, scope: tuple[str, str], folder_id: str) -> str:
        with self.database() as db:
            cursor = db.execute(
                "DELETE FROM task_folders WHERE tenant_id=? AND owner_user_id=? AND id=?",
                (*scope, folder_id),
            )
            if cursor.rowcount == 0:
                fail("task_folder_not_found", 404)
            return folder_id
