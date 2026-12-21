from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from noyra.core import Database, EventStore, IdentityStore, database
from noyra.core.at_rest import BackupKeyring, EncryptedBackupManager
from noyra.core.memory_maintenance import PlanBoundary, acknowledge_full_plan, plan_boundary
from noyra.core.schema.memory_plan import MAX_PENDING
from noyra.core.types import content_hash
from noyra.mind import MemoryStore
from test_private_erasure import ConversationErasure, _private_message


def boundary(db: Database, subject: str = "owner") -> PlanBoundary:
    with db.read_transaction() as c:
        return plan_boundary(c, subject)


def add(db: Database, subject: str = "owner") -> str:
    IdentityStore(db).ensure(subject, content_hash(subject))
    event = EventStore(db).append(subject, "experience", "test", {})
    return (
        MemoryStore(db)
        .create(
            subject,
            "semantic",
            "sample",
            salience=0.4,
            confidence=0.8,
            source_event_ids=(event.event_id,),
        )
        .memory_id
    )


@pytest.mark.parametrize("version", [124, 125, 126])
def test_upgrade_and_reopen(tmp_path: Path, version: int) -> None:
    path = tmp_path / "db"
    with patch.object(database, "CURRENT_SCHEMA_VERSION", version):
        old = Database(path, strict_schema_contract=True)
        add(old)
        add(old)
        add(old, "other")
    db = Database(path, strict_schema_contract=True)
    first = boundary(db)
    assert first.rebuild_required and not first.pending
    assert first.generation != boundary(db, "other").generation
    assert boundary(Database(path, strict_schema_contract=True)) == first
    with (
        patch.object(database, "CURRENT_SCHEMA_VERSION", 126),
        pytest.raises(RuntimeError, match="newer than runtime"),
    ):
        Database(path)


def test_coalescing_rollback_and_stale_ack(tmp_path: Path) -> None:
    db = Database(tmp_path / "db")
    mid = add(db)
    add(db, "other")
    other = boundary(db, "other")
    first = boundary(db)
    assert first.pending == ((mid, first.sequence),)
    assert acknowledge_full_plan(db, first)
    store = MemoryStore(db)
    for i in range(3):
        store.recall("owner", "sample", context_type="test", context_id=str(i))
    recalled = boundary(db)
    assert not recalled.rebuild_required and len(recalled.pending) == 1
    with pytest.raises(ValueError), db.transaction() as c:
        c.execute("UPDATE memories SET salience=.6 WHERE memory_id=?", (mid,))
        raise ValueError
    assert boundary(db) == recalled
    store.revise(
        mid,
        content="different",
        salience=0.6,
        confidence=0.8,
        status="archived",
        reason="test",
        source_event_ids=store.source_event_ids(mid),
    )
    assert not acknowledge_full_plan(db, recalled)
    assert boundary(db).sequence > recalled.sequence and boundary(db, "other") == other
    assert acknowledge_full_plan(db, boundary(db))
    assert not boundary(db).pending


def test_capacity_never_accepts_a_pre_overflow_or_stale_rebuild(tmp_path: Path) -> None:
    db = Database(tmp_path / "db")
    mid = add(db)
    with db.transaction() as c:
        c.executemany(
            "INSERT INTO memory_plan_dirty VALUES('owner',?,1)",
            ((str(i),) for i in range(MAX_PENDING - 1)),
        )
    add(db)
    full = boundary(db)
    assert len(full.pending) == MAX_PENDING and full.rebuild_required
    with db.transaction() as c:
        c.execute("UPDATE memories SET salience=.5 WHERE memory_id=?", (mid,))
    assert not acknowledge_full_plan(db, full)
    assert acknowledge_full_plan(db, boundary(db))
    assert not boundary(db).rebuild_required


def test_interrupted_migration_and_retry(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with patch.object(database, "CURRENT_SCHEMA_VERSION", 126):
        old = Database(path, strict_schema_contract=True)
        add(old)
    execute = Database._execute_sql_script

    def stop(c: sqlite3.Connection, script: str) -> None:
        execute(c, script)
        if script == database.MIGRATIONS[127]:
            raise RuntimeError("interrupt 127")

    with (
        patch.object(Database, "_execute_sql_script", side_effect=stop),
        pytest.raises(RuntimeError, match="interrupt 127"),
    ):
        Database(path)
    old.assert_schema_contract()
    with old.connection() as c:
        assert not c.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_plan_state'"
        ).fetchone()
    assert boundary(Database(path, strict_schema_contract=True)).rebuild_required


def test_privacy_and_restore_rotate_only_disposable_state(tmp_path: Path) -> None:
    root = tmp_path / "current"
    db = Database(root / "noyra.sqlite3")
    window, _, event = _private_message(db)
    item = MemoryStore(db).create(
        "owner",
        "semantic",
        "private sample",
        salience=0.4,
        confidence=0.7,
        source_event_ids=(event,),
    )
    add(db, "other")
    other = boundary(db, "other")
    prior = boundary(db)
    keys = tmp_path / "keys"
    BackupKeyring.initialize(keys)
    manager = EncryptedBackupManager(root, keys)
    archive = tmp_path / "archive"
    manager.create(archive)
    erasure = ConversationErasure(db)
    cid = window["conversation_id"]
    erasure.request("owner", cid, expected_revision=1, confirmed=True)
    frozen = boundary(db)
    assert frozen.frozen and not frozen.pending and not acknowledge_full_plan(db, prior)
    assert erasure.run("owner", cid)["status"] == "completed"
    assert not boundary(db).pending and not boundary(db).frozen and boundary(db, "other") == other
    copy = Database(
        manager.restore(archive, tmp_path / "restored") / "noyra.sqlite3",
        initialize=False,
        strict_schema_contract=True,
    )
    for before in (prior, other):
        current = boundary(copy, before.subject_id)
        assert (
            current.rebuild_required
            and not current.pending
            and current.generation != before.generation
        )
        assert not acknowledge_full_plan(copy, before)
    assert MemoryStore(copy).get(item.memory_id).status == "archived"


def test_restore_fails_before_publication_on_missing_tracker(tmp_path: Path) -> None:
    from noyra.core.errors import SchemaContractError

    root = tmp_path / "source"
    db = Database(root / "noyra.sqlite3")
    add(db)
    with db.transaction() as c:
        c.execute("DROP TRIGGER track_memories_update")
    keys = tmp_path / "keys"
    BackupKeyring.initialize(keys)
    manager = EncryptedBackupManager(root, keys)
    archive = tmp_path / "bad.noyra-backup"
    manager.create(archive)
    target = tmp_path / "unpublished"
    with pytest.raises(SchemaContractError):
        manager.restore(archive, target)
    assert not target.exists() and archive.is_file()


def test_failed_reset_cannot_publish_or_damage_original(tmp_path: Path) -> None:
    root = tmp_path / "source"
    db = Database(root / "noyra.sqlite3")
    add(db)
    prior = boundary(db)
    keys = tmp_path / "keys"
    BackupKeyring.initialize(keys)
    manager = EncryptedBackupManager(root, keys)
    archive = tmp_path / "sample.noyra-backup"
    manager.create(archive)
    target = tmp_path / "target"
    with (
        patch(
            "noyra.core.memory_maintenance.invalidate_restored_plans", side_effect=InterruptedError
        ),
        pytest.raises(InterruptedError),
    ):
        manager.restore(archive, target)
    assert not target.exists() and boundary(db) == prior
    restored = Database(
        manager.restore(archive, target) / "noyra.sqlite3",
        initialize=False,
        strict_schema_contract=True,
    )
    assert boundary(restored).generation != prior.generation
    assert not boundary(restored).pending


def test_receipt_upgrade_preserves_v127_after_interruption(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with patch.object(database, "CURRENT_SCHEMA_VERSION", 127):
        old = Database(path, strict_schema_contract=True)
        add(old)
        before = boundary(old)
    execute = Database._execute_sql_script

    def interrupt(c: sqlite3.Connection, script: str) -> None:
        execute(c, script)
        if script == database.MIGRATIONS[128]:
            raise RuntimeError("interrupt 128")

    with (
        patch.object(Database, "_execute_sql_script", side_effect=interrupt),
        pytest.raises(RuntimeError, match="interrupt 128"),
    ):
        Database(path)
    old.assert_schema_contract()
    assert boundary(Database(path, strict_schema_contract=True)) == before


def test_receipt_upgrade_preserves_v128_after_interruption(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with patch.object(database, "CURRENT_SCHEMA_VERSION", 128):
        old = Database(path, strict_schema_contract=True)
        add(old)
        before = boundary(old)
    execute = Database._execute_sql_script

    def interrupt(c: sqlite3.Connection, script: str) -> None:
        execute(c, script)
        if script == database.MIGRATIONS[129]:
            raise RuntimeError("interrupt 129")

    with (
        patch.object(Database, "_execute_sql_script", side_effect=interrupt),
        pytest.raises(RuntimeError, match="interrupt 129"),
    ):
        Database(path)
    old.assert_schema_contract()
    assert boundary(Database(path, strict_schema_contract=True)) == before


def test_receipt_upgrade_preserves_v129_after_interruption(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with patch.object(database, "CURRENT_SCHEMA_VERSION", 129):
        old = Database(path, strict_schema_contract=True)
        add(old)
        before = boundary(old)
    execute = Database._execute_sql_script

    def interrupt(c: sqlite3.Connection, script: str) -> None:
        execute(c, script)
        if script == database.MIGRATIONS[130]:
            raise RuntimeError("interrupt 130")

    with (
        patch.object(Database, "_execute_sql_script", side_effect=interrupt),
        pytest.raises(RuntimeError, match="interrupt 130"),
    ):
        Database(path)
    old.assert_schema_contract()
    assert boundary(Database(path, strict_schema_contract=True)) == before


def test_receipt_upgrade_preserves_v130_after_interruption(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with patch.object(database, "CURRENT_SCHEMA_VERSION", 130):
        old = Database(path, strict_schema_contract=True)
        add(old)
        before = boundary(old)
    execute = Database._execute_sql_script

    def interrupt(c: sqlite3.Connection, script: str) -> None:
        execute(c, script)
        if script == database.MIGRATIONS[131]:
            raise RuntimeError("interrupt 131")

    with (
        patch.object(Database, "_execute_sql_script", side_effect=interrupt),
        pytest.raises(RuntimeError, match="interrupt 131"),
    ):
        Database(path)
    old.assert_schema_contract()
    assert boundary(Database(path, strict_schema_contract=True)) == before


def test_memory_fence_is_monotone_independent_and_transactional(tmp_path: Path) -> None:
    db = Database(tmp_path / "db")
    add(db)
    with db.transaction() as c:

        def revision() -> int:
            return int(c.execute("SELECT revision FROM memory_write_fence").fetchone()[0])

        before = revision()
        assert before >= 2
        for sql in (
            "DELETE FROM memory_write_fence",
            "UPDATE memory_write_fence SET revision=0",
            "INSERT OR REPLACE INTO memory_write_fence VALUES(1,0)",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                c.execute(sql)
        c.execute("UPDATE memory_plan_state SET frozen=1")
        c.execute("SAVEPOINT test")
        c.execute("UPDATE memories SET salience=salience")
        assert revision() == before + 1
        c.execute("ROLLBACK TO test")
        assert revision() == before
        c.execute("RELEASE test")


def test_memory_pressure_handles_parent_limits_and_reclaimable_cache(tmp_path: Path) -> None:
    from noyra.core.memory_maintenance import memory_pressure

    proc = tmp_path / "proc"
    group = tmp_path / "groups"
    (proc / "self").mkdir(parents=True)
    (group / "service").mkdir(parents=True)
    with patch("noyra.core.memory_maintenance.sys.platform", "linux"):
        assert memory_pressure(proc, group) == "unknown"
        (proc / "self/cgroup").write_text("0::/service")
        (proc / "meminfo").write_text("MemAvailable: 500000 kB")
        (group / "service/memory.max").write_text("max")
        (group / "memory.max").write_text(str(2048 << 20))
        (group / "memory.current").write_text(str(2040 << 20))
        for reclaim, expected in [(512, "normal"), (128, "low"), (0, "critical")]:
            (group / "memory.stat").write_text(f"inactive_file {reclaim << 20}")
            assert memory_pressure(proc, group) == expected
        (group / "memory.stat").write_text("bad")
        assert memory_pressure(proc, group) == "normal"
