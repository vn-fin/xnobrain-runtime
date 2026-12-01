"""Filesystem operations shared by a Personal room's API and native tools."""

import errno
import os
import shutil
import stat
import unicodedata
import uuid
from contextlib import ExitStack, contextmanager, suppress
from pathlib import PurePosixPath
from threading import RLock
from urllib.parse import unquote
from weakref import WeakValueDictionary

from .base import StoreError

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_TEMP_PREFIX = ".xno-room-tmp-"
_LOCKS = WeakValueDictionary()
_LOCKS_GUARD = RLock()
ROOM_TEXT_BYTES = 2 * 1024 * 1024


def room_path(value, *, root=False):
    if root and value in (None, "", "."):
        return ""
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > 4095
        or unquote(value) != value
        or unicodedata.normalize("NFC", value) != value
        or any(char in "\\∕⁄／" or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise StoreError("Invalid room workspace path", code="invalid_workspace_path")
    parts = value.split("/")
    if len(parts) > 32 or any(
        part in {"", ".", ".."} or part.startswith(_TEMP_PREFIX) or len(part.encode("utf-8")) > 255
        for part in parts
    ):
        raise StoreError("Invalid room workspace path", code="invalid_workspace_path")
    return value


def room_text(content):
    if not isinstance(content, str):
        raise StoreError("Room workspace content must be text", code="invalid_workspace_content")
    raw = content.encode("utf-8")
    if len(raw) > ROOM_TEXT_BYTES:
        raise StoreError(
            "Room workspace text file is too large", status=413, code="workspace_file_too_large"
        )
    return raw


@contextmanager
def workspace_errors():
    try:
        yield
    except FileExistsError as error:
        raise StoreError(
            "Destination already exists", status=409, code="destination_exists"
        ) from error
    except (FileNotFoundError, NotADirectoryError) as error:
        raise StoreError(
            "Room workspace path not found", status=404, code="workspace_path_not_found"
        ) from error
    except OSError as error:
        if error.errno in {errno.EACCES, errno.ELOOP, errno.EPERM}:
            raise StoreError(
                "Room workspace path is unavailable", status=403, code="invalid_workspace_path"
            ) from error
        raise StoreError(
            "Room workspace operation failed", status=500, code="workspace_unavailable"
        ) from error


def _kind(info):
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return "file"
    raise StoreError(
        "Room workspace path is unavailable", status=403, code="invalid_workspace_path"
    )


def _sync(directory):
    with suppress(OSError):
        os.fsync(directory)


class TeamRoomWorkspace:
    def __init__(self, base, scope):
        self.base = base
        self.scope = room_path(scope)
        self.root = base / self.scope
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(self.root, RLock())

    @contextmanager
    def _directory(self, path="", *, create=False):
        with ExitStack() as stack:
            directory = os.open(self.base, _DIRECTORY)
            stack.callback(os.close, directory)
            for name in (self.scope + (f"/{path}" if path else "")).split("/"):
                if create:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=directory)
                    except FileExistsError:
                        pass
                    else:
                        _sync(directory)
                directory = os.open(name, _DIRECTORY, dir_fd=directory)
                stack.callback(os.close, directory)
            yield directory

    @staticmethod
    def _split(path):
        parent, _, name = room_path(path).rpartition("/")
        return parent, name

    def list(self, path):
        path = room_path(path, root=True)
        entries = []
        with workspace_errors(), self._lock:
            try:
                with self._directory(path) as directory, os.scandir(directory) as listing:
                    for entry in listing:
                        try:
                            name = room_path(entry.name)
                            info = entry.stat(follow_symlinks=False)
                            kind = _kind(info)
                        except (StoreError, UnicodeError, FileNotFoundError):
                            continue
                        entries.append(
                            {
                                "name": name,
                                "path": f"{path}/{name}" if path else name,
                                "type": kind,
                                "size_bytes": info.st_size if kind == "file" else 0,
                                "can_write": True,
                            }
                        )
            except FileNotFoundError:
                if path:
                    raise
        return sorted(entries, key=lambda row: (row["type"] != "directory", row["name"]))

    def open_file(self, path):
        parent, name = self._split(path)
        with workspace_errors(), self._directory(parent) as directory:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if _kind(info) != "file":
                    raise FileNotFoundError(name)
                return os.fdopen(fd, "rb"), info.st_size
            except BaseException:
                os.close(fd)
                raise

    def mkdir(self, path):
        parent, name = self._split(path)
        with workspace_errors(), self._lock, self._directory(parent, create=True) as directory:
            os.mkdir(name, mode=0o700, dir_fd=directory)
            _sync(directory)

    def write(self, path, fill, *, create_only=False, guard=None):
        parent, name = self._split(path)
        with workspace_errors(), self._lock, self._directory(parent, create=True) as directory:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if create_only or _kind(info) != "file":
                    raise FileExistsError(name)
            temporary = _TEMP_PREFIX + uuid.uuid4().hex
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as output:
                    fill(output)
                    output.flush()
                    os.fsync(output.fileno())
                if guard is not None:
                    guard()
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                _sync(directory)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=directory)

    def rename(self, path, new_name):
        parent, name = self._split(path)
        new_name = room_path(new_name)
        if "/" in new_name:
            raise StoreError("New name must be one file name", code="invalid_workspace_path")
        with workspace_errors(), self._lock, self._directory(parent) as directory:
            kind = _kind(os.stat(name, dir_fd=directory, follow_symlinks=False))
            try:
                os.stat(new_name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(name, new_name, src_dir_fd=directory, dst_dir_fd=directory)
                _sync(directory)
            else:
                raise FileExistsError(new_name)
        return (PurePosixPath(path).with_name(new_name).as_posix(), kind)

    def delete(self, path):
        parent, name = self._split(path)
        with workspace_errors(), self._lock, self._directory(parent) as directory:
            if _kind(os.stat(name, dir_fd=directory, follow_symlinks=False)) == "directory":
                shutil.rmtree(name, dir_fd=directory)
            else:
                os.unlink(name, dir_fd=directory)
            _sync(directory)
