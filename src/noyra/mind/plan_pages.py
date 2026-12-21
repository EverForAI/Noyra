"""Disposable SQLite pages. Only use the private cache of a verified Linux mount."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import sys
import uuid
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import Any, Literal

from noyra.core.at_rest import VolumeEncryptionProbe
from noyra.core.storage_mode import StorageMode, StorageUnavailableError, detect_storage_layout

_posix: Any = os  # Linux-only calls below are gated by _eligible.
_PAGE_BYTES = 4096
_FILE_PAGES = 49152
_MEMORY_PAGES = 16384
_RESERVE = 64 << 20
# Allow for a full rollback journal and sector/record overhead per writer.
_SLOT_BYTES = 2 * _FILE_PAGES * _PAGE_BYTES + (16 << 20)
_POOL_BYTES = 800 << 20
_MAX_FOLDERS = 256
_OWNED = re.compile(r"plan-[0-9a-f]{32}\.db(?:-journal)?")


class PlanUnavailable(RuntimeError):
    """A disposable plan failed, not the authoritative database."""


class _CacheCursor(sqlite3.Cursor):
    def fetchone(self) -> Any:
        try:
            return super().fetchone()
        except sqlite3.OperationalError as exc:
            raise PlanUnavailable("plan read failed") from exc

    def fetchmany(self, size: int | None = None) -> list[Any]:
        try:
            return super().fetchmany(self.arraysize if size is None else size)
        except sqlite3.OperationalError as exc:
            raise PlanUnavailable("plan read failed") from exc

    def __next__(self) -> Any:
        try:
            return super().__next__()
        except sqlite3.OperationalError as exc:
            raise PlanUnavailable("plan read failed") from exc


class _CacheConnection(sqlite3.Connection):
    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        try:
            return self.cursor(factory=_CacheCursor).execute(sql, parameters)
        except sqlite3.OperationalError as exc:
            raise PlanUnavailable("plan cache unavailable") from exc

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        try:
            return super().executemany(sql, parameters)
        except sqlite3.OperationalError as exc:
            raise PlanUnavailable("plan cache unavailable") from exc

    def __exit__(self, *args: Any) -> Literal[False]:
        try:
            return super().__exit__(*args)
        except sqlite3.OperationalError as exc:
            if args[1] is not None:
                raise args[1] from exc
            raise PlanUnavailable("plan commit failed") from exc

    def commit(self) -> None:
        try:
            super().commit()
        except sqlite3.OperationalError as exc:
            raise PlanUnavailable("plan cache commit failed") from exc


def _eligible(root: Path) -> bool:
    if sys.platform != "linux" or not root.is_mount():
        return False
    layout = detect_storage_layout(root)
    if not layout.runtime_ready or layout.mode != StorageMode.DEDICATED_MOUNT:
        return False
    probe = VolumeEncryptionProbe().probe(root, backend="auto", attestation_path=None)
    return probe.encrypted and probe.backend == "luks"


def _private_dir(stack: ExitStack, path: Path, device: int) -> int:
    if path.resolve(strict=True) != path:
        raise PlanUnavailable("unexpected cache path")
    fd = os.open(path, os.O_RDONLY | _posix.O_DIRECTORY | _posix.O_NOFOLLOW)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if (
        info.st_dev != device
        or info.st_uid != _posix.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise PlanUnavailable("unsafe cache directory")
    return fd


def _cleanup(directory: int) -> None:
    # Only a previously interrupted private plan may be removed. Validate
    # every entry before deleting anything, and never recurse into directories.
    with os.scandir(directory) as scan:
        entries: list[str] = []
        for entry in scan:
            if len(entries) >= 2:
                raise PlanUnavailable("unexpected plan cache entries")
            entries.append(entry.name)
    for name in entries:
        st = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (
            not _OWNED.fullmatch(name)
            or not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_uid != _posix.geteuid()
            or stat.S_IMODE(st.st_mode) != 0o600
        ):
            raise PlanUnavailable("unexpected plan cache entry")
    for name in entries:
        os.unlink(name, dir_fd=directory)
    if entries:
        os.fsync(directory)


def _admit(parent: int, folder: Path, device: int) -> None:
    # Called under the pool lock, before creating our subject directory. An exclusive
    # subject lock survives until cleanup; process death releases it automatically.
    import fcntl

    locks: Any = fcntl
    slots = 1
    count = 0
    existing = False
    with os.scandir(parent) as scan:
        for entry in scan:
            count += 1
            if count > _MAX_FOLDERS or not re.fullmatch(r"[0-9a-f]{64}", entry.name):
                raise PlanUnavailable("unexpected pool layout")
            if entry.name == folder.name:
                existing = True
                continue
            with ExitStack() as stack:
                fd = _private_dir(stack, folder.parent / entry.name, device)
                if not os.path.samestat(os.fstat(fd), entry.stat(follow_symlinks=False)):
                    raise PlanUnavailable("pool identity changed")
                try:
                    locks.flock(fd, locks.LOCK_EX | locks.LOCK_NB)
                except BlockingIOError:
                    slots += 1
                else:
                    _cleanup(fd)
    if not existing and count >= _MAX_FOLDERS:
        raise _BudgetExceeded
    space = _posix.fstatvfs(parent)
    if slots * _SLOT_BYTES > min(_POOL_BYTES, space.f_bavail * space.f_frsize - _RESERVE):
        raise _BudgetExceeded


class _BudgetExceeded(PlanUnavailable):
    pass


class PlanPages:
    def __init__(self, root: Path, subject: str):
        self.fallback_reason: str | None = None
        self.stack = ExitStack()
        self.directory: int | None = None
        self.identity: os.stat_result | None = None
        self.filename = ""
        self.root = root
        self.folder = root / "cache" / "memory-plans" / hashlib.sha256(subject.encode()).hexdigest()
        try:
            if not _eligible(root):
                self.fallback_reason = "unverified_mount"
                raise PlanUnavailable("unverified mount")
            self.db = self._open_file()
        except (OSError, StorageUnavailableError, PlanUnavailable, sqlite3.Error) as exc:
            self.fallback_reason = self.fallback_reason or (
                "pool_budget" if isinstance(exc, _BudgetExceeded) else "storage_unavailable"
            )
            self.close()
            self.directory = None
            try:
                try:
                    self.db = self._open_db(":memory:", _MEMORY_PAGES)
                except sqlite3.Error as exc:
                    raise PlanUnavailable("memory cache unavailable") from exc
            except BaseException:
                self.close()
                raise

    def _open_db(self, name: str, pages: int) -> sqlite3.Connection:
        db = sqlite3.connect(name, uri=True, check_same_thread=False, factory=_CacheConnection)
        self.stack.callback(db.close)
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA cache_size=-16384")
        db.execute(f"PRAGMA page_size={_PAGE_BYTES}")
        if db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] != pages:
            raise PlanUnavailable("cache page budget unavailable")
        return db

    def _open_file(self) -> sqlite3.Connection:
        import fcntl

        device = self.root.stat().st_dev
        parent = _private_dir(self.stack, self.root, device)
        for path in (self.folder.parent.parent, self.folder.parent):
            with suppress(FileExistsError):
                os.mkdir(path.name, 0o700, dir_fd=parent)
            parent = _private_dir(self.stack, path, device)
        locks: Any = fcntl
        locks.flock(parent, locks.LOCK_EX | locks.LOCK_NB)
        try:
            _admit(parent, self.folder, device)
            with suppress(FileExistsError):
                os.mkdir(self.folder.name, 0o700, dir_fd=parent)
            subject = _private_dir(self.stack, self.folder, device)
            locks.flock(subject, locks.LOCK_EX | locks.LOCK_NB)
            if not os.path.samestat(os.fstat(parent), self.folder.parent.lstat()):
                raise PlanUnavailable("pool replaced")
        finally:
            locks.flock(parent, locks.LOCK_UN)
        parent = subject
        _cleanup(parent)
        self.directory = parent
        self.check()
        self.stack.callback(_cleanup, parent)
        name = f"plan-{uuid.uuid4().hex}.db"
        fd = os.open(
            name, os.O_CREAT | os.O_EXCL | os.O_RDWR | _posix.O_NOFOLLOW, 0o600, dir_fd=parent
        )
        try:
            path = self.folder / name
            if not os.path.samestat(os.fstat(fd), path.lstat()):
                raise PlanUnavailable("plan identity changed")
            db = self._open_db(path.as_uri() + "?mode=rw", _FILE_PAGES)
            if not os.path.samestat(os.fstat(fd), path.lstat()):
                raise PlanUnavailable("plan identity changed")
            self.identity = os.fstat(fd)
            self.filename = name
            self.check()
            return db
        finally:
            os.close(fd)

    def check(self) -> None:
        if self.directory is None:
            return
        try:
            info = os.fstat(self.directory)
            if self.identity is not None:
                current = os.stat(self.filename, dir_fd=self.directory, follow_symlinks=False)
                if (
                    not os.path.samestat(self.identity, current)
                    or current.st_nlink != 1
                    or current.st_uid != _posix.geteuid()
                    or stat.S_IMODE(current.st_mode) != 0o600
                ):
                    raise PlanUnavailable("plan file changed")
            space = _posix.fstatvfs(self.directory)
            if (
                not os.path.samestat(info, self.folder.lstat())
                or self.folder.resolve() != self.folder
                or self.root.stat().st_dev != info.st_dev
                or stat.S_IMODE(info.st_mode) != 0o700
                or space.f_bavail * space.f_frsize < _RESERVE + _SLOT_BYTES
            ):
                raise PlanUnavailable("plan storage changed or low on space")
        except OSError as exc:
            raise PlanUnavailable("plan storage unavailable") from exc

    def close(self) -> None:
        with suppress(OSError, PlanUnavailable, sqlite3.Error):
            self.stack.close()
