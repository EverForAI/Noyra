from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from noyra.core import Database, EventStore, IdentityStore
from noyra.core.at_rest import BackupKeyring, EncryptedBackupManager
from noyra.core.memory_maintenance import plan_boundary
from noyra.core.types import content_hash
from noyra.mind import MemoryConsolidator, MemoryStore, plan_pages
from noyra.mind.plan_pages import PlanPages, PlanUnavailable

linux = pytest.mark.skipif(sys.platform != "linux", reason="Linux directory descriptors")


def worker(root: Path) -> MemoryConsolidator:
    db = Database(root / "noyra.sqlite3")
    IdentityStore(db).ensure("owner", content_hash("owner"))
    e = EventStore(db).append("owner", "experience", "test", {})
    for text in ("first", "FIRST", "other"):
        MemoryStore(db).create(
            "owner", "semantic", text, salience=0.6, confidence=0.7, source_event_ids=(e.event_id,)
        )
    return MemoryConsolidator(
        db, "owner", incremental=True, protected_pages=True, interval_seconds=0
    )


def test_unverified_root_never_creates_files(tmp_path: Path) -> None:
    pages = PlanPages(tmp_path, "owner")
    try:
        assert pages.directory is None and not (tmp_path / "cache").exists()
        assert pages.db.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert pages.db.execute("PRAGMA max_page_count").fetchone()[0] == 16384
    finally:
        pages.close()


def test_full_private_cache_defers_without_losing_work(tmp_path: Path) -> None:
    w = worker(tmp_path)
    with w.database.read_transaction() as c:
        before = plan_boundary(c, "owner")
    with patch.object(plan_pages, "_MEMORY_PAGES", 2):
        assert w.run_due() is None
    assert w.latest() is None
    with w.database.read_transaction() as c:
        assert plan_boundary(c, "owner") == before
    with patch.object(w, "_new_plan", side_effect=AssertionError("retry loop")):
        assert w.run_due() is None
    with patch("noyra.mind.consolidation.time.monotonic", return_value=w._deferred_until + 1):
        assert w.run_due() == "memory_consolidation_committed"
    w.discard_plan()


def test_business_database_error_is_not_suppressed(tmp_path: Path) -> None:
    w = worker(tmp_path)
    with (
        patch.object(w, "_write_members", side_effect=sqlite3.OperationalError("primary failed")),
        pytest.raises(sqlite3.OperationalError, match="primary failed"),
    ):
        w.run_due()
    assert w.latest() is None and not w._deferred_until


@linux
def test_file_reuse_privacy_and_backup_boundary(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    w = worker(root)
    with patch.object(plan_pages, "_eligible", return_value=True):
        assert w.run_due() == "memory_consolidation_committed"
        base = w._baseline
        assert base and base.storage and base.storage.directory is not None
        folder = base.storage.folder
        assert folder.stat().st_mode & 0o777 == 0o700
        assert len(list(folder.glob("*.db"))) == 1
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in folder.iterdir())
        assert w.run_due() == "memory_consolidation_no_change" and w._baseline is base
        key = tmp_path / "keys.json"
        BackupKeyring.initialize(key)
        manager = EncryptedBackupManager(root, key)
        archive = tmp_path / "data.noyra-backup"
        manager.create(archive)
        assert not (manager.restore(archive, tmp_path / "restored") / "cache").exists()
        with w.database.transaction() as c:
            c.execute("UPDATE memory_plan_state SET frozen=1")
        assert w.run_due() is None and not list(folder.iterdir())


@linux
def test_exclusive_lock_other_subject_and_orphan(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    with patch.object(plan_pages, "_eligible", return_value=True):
        a = PlanPages(tmp_path, "one")
        b = PlanPages(tmp_path, "two")
        busy = PlanPages(tmp_path, "one")
        try:
            assert a.directory is not None and b.directory is not None and busy.directory is None
            assert a.folder != b.folder and list(a.folder.iterdir())
        finally:
            a.close()
            b.close()
            busy.close()
        orphan = a.folder / ("plan-" + "a" * 32 + ".db")
        orphan.touch(mode=0o600)
        reopened = PlanPages(tmp_path, "one")
        try:
            assert reopened.directory is not None and not orphan.exists()
        finally:
            reopened.close()


@linux
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "unknown", "permissions"])
def test_refuse_unsafe_cleanup(tmp_path: Path, kind: str) -> None:
    tmp_path.chmod(0o700)
    with patch.object(plan_pages, "_eligible", return_value=True):
        a = PlanPages(tmp_path, "one")
        assert a.directory is not None
        a.close()
        keep = tmp_path / "keep"
        keep.write_text("safe")
        keep.chmod(0o600)
        name = a.folder / ("plan-" + "b" * 32 + ".db")
        if kind == "symlink":
            name.symlink_to(keep)
        elif kind == "hardlink":
            os.link(keep, name)
        elif kind == "unknown":
            name = a.folder / "unrelated"
            name.touch()
        else:
            name.touch()
            name.chmod(0o644)
        b = PlanPages(tmp_path, "one")
        try:
            assert b.directory is None and name.exists() and keep.read_text() == "safe"
        finally:
            b.close()


@linux
def test_low_space_and_moved_directory(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    with patch.object(plan_pages, "_eligible", return_value=True):
        with patch.object(plan_pages, "_RESERVE", 1 << 60):
            unavailable = PlanPages(tmp_path, "one")
            assert unavailable.directory is None
            unavailable.close()
        pages = PlanPages(tmp_path, "one")
        assert pages.directory is not None
        try:
            pages.folder.rename(tmp_path / "moved")
            pages.folder.mkdir(mode=0o700)
            with pytest.raises(PlanUnavailable):
                pages.check()
        finally:
            pages.close()


@linux
def test_changed_file_and_crashed_writer(tmp_path: Path) -> None:
    import subprocess

    tmp_path.chmod(0o700)
    script = """
import os, sys
from pathlib import Path
from noyra.mind import plan_pages
plan_pages._eligible = lambda root: True
p = plan_pages.PlanPages(Path(sys.argv[1]), 'owner')
assert p.directory is not None
p.db.execute('CREATE TABLE example (id INTEGER)')
p.db.execute('INSERT INTO example VALUES(1)')
os._exit(37)
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)], timeout=60)
    assert result.returncode == 37
    orphan = next(tmp_path.rglob("plan-*.db"))
    with patch.object(plan_pages, "_eligible", return_value=True):
        pages = PlanPages(tmp_path, "owner")
        try:
            assert pages.directory is not None and not orphan.exists()
            (pages.folder / pages.filename).chmod(0o640)
            with pytest.raises(PlanUnavailable):
                pages.check()
            (pages.folder / pages.filename).chmod(0o600)
        finally:
            pages.close()
        assert not list(pages.folder.iterdir())
