from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch

import pytest

from noyra.core import Database, EventStore, IdentityStore
from noyra.core.errors import IntegrityError
from noyra.core.source_provenance import MAX_SOURCE_EVENT_IDS
from noyra.core.types import content_hash
from noyra.mind import MemoryConsolidator, MemoryStore
from noyra.mind.types import MemoryRecord


@dataclass
class Case:
    database: Database
    now: datetime
    subject: str = "M03-synthetic"

    def clock(self) -> str:
        return self.now.isoformat(timespec="milliseconds")

    def worker(self, *, interval: float = 60) -> MemoryConsolidator:
        return MemoryConsolidator(
            self.database, self.subject, clock=self.clock, interval_seconds=interval
        )

    def memory(self, text: str, *, salience: float = 0.5) -> MemoryRecord:
        event = EventStore(self.database).append(
            self.subject,
            "experience",
            "synthetic",
            {"text_hash": content_hash(text)},
            occurred_at=self.clock(),
        )
        return MemoryStore(self.database, clock=self.clock).create(
            self.subject,
            "semantic",
            text,
            salience=salience,
            confidence=0.8,
            source_event_ids=(event.event_id,),
        )


@pytest.fixture
def case(tmp_path: Path) -> Case:
    db = Database(tmp_path / "noyra.sqlite3")
    value = Case(db, datetime(2026, 11, 15, 12, tzinfo=UTC))
    IdentityStore(db).ensure(value.subject, content_hash("M03"))
    return value


@pytest.mark.parametrize("changed", [False, True])
def test_same_day_second_due_round_really_reviews_current_memory(case: Case, changed: bool) -> None:
    memory = case.memory("A useful synthetic memory.")
    store = MemoryStore(case.database, clock=case.clock)
    if changed:
        for index in range(3):
            store.recall(
                case.subject,
                "useful synthetic memory",
                context_type="synthetic",
                context_id=str(index),
            )
    worker = case.worker()
    expected = "memory_consolidation_committed" if changed else "memory_consolidation_no_change"
    assert worker.run_due() == expected
    first = worker.latest()
    assert first is not None
    first_salience = store.get(memory.memory_id).salience
    if not changed:
        case.memory("A newly available synthetic memory.")
    case.now += timedelta(seconds=60)
    assert case.worker().run_due() == expected
    history = store.consolidation_history(case.subject)
    assert len(history) == 2
    assert history[0].consolidation_id != first.consolidation_id
    assert history[0].reviewed_count == (1 if changed else 2)
    if changed:
        assert store.get(memory.memory_id).salience > first_salience
    store.verify_lifecycle_integrity(case.subject)


def snapshot(case: Case) -> dict[str, list[tuple[Any, ...]]]:
    with case.database.read_transaction() as connection:
        return {
            table: [
                tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            for table in (
                "memories",
                "memory_revisions",
                "memory_consolidation_runs",
                "memory_consolidation_members",
                "events",
                "event_chain_roots",
                "training_records",
            )
        }


def used_memory(case: Case) -> MemoryRecord:
    value = case.memory("A repeatedly useful synthetic memory.")
    store = MemoryStore(case.database, clock=case.clock)
    for index in range(3):
        store.recall(
            case.subject, "repeatedly useful", context_type="synthetic", context_id=str(index)
        )
    return value


def test_consolidation_preserves_full_source_list(case: Case) -> None:
    events = EventStore(case.database)
    sources = tuple(
        events.append(case.subject, "experience", "synthetic", {"sequence": index}).event_id
        for index in range(MAX_SOURCE_EVENT_IDS)
    )
    store = MemoryStore(case.database, clock=case.clock)
    value = store.create(
        case.subject,
        "semantic",
        "A repeatedly useful memory.",
        salience=0.5,
        confidence=0.8,
        source_event_ids=sources,
    )
    for index in range(3):
        store.recall(
            case.subject, "repeatedly useful", context_type="synthetic", context_id=str(index)
        )
    assert case.worker().run_due() == "memory_consolidation_committed"
    assert store.source_event_ids(value.memory_id) == sources
    assert store.consolidation_history(case.subject)[0].strengthened_memory_ids == (
        value.memory_id,
    )
    store.verify_lifecycle_integrity(case.subject)


def test_interval_boundary_restart_and_clock_rollback_do_not_repeat_writes(case: Case) -> None:
    case.memory("An interval anchor.")
    assert case.worker().run_due() == "memory_consolidation_no_change"
    before = snapshot(case)
    case.now += timedelta(seconds=59, milliseconds=999)
    for _ in range(3):
        assert case.worker().run_due() is None
    assert snapshot(case) == before
    case.now -= timedelta(days=1)
    assert case.worker().run_due() is None
    assert snapshot(case) == before
    case.now += timedelta(days=1, milliseconds=1)
    assert case.worker().run_due() == "memory_consolidation_no_change"
    assert len(MemoryStore(case.database).consolidation_history(case.subject)) == 2


def test_crossing_midnight_does_not_shorten_a_long_interval(case: Case) -> None:
    case.now = datetime(2026, 11, 15, 23, 59, tzinfo=UTC)
    assert case.worker(interval=86400).run_due() == "memory_consolidation_no_change"
    before = snapshot(case)
    case.now += timedelta(minutes=2)
    assert case.worker(interval=86400).run_due() is None
    assert snapshot(case) == before
    case.now += timedelta(days=1) - timedelta(minutes=2)
    assert case.worker(interval=86400).run_due() == "memory_consolidation_no_change"
    assert len(MemoryStore(case.database).consolidation_history(case.subject)) == 2


def test_timezone_representation_does_not_change_the_successor_identity(case: Case) -> None:
    assert case.worker().run_due() == "memory_consolidation_no_change"
    before = snapshot(case)
    case.now = case.now.astimezone(timezone(timedelta(hours=-12)))
    assert case.worker().run_due() is None
    assert snapshot(case) == before
    case.now += timedelta(seconds=60)
    assert case.worker().run_due() == "memory_consolidation_no_change"
    last = case.worker().latest()
    assert last is not None
    case.now = case.now.astimezone(UTC)
    assert case.worker().run_due() is None
    assert case.worker().latest() == last
    case.now += timedelta(seconds=60)
    assert case.worker().run_due() == "memory_consolidation_no_change"
    assert len(MemoryStore(case.database).consolidation_history(case.subject)) == 3


@pytest.mark.parametrize("has_previous", [False, True])
def test_parallel_workers_apply_one_successor_and_one_strengthening(
    case: Case, has_previous: bool
) -> None:
    if has_previous:
        assert case.worker().run_due() == "memory_consolidation_no_change"
        case.now += timedelta(seconds=60)
    memory = used_memory(case)
    barrier = Barrier(2)
    workers = [case.worker(), case.worker()]

    def run(worker: MemoryConsolidator) -> str | None:
        original = worker._candidates

        def candidates() -> Any:
            selected = original()
            barrier.wait(timeout=10)
            return selected

        with patch.object(worker, "_candidates", side_effect=candidates):
            return worker.run_due()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(run, worker) for worker in workers]
        results = [future.result(timeout=20) for future in futures]
    assert sorted(str(result) for result in results) == [
        "memory_consolidation_committed",
        "memory_consolidation_replayed",
    ]
    store = MemoryStore(case.database)
    assert len(store.consolidation_history(case.subject)) == (2 if has_previous else 1)
    assert len(store.revisions(memory.memory_id)) == 2
    assert store.get(memory.memory_id).salience == pytest.approx(0.56)
    store.verify_lifecycle_integrity(case.subject)
    EventStore(case.database).verify_chain(case.subject)


def test_failure_after_a_memory_revision_rolls_back_the_entire_round(case: Case) -> None:
    used_memory(case)
    worker = case.worker()
    before = snapshot(case)
    original = worker.memories._revise_connection

    def fail(*args: Any, **kwargs: Any) -> Any:
        original(*args, **kwargs)
        raise OSError("synthetic revision crash")

    with (
        patch.object(worker.memories, "_revise_connection", side_effect=fail),
        pytest.raises(OSError, match="synthetic revision crash"),
    ):
        worker.run_due()
    assert snapshot(case) == before
    assert case.worker().run_due() == "memory_consolidation_committed"
    assert len(MemoryStore(case.database).consolidation_history(case.subject)) == 1
    MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
    EventStore(case.database).verify_chain(case.subject)


def test_crash_after_commit_is_not_another_round_until_due(case: Case) -> None:
    memory = used_memory(case)
    worker = case.worker()
    original = worker._commit

    def fail(*args: Any, **kwargs: Any) -> Any:
        original(*args, **kwargs)
        raise RuntimeError("synthetic post-commit crash")

    with (
        patch.object(worker, "_commit", side_effect=fail),
        pytest.raises(RuntimeError, match="synthetic post-commit crash"),
    ):
        worker.run_due()
    before = snapshot(case)
    for _ in range(3):
        assert case.worker().run_due() is None
    assert snapshot(case) == before
    assert len(MemoryStore(case.database).revisions(memory.memory_id)) == 2
    case.now += timedelta(seconds=60)
    assert case.worker().run_due() == "memory_consolidation_committed"
    assert len(MemoryStore(case.database).revisions(memory.memory_id)) == 3


def test_legacy_daily_receipt_remains_unchanged_and_can_have_a_same_day_successor(
    case: Case,
) -> None:
    legacy_key = "memory-consolidation:2026-11-15"
    with case.database.transaction() as connection:
        connection.execute(
            "INSERT INTO memory_consolidation_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "mcon_legacy",
                case.subject,
                legacy_key,
                "no_change",
                0,
                "[]",
                "[]",
                "[]",
                "Synthetic legacy no-op",
                MemoryConsolidator._state_hash(
                    "no_change", 0, (), (), (), "Synthetic legacy no-op", case.clock()
                ),
                case.clock(),
            ),
        )
    with case.database.read_transaction() as connection:
        original = tuple(connection.execute("SELECT * FROM memory_consolidation_runs").fetchone())
    case.memory("A memory recorded after the legacy run.")
    assert case.worker().run_due() is None
    case.now += timedelta(seconds=60)
    assert case.worker().run_due() == "memory_consolidation_no_change"
    with case.database.read_transaction() as connection:
        assert (
            tuple(
                connection.execute(
                    "SELECT * FROM memory_consolidation_runs WHERE consolidation_id='mcon_legacy'"
                ).fetchone()
            )
            == original
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM memory_consolidation_runs").fetchone()[0] == 2
        )
    latest = case.worker().latest()
    assert latest is not None and latest.reviewed_count == 1
    MemoryStore(case.database).verify_lifecycle_integrity(case.subject)


def test_subjects_have_independent_initial_rounds(case: Case) -> None:
    assert case.worker().run_due() == "memory_consolidation_no_change"
    other = "M03-other-synthetic"
    IdentityStore(case.database).ensure(other, content_hash(other))
    worker = MemoryConsolidator(case.database, other, clock=case.clock, interval_seconds=60)
    assert worker.run_due() == "memory_consolidation_no_change"
    assert case.worker().run_due() is None
    assert worker.run_due() is None
    assert len(MemoryStore(case.database).consolidation_history(case.subject)) == 1
    assert len(MemoryStore(case.database).consolidation_history(other)) == 1


def test_latest_uses_commit_order_when_zero_interval_timestamps_tie(case: Case) -> None:
    worker = case.worker(interval=0)
    seen = []
    for _ in range(4):
        assert worker.run_due() == "memory_consolidation_no_change"
        latest = worker.latest()
        assert latest is not None
        seen.append(latest.consolidation_id)
    assert len(set(seen)) == 4
    with case.database.read_transaction() as connection:
        assert seen == [
            row[0]
            for row in connection.execute(
                "SELECT consolidation_id FROM memory_consolidation_runs ORDER BY rowid"
            )
        ]
    MemoryStore(case.database).verify_lifecycle_integrity(case.subject)


def test_due_state_is_rechecked_after_candidate_selection(case: Case) -> None:
    worker = case.worker()
    assert worker.run_due() == "memory_consolidation_no_change"
    case.now += timedelta(seconds=60)
    before = snapshot(case)
    original = worker._candidates

    def candidates() -> Any:
        values = original()
        case.now -= timedelta(seconds=120)
        return values

    with patch.object(worker, "_candidates", side_effect=candidates):
        assert worker.run_due() is None
    assert snapshot(case) == before


@pytest.mark.parametrize("older", [False, True])
def test_corrupt_history_is_not_ignored_to_start_a_new_round(case: Case, older: bool) -> None:
    assert case.worker().run_due() == "memory_consolidation_no_change"
    first = case.worker().latest()
    assert first is not None
    if older:
        case.now += timedelta(seconds=60)
        assert case.worker().run_due() == "memory_consolidation_no_change"
    case.now += timedelta(seconds=60)
    with case.database.transaction() as connection:
        connection.execute("DROP TRIGGER prevent_memory_consolidation_update")
        connection.execute(
            "UPDATE memory_consolidation_runs SET state_hash=? WHERE consolidation_id=?",
            ("0" * 64, first.consolidation_id),
        )
    with pytest.raises(IntegrityError, match="consolidation hash mismatch"):
        case.worker().run_due()
    with case.database.read_transaction() as connection:
        assert connection.execute("SELECT COUNT(*) FROM memory_consolidation_runs").fetchone()[
            0
        ] == (2 if older else 1)


def test_stale_cluster_work_is_linear_and_preserves_summary(case: Case) -> None:
    store = MemoryStore(case.database, clock=case.clock)
    event = EventStore(case.database).append(
        case.subject, "experience", "synthetic", {}, occurred_at=case.clock()
    )
    ids = [
        store.create(
            case.subject,
            "episodic",
            f"stale item {i}",
            salience=0.1,
            confidence=0.2,
            source_event_ids=(event.event_id,),
        ).memory_id
        for i in range(32)
    ]
    case.now += timedelta(days=200)
    worker = MemoryConsolidator(
        case.database, case.subject, clock=case.clock, minimum_active_memories=0
    )
    with patch.object(worker, "_parse_time", wraps=worker._parse_time) as parsed:
        worker.run_due()
        assert parsed.call_count <= 2 * len(ids) + 2
    with case.database.connection() as db:
        assert [
            row[0] for row in db.execute("SELECT content FROM memories WHERE status='active'")
        ] == ["Consolidated memory cluster: " + ", ".join(sorted(ids)[:8])]
    store.verify_lifecycle_integrity(case.subject)


def test_changed_winner_cannot_archive_a_distinct_memory(case: Case) -> None:
    first = case.memory("shared content", salience=0.1)
    winner = case.memory("SHARED   content", salience=0.9)
    worker = case.worker()
    plan = worker._candidates
    store = MemoryStore(case.database, clock=case.clock)

    def change() -> Any:
        result = plan()
        store.revise(
            winner.memory_id,
            content="entirely different",
            salience=0.9,
            confidence=0.8,
            status="active",
            reason="corrected before commit",
            source_event_ids=store.source_event_ids(winner.memory_id),
        )
        return result

    with patch.object(worker, "_candidates", side_effect=change):
        assert worker.run_due() is None
    assert worker.latest() is None
    assert store.get(first.memory_id).status == "active"
    assert case.worker().run_due() == "memory_consolidation_no_change"
    store.verify_lifecycle_integrity(case.subject)


def test_cross_page_duplicates_and_interrupted_apply_replay_once(case: Case) -> None:
    first = case.memory("repeated fact", salience=0.1)
    case.memory("other fact")
    winner = case.memory("Repeated    FACT", salience=0.9)
    worker = case.worker()
    before = snapshot(case)
    original = worker._recheck_pages

    def interrupt(*args: Any) -> Any:
        for number, item in enumerate(original(*args)):
            if number == 2:
                raise RuntimeError("page interruption")
            yield item

    with patch("noyra.mind.consolidation._PAGE_SIZE", 1):
        plan = worker._candidates()
        try:
            assert len(plan) == 3
            assert all("repeated fact" not in line.lower() for line in plan.db.iterdump())
        finally:
            plan.db.close()
        with (
            patch.object(worker, "_recheck_pages", side_effect=interrupt),
            pytest.raises(RuntimeError, match="page interruption"),
        ):
            worker.run_due()
        assert snapshot(case) == before
        assert case.worker().run_due() == "memory_consolidation_committed"
        assert case.worker().run_due() is None
    store = MemoryStore(case.database)
    assert store.get(first.memory_id).status == "archived"
    assert store.get(winner.memory_id).status == "active"
    store.verify_lifecycle_integrity(case.subject)


def test_partial_plan_is_disposable_and_preserves_global_winner(case: Case) -> None:
    first = case.memory("identical", salience=0.1)
    case.memory("middle")
    worker = case.worker()
    worker.planning_batch = 1
    before = snapshot(case)
    assert worker.run_due() is None
    worker.discard_plan()
    assert snapshot(case) == before
    winner = case.memory("IDENTICAL", salience=0.9)
    worker = case.worker()
    worker.planning_batch = 1
    assert worker.run_due() is None
    assert worker.run_due() is None
    assert worker.latest() is None
    assert worker.run_due() == "memory_consolidation_committed"
    assert worker.run_due() is None
    store = MemoryStore(case.database)
    assert store.get(first.memory_id).status == "archived"
    assert store.get(winner.memory_id).status == "active"
    store.verify_lifecycle_integrity(case.subject)


def test_stale_early_page_cannot_override_revision_and_replans_once(case: Case) -> None:
    first = case.memory("same fact", salience=0.1)
    case.memory("same FACT", salience=0.9)
    worker = case.worker()
    worker.planning_batch = 1
    assert worker.run_due() is None
    store = MemoryStore(case.database, clock=case.clock)
    store.revise(
        first.memory_id,
        content="corrected",
        salience=0.2,
        confidence=0.8,
        status="active",
        reason="changed",
        source_event_ids=store.source_event_ids(first.memory_id),
    )
    before = snapshot(case)
    assert worker.run_due() is None
    assert snapshot(case) == before
    assert worker.run_due() == "memory_consolidation_no_change"
    assert store.get(first.memory_id).content == "corrected"
    store.verify_lifecycle_integrity(case.subject)


def test_changed_row_position_cannot_substitute_another_memory(case: Case) -> None:
    first = case.memory("original", salience=0.1)
    second = case.memory("ORIGINAL", salience=0.9)
    worker = case.worker()
    plan = worker._candidates()
    before = snapshot(case)
    # Model a stale locator pointing to another active row, with the same
    # subject, active count and duplicate cluster. It must not be trusted.
    plan.db.execute(
        "UPDATE plan SET position=(SELECT position FROM plan WHERE id=?) WHERE id=?",
        (second.memory_id, first.memory_id),
    )
    with patch.object(worker, "_candidates", return_value=plan):
        assert worker.run_due() is None
    assert snapshot(case) == before
    assert worker.run_due() == "memory_consolidation_committed"
    MemoryStore(case.database).verify_lifecycle_integrity(case.subject)


def test_transient_fingerprint_covers_the_canonical_projection(case: Case) -> None:
    case.memory('测试 "escaped" \n 🧠')
    worker = case.worker()
    with case.database.read_transaction() as db:
        row = worker._rows(db).fetchone()
        assert worker._fingerprint(row) == bytes.fromhex(content_hash(tuple(row)[1:]))


def test_recheck_page_cost_does_not_scale_with_unrelated_active_memories(case: Case) -> None:
    worker = case.worker()
    target = case.memory("page target")
    ids = [target.memory_id] + [f"missing-{i}" for i in range(63)]

    def steps() -> int:
        count = 0

        def progress() -> int:
            nonlocal count
            count += 1
            return 0

        with case.database.connection() as db:
            db.execute("SELECT 1 FROM memories LIMIT 1").fetchone()
            db.set_progress_handler(progress, 1)
            rows = worker._rows(db, ids).fetchall()
            db.set_progress_handler(None, 0)
        assert [row["memory_id"] for row in rows] == [target.memory_id]
        return count

    baseline = steps()
    sources = worker.memories.source_event_ids(target.memory_id)
    with case.database.transaction() as db:
        for i in range(512):
            worker.memories._create_connection(
                db,
                case.subject,
                "semantic",
                f"background {i}",
                salience=0.5,
                confidence=0.8,
                source_event_ids=sources,
            )
    measured = steps()
    assert measured <= baseline * 2 + 100, (baseline, measured)


def test_second_member_failure_rolls_back_batch_and_retries_once(case: Case) -> None:
    import sqlite3

    case.memory("repeat", salience=0.1)
    case.memory("REPEAT", salience=0.9)
    before = snapshot(case)
    with case.database.transaction() as db:
        db.execute("""CREATE TRIGGER fail_second_member BEFORE INSERT
            ON memory_consolidation_members
            WHEN EXISTS (SELECT 1 FROM memory_consolidation_members)
            BEGIN SELECT RAISE(ABORT, 'second member interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="second member interrupted"):
        case.worker().run_due()
    assert snapshot(case) == before
    with case.database.transaction() as db:
        db.execute("DROP TRIGGER fail_second_member")
    assert case.worker().run_due() == "memory_consolidation_committed"
    assert case.worker().run_due() is None
    assert len(snapshot(case)["memory_consolidation_members"]) == 2
    MemoryStore(case.database).verify_lifecycle_integrity(case.subject)


def test_member_pages_are_atomic_and_canonical_across_tail(case: Case) -> None:
    import sqlite3

    from noyra.mind.consolidation import _PAGE_SIZE

    store = MemoryStore(case.database, clock=case.clock)
    event = EventStore(case.database).append(case.subject, "experience", "synthetic", {})
    with case.database.transaction() as db:
        for index in range(_PAGE_SIZE + 1):
            store._create_connection(
                db,
                case.subject,
                "semantic",
                f"entry {index}",
                salience=0.5,
                confidence=0.8,
                source_event_ids=(event.event_id,),
            )
        db.execute(f"""CREATE TRIGGER fail_tail BEFORE INSERT ON memory_consolidation_members
            WHEN (SELECT COUNT(*) FROM memory_consolidation_members) = {_PAGE_SIZE}
            BEGIN SELECT RAISE(ABORT, 'tail interrupted'); END""")
    before = snapshot(case)
    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        with pytest.raises(sqlite3.IntegrityError, match="tail interrupted"):
            case.worker().run_due()
        assert snapshot(case) == before
        with case.database.transaction() as db:
            db.execute("DROP TRIGGER fail_tail")
        assert case.worker().run_due() == "memory_consolidation_no_change"
    assert len(snapshot(case)["memory_consolidation_members"]) == _PAGE_SIZE + 1
    store.verify_lifecycle_integrity(case.subject)


def test_retained_member_hash_matches_canonical_json_with_escaping() -> None:
    import sqlite3

    identifier = '记忆"\\\n🙂'
    now = 'timestamp"\t'
    db = sqlite3.connect(":memory:")
    try:
        db.execute("""CREATE TABLE memory_consolidation_members(member_id,consolidation_id,
            source_memory_id,result_memory_id,disposition,reason,state_hash,created_at)""")
        MemoryConsolidator._write_members(
            db, "test", now, [(identifier, identifier, "retained", "retained")], None
        )
        assert db.execute("SELECT state_hash FROM memory_consolidation_members").fetchone()[
            0
        ] == content_hash(
            {
                "created_at": now,
                "source_memory_id": identifier,
                "result_memory_id": identifier,
                "reason": "retained",
                "disposition": "retained",
            }
        )
    finally:
        db.close()


def test_metadata_revisions_preserve_fts_but_text_and_status_still_refresh(case: Case) -> None:
    item = case.memory("originaltoken")
    store = MemoryStore(case.database, clock=case.clock)
    sources = store.source_event_ids(item.memory_id)
    with case.database.transaction() as db:
        db.execute("CREATE TABLE test_refreshes(id TEXT)")
        db.execute("""CREATE TRIGGER test_refresh AFTER UPDATE OF content,status ON memories
                   BEGIN INSERT INTO test_refreshes VALUES(NEW.memory_id); END""")

    def revise(text: str, status: str, changes: int, hits: int) -> None:
        store.revise(
            item.memory_id,
            content=text,
            status=status,
            salience=0.8,
            confidence=0.75,
            reason="test revision",
            source_event_ids=sources,
        )
        with case.database.connection() as db:
            assert db.execute("SELECT COUNT(*) FROM test_refreshes").fetchone()[0] == changes
            assert (
                db.execute(
                    "SELECT count(*) FROM memory_fts WHERE memory_fts MATCH ?", (text,)
                ).fetchone()[0]
                == hits
            )

    revise("originaltoken", "active", 0, 1)
    revise("replacedtoken", "active", 1, 1)
    revise("replacedtoken", "archived", 2, 0)
    revise("replacedtoken", "active", 3, 1)
    with case.database.connection() as db:
        assert not db.execute(
            "SELECT 1 FROM memory_fts WHERE memory_fts MATCH 'originaltoken'"
        ).fetchone()
    assert len(store.revisions(item.memory_id)) == 5
    store.verify_lifecycle_integrity(case.subject)


def test_locator_upgrade_survives_vacuum_reopen_and_archive(tmp_path: Path) -> None:
    from noyra.core import database as database_module
    from noyra.core.at_rest import BackupKeyring, EncryptedBackupManager

    root = tmp_path / "data"
    with patch.object(database_module, "CURRENT_SCHEMA_VERSION", 125):
        db = Database(root / "noyra.sqlite3", strict_schema_contract=True)
        case = Case(db, datetime(2026, 11, 15, 12, tzinfo=UTC))
        IdentityStore(db).ensure(case.subject, content_hash("M03"))
        first = case.memory("firsttoken")
        second = case.memory("secondtoken")
        with db.transaction() as c:
            c.execute("UPDATE memories SET content=content WHERE memory_id=?", (first.memory_id,))
            assert (
                c.execute(
                    "SELECT rowid FROM memory_fts WHERE memory_id=?", (first.memory_id,)
                ).fetchone()[0]
                != c.execute(
                    "SELECT rowid FROM memories WHERE memory_id=?", (first.memory_id,)
                ).fetchone()[0]
            )
    upgraded = Database(db.path, strict_schema_contract=True)
    with upgraded.connection() as c:
        c.execute("VACUUM")
    keys = tmp_path / "keyring.json"
    BackupKeyring.initialize(keys)
    manager = EncryptedBackupManager(root, keys)
    backup = tmp_path / "locator.noyra-backup"
    manager.create(backup)
    target = manager.restore(backup, tmp_path / "restored")
    restored = Database(target / "noyra.sqlite3", strict_schema_contract=True)
    store = MemoryStore(restored)
    store.revise(
        first.memory_id,
        content=first.content,
        status="archived",
        salience=0.5,
        confidence=0.8,
        reason="archive",
        source_event_ids=store.source_event_ids(first.memory_id),
    )
    with restored.connection() as c:
        assert [
            tuple(r)
            for r in c.execute(
                "SELECT l.memory_id,f.content FROM memory_fts_locator l "
                "JOIN memory_fts f ON f.rowid=l.document_id"
            )
        ] == [(second.memory_id, second.content)]
    store.verify_lifecycle_integrity(case.subject)


def test_missing_locator_blocks_revision_without_partial_history(case: Case) -> None:
    import sqlite3

    item = case.memory("preserved")
    store = MemoryStore(case.database)
    with case.database.transaction() as c:
        c.execute("DELETE FROM memory_fts_locator WHERE memory_id=?", (item.memory_id,))
    with pytest.raises(sqlite3.IntegrityError, match="locator mismatch"):
        store.revise(
            item.memory_id,
            content="replacement",
            status="active",
            salience=0.5,
            confidence=0.8,
            reason="edit",
            source_event_ids=store.source_event_ids(item.memory_id),
        )
    assert store.get(item.memory_id) == item and len(store.revisions(item.memory_id)) == 1
    with pytest.raises(IntegrityError, match="locator"):
        Database(case.database.path)


@pytest.mark.parametrize("change", ["unrelated", "memory", "none"])
def test_optimistic_recheck_never_commits_stale_plan(case: Case, change: str) -> None:
    from collections.abc import Iterator

    worker = case.worker()
    first = case.memory("same", salience=0.2)
    winner = case.memory("SAME", salience=0.9)
    store = MemoryStore(case.database, clock=case.clock)
    original = worker._recheck_pages
    checks = 0

    def intervene(*args: Any) -> Iterator[Any]:
        nonlocal checks
        checks += 1
        yield from original(*args)
        if checks == 1 and change == "memory":
            store.revise(
                winner.memory_id,
                content="independent",
                status="active",
                salience=0.9,
                confidence=0.8,
                source_event_ids=store.source_event_ids(winner.memory_id),
                reason="correction",
            )
        elif checks == 1 and change == "unrelated":
            EventStore(case.database).append(case.subject, "experience", "test", {})

    with (
        patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1),
        patch.object(worker, "_recheck_pages", side_effect=intervene),
        patch.object(worker, "_compare_snapshots", wraps=worker._compare_snapshots) as compare,
    ):
        result = worker.run_due()
    assert checks == 1
    assert compare.call_count == (0 if change == "none" else 1)
    if change == "memory":
        assert result is None and worker.latest() is None
        assert store.get(first.memory_id).status == "active"
        assert worker.run_due() == "memory_consolidation_no_change"
    else:
        assert result == "memory_consolidation_committed"
        assert store.get(first.memory_id).status == "archived"
    assert worker.run_due() is None
    store.verify_lifecycle_integrity(case.subject)


@pytest.mark.parametrize("change", ["append", "recall", "other_subject", "interrupt"])
def test_wal_revalidation_checks_all_inputs_and_rolls_back(case: Case, change: str) -> None:
    from collections.abc import Iterator

    worker = case.worker()
    first = case.memory("shared knowledge", salience=0.1)
    case.memory("SHARED KNOWLEDGE", salience=0.9)
    store = MemoryStore(case.database, clock=case.clock)
    original = worker._recheck_pages
    before = snapshot(case)

    def intervene(*args: Any) -> Iterator[Any]:
        nonlocal before
        yield from original(*args)
        if change == "append":
            case.memory("extra")
        elif change == "recall":
            store.recall(case.subject, "shared knowledge", context_type="synthetic", context_id="1")
        else:
            other = Case(case.database, case.now, "second")
            IdentityStore(case.database).ensure(other.subject, content_hash("second"))
            other.memory("shared knowledge")
        before = snapshot(case)

    with (
        patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1),
        patch.object(worker, "_recheck_pages", side_effect=intervene),
        patch.object(worker, "_compare_snapshots", wraps=worker._compare_snapshots) as compare,
    ):
        if change == "interrupt":
            with (
                patch.object(
                    worker.memories, "_revise_connection", side_effect=RuntimeError("stop")
                ),
                pytest.raises(RuntimeError, match="stop"),
            ):
                worker.run_due()
        elif change == "other_subject":
            assert worker.run_due() == "memory_consolidation_committed"
        else:
            assert worker.run_due() is None
        compare.assert_called_once()
    if change != "other_subject":
        assert snapshot(case) == before
        assert store.get(first.memory_id).status == "active"
        assert worker.run_due() == "memory_consolidation_committed"
    assert worker.run_due() is None
    store.verify_lifecycle_integrity(case.subject)


@pytest.mark.parametrize("version", [124, 125])
def test_historical_locator_migration_rolls_back_and_preserves_subjects(
    tmp_path: Path, version: int
) -> None:
    import sqlite3

    from noyra.core import database as module
    from noyra.core.at_rest import BackupKeyring, EncryptedBackupManager

    root = tmp_path / "historical"
    path = root / "noyra.sqlite3"
    with patch.object(module, "CURRENT_SCHEMA_VERSION", version):
        old = Database(path, strict_schema_contract=True)
        for name in ("one", "two"):
            IdentityStore(old).ensure(name, content_hash(name))
            Case(old, datetime(2026, 11, 15, 12, tzinfo=UTC), name).memory("sharedtoken")
        keys = tmp_path / "keyring.json"
        BackupKeyring.initialize(keys)
        manager = EncryptedBackupManager(root, keys)
        artifact = tmp_path / "old.noyra-backup"
        manager.create(artifact)
    original = Database._execute_sql_script

    def interrupted(c: sqlite3.Connection, script: str) -> None:
        original(c, script)
        if script == module.MIGRATIONS[126]:
            raise RuntimeError("interrupted locator migration")

    with (
        patch.object(Database, "_execute_sql_script", side_effect=interrupted),
        pytest.raises(RuntimeError, match="interrupted locator"),
    ):
        Database(path)
    with old.connection() as c:
        assert c.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[
            0
        ] == str(version)
        assert (
            c.execute("SELECT 1 FROM sqlite_master WHERE name='memory_fts_locator'").fetchone()
            is None
        )
    restored = manager.restore(artifact, tmp_path / "restored")
    for target in (path, restored / "noyra.sqlite3"):
        Database(target, strict_schema_contract=True)
        with (
            patch.object(module, "CURRENT_SCHEMA_VERSION", 125),
            pytest.raises(RuntimeError, match="newer than runtime"),
        ):
            Database(target)
        db = Database(target, strict_schema_contract=True)
        with db.connection() as c:
            assert [
                tuple(r)
                for r in c.execute(
                    "SELECT m.subject_id, f.subject_id FROM memory_fts_locator l "
                    "JOIN memories m USING(memory_id) JOIN memory_fts f "
                    "ON f.rowid=l.document_id AND f.memory_id=m.memory_id "
                    "WHERE memory_fts MATCH 'sharedtoken' ORDER BY m.subject_id"
                )
            ] == [("one", "one"), ("two", "two")]


@pytest.mark.parametrize("optimistic", [False, True])
def test_restored_snapshot_rejects_future_plan_with_same_ids_and_clock(
    tmp_path: Path, optimistic: bool
) -> None:
    from noyra.core.at_rest import BackupKeyring, EncryptedBackupManager

    root = tmp_path / "current"
    case = Case(Database(root / "noyra.sqlite3"), datetime(2026, 11, 15, 12, tzinfo=UTC))
    IdentityStore(case.database).ensure(case.subject, content_hash("restore"))
    original = case.memory("distinct fact", salience=0.1)
    case.memory("other fact", salience=0.9)
    keys = tmp_path / "keys.json"
    BackupKeyring.initialize(keys)
    manager = EncryptedBackupManager(root, keys)
    archive = tmp_path / "before.noyra-backup"
    manager.create(archive)
    store = MemoryStore(case.database, clock=case.clock)
    store.revise(
        original.memory_id,
        content="other fact",
        status="active",
        salience=0.1,
        confidence=0.8,
        reason="synthetic correction",
        source_event_ids=store.source_event_ids(original.memory_id),
    )
    future = case.worker()._candidates()
    try:
        assert future.db.execute("SELECT count(*) FROM duplicates").fetchone()[0] == 1
        restored = manager.restore(archive, tmp_path / "restored")
        target = Case(
            Database(restored / "noyra.sqlite3", initialize=False, strict_schema_contract=True),
            case.now,
            case.subject,
        )
        worker = target.worker()
        before = snapshot(target)
        with (
            patch.object(worker, "_candidates", return_value=future),
            patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1 if optimistic else 1024),
        ):
            assert worker.run_due() is None
        assert snapshot(target) == before
        assert worker.run_due() == "memory_consolidation_no_change"
        assert worker.run_due() is None
        recovered = MemoryStore(target.database)
        assert recovered.get(original.memory_id) == original
        recovered.verify_lifecycle_integrity(case.subject)
    finally:
        future.db.close()


def incremental_worker(case: Case) -> MemoryConsolidator:
    return MemoryConsolidator(
        case.database, case.subject, clock=case.clock, interval_seconds=0, incremental=True
    )


def test_incremental_matches_full_plan_and_tracks_own_writes(case: Case) -> None:
    from noyra.core.memory_maintenance import plan_boundary

    first = case.memory("alpha", salience=0.3)
    keeper = case.memory("beta", salience=0.9)
    worker = incremental_worker(case)
    assert worker.run_due() == "memory_consolidation_no_change"
    baseline = worker._baseline
    assert baseline is not None
    store = MemoryStore(case.database, clock=case.clock)
    store.revise(
        first.memory_id,
        content="BETA",
        salience=0.3,
        confidence=0.8,
        status="active",
        reason="edit",
        source_event_ids=store.source_event_ids(first.memory_id),
    )
    case.memory("alpha")
    used = used_memory(case)
    original = worker._commit

    def compare(key: str, plan: Any) -> str | None:
        full = case.worker()._candidates()
        try:
            for sql in ("SELECT * FROM plan ORDER BY id", "SELECT * FROM duplicates ORDER BY id"):
                assert list(plan.db.execute(sql)) == list(full.db.execute(sql))
        finally:
            full.db.close()
        return original(key, plan)

    with (
        patch.object(worker, "_commit", side_effect=compare),
        patch.object(worker, "_candidates", side_effect=AssertionError("unexpected rebuild")),
    ):
        assert worker.run_due() == "memory_consolidation_committed"
        assert worker._baseline is baseline
        assert store.get(first.memory_id).status == "archived"
        assert store.get(keeper.memory_id).status == "active"
        with case.database.read_transaction() as c:
            hints = plan_boundary(c, case.subject)
            latest = worker.latest()
            assert latest and first.memory_id in latest.archived_memory_ids
            assert used.memory_id in latest.strengthened_memory_ids
            assert {mid for mid, _ in hints.pending} == set(
                latest.archived_memory_ids + latest.strengthened_memory_ids
            )
        assert worker.run_due() == "memory_consolidation_committed"
    store.verify_lifecycle_integrity(case.subject)
    worker.discard_plan()


def test_incremental_time_only_expiry_preserves_summary(case: Case) -> None:
    worker = incremental_worker(case)
    worker.minimum_active_memories = 0
    store = MemoryStore(case.database, clock=case.clock)
    for text in ("old A", "old B"):
        event = EventStore(case.database).append(case.subject, "experience", "fixture", {})
        store.create(
            case.subject,
            "episodic",
            text,
            salience=0.1,
            confidence=0.2,
            source_event_ids=(event.event_id,),
        )
    assert worker.run_due() == "memory_consolidation_no_change"
    case.now += timedelta(days=181)
    with patch.object(worker, "_candidates", side_effect=AssertionError("unexpected rebuild")):
        assert worker.run_due() == "memory_consolidation_committed"
    latest = worker.latest()
    assert latest and len(latest.summary_memory_ids) == 1
    store.verify_lifecycle_integrity(case.subject)
    worker.discard_plan()


@pytest.mark.parametrize(
    "fault", ["generation", "modified", "closed", "overflow", "consumer", "freeze", "budget"]
)
def test_incremental_rebuild_or_freeze(case: Case, fault: str) -> None:
    from noyra.core.memory_maintenance import acknowledge_full_plan, plan_boundary

    case.memory("one")
    worker = incremental_worker(case)
    worker.run_due()
    base = worker._baseline
    assert base is not None
    case.memory("two")
    if fault == "modified":
        base.db.execute("DELETE FROM plan")
    elif fault == "closed":
        base.db.close()
    elif fault == "consumer":
        with case.database.read_transaction() as c:
            boundary = plan_boundary(c, case.subject)
        assert acknowledge_full_plan(case.database, boundary)
    elif fault != "budget":
        clause = {
            "generation": "generation=hex(randomblob(16))",
            "overflow": "overflow=1,rebuild_required=1",
            "freeze": "frozen=1",
        }[fault]
        with case.database.transaction() as c:
            c.execute("UPDATE memory_plan_state SET " + clause)
    if fault == "freeze":
        assert worker.run_due() is None and worker._baseline is None
        with case.database.transaction() as c:
            c.execute("UPDATE memory_plan_state SET frozen=0")
    if fault == "budget":
        with patch("noyra.mind.consolidation._MAX_RESIDENT_BYTES", 1):
            assert worker.run_due() == "memory_consolidation_no_change"
        assert worker._baseline is None
    else:
        with patch.object(worker, "_candidates", wraps=worker._candidates) as rebuild:
            assert worker.run_due() == "memory_consolidation_no_change"
            rebuild.assert_called_once()
        assert worker._baseline is not base
    worker.discard_plan()


def test_incremental_failure_rolls_back_ack_and_retries(case: Case) -> None:
    from noyra.core.memory_maintenance import plan_boundary

    case.memory("one")
    worker = incremental_worker(case)
    worker.run_due()
    case.memory("ONE")
    before = snapshot(case)
    with case.database.read_transaction() as c:
        prior = plan_boundary(c, case.subject)
    with (
        patch.object(worker, "_write_members", side_effect=RuntimeError("interrupted")),
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        worker.run_due()
    with case.database.read_transaction() as c:
        assert plan_boundary(c, case.subject) == prior
    assert snapshot(case) == before and worker._baseline is None
    assert worker.run_due() == "memory_consolidation_committed"
    worker.discard_plan()


def test_incremental_privacy_generation_changes_before_commit(case: Case) -> None:
    worker = incremental_worker(case)
    case.memory("one")
    worker.run_due()
    case.memory("ONE")
    before = snapshot(case)
    original = worker._commit

    def invalidate(key: str, plan: Any) -> str | None:
        with case.database.transaction() as c:
            c.execute("UPDATE memory_plan_state SET generation=hex(randomblob(16)), frozen=1")
        return original(key, plan)

    with patch.object(worker, "_commit", side_effect=invalidate):
        assert worker.run_due() is None
    assert snapshot(case) == before and worker._baseline is None
    assert worker.run_due() is None


def test_incremental_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from noyra.cognition.settings import CognitionSettings

    monkeypatch.delenv("NOYRA_INCREMENTAL_MEMORY_PLANNING", raising=False)
    assert not CognitionSettings.from_env().incremental_memory_planning
    monkeypatch.setenv("NOYRA_INCREMENTAL_MEMORY_PLANNING", "true")
    assert CognitionSettings.from_env().incremental_memory_planning


def test_incremental_competing_ack_after_refresh_rejects_stale_worker(case: Case) -> None:
    from noyra.core.memory_maintenance import acknowledge_full_plan, plan_boundary

    worker = incremental_worker(case)
    case.memory("one")
    worker.run_due()
    case.memory("two")
    before = snapshot(case)
    original = worker._commit

    def compete(key: str, plan: Any) -> str | None:
        with case.database.read_transaction() as c:
            observed = plan_boundary(c, case.subject)
        assert acknowledge_full_plan(case.database, observed)
        return original(key, plan)

    with patch.object(worker, "_commit", side_effect=compete):
        assert worker.run_due() is None
    assert snapshot(case) == before and worker._baseline is None
    assert worker.run_due() == "memory_consolidation_no_change"
    worker.discard_plan()


def test_incremental_paged_cold_start_and_strict_wal_recheck(case: Case) -> None:
    worker = incremental_worker(case)
    worker.planning_batch = 1
    case.memory("one")
    case.memory("two")
    assert worker.run_due() is None
    assert worker.run_due() == "memory_consolidation_no_change"
    case.memory("ONE")
    with (
        patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1),
        patch.object(worker, "_extend", side_effect=AssertionError("cold rebuild")),
        patch.object(worker, "_recheck_pages", wraps=worker._recheck_pages) as recheck,
    ):
        assert worker.run_due() == "memory_consolidation_committed"
        recheck.assert_called_once()
    MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
    worker.discard_plan()


def test_prepared_receipts_preserve_order_hashes_and_atomicity() -> None:
    import sqlite3

    from noyra.mind.consolidation import _PAGE_SIZE, _Entry, _Prepared

    ids = [f'记忆"{i}🙂' for i in range(_PAGE_SIZE * 2 + 1)]
    db = sqlite3.connect(":memory:")
    try:
        db.execute("""CREATE TABLE memory_consolidation_members(member_id TEXT PRIMARY KEY,
            consolidation_id,source_memory_id,result_memory_id,disposition,reason,state_hash,
            created_at, UNIQUE(consolidation_id,source_memory_id))""")
        for run in ("one", "two"):
            plan = _Prepared()
            for i, mid in enumerate(ids):
                plan.append(_Entry(mid, b"", 0, mid, i), i != _PAGE_SIZE)
            with db:
                MemoryConsolidator._write_members(db, run, "now", ids, plan)
            rows = db.execute(
                "SELECT * FROM memory_consolidation_members "
                "WHERE consolidation_id=? ORDER BY rowid",
                (run,),
            ).fetchall()
            assert [row[2] for row in rows] == ids
            for member, _, source, result, disposition, reason, digest, created in rows:
                assert (
                    member.startswith("mconmember_")
                    and len(bytes.fromhex(member.removeprefix("mconmember_"))) == 16
                )
                assert source == result and disposition == reason == "retained"
                assert digest == content_hash(
                    dict(
                        source_memory_id=source,
                        result_memory_id=result,
                        disposition=disposition,
                        reason=reason,
                        created_at=created,
                    )
                )
        broken = _Prepared()
        broken.rows.extend(ids)
        broken.rows[-1] = "wrong"
        with pytest.raises(IntegrityError, match="order changed"), db:
            MemoryConsolidator._write_members(db, "three", "now", ids, broken)
        with pytest.raises(IntegrityError, match="incomplete"), db:
            MemoryConsolidator._write_members(db, "four", "now", ids[:-1], broken)
        assert db.execute("SELECT count(*) FROM memory_consolidation_members").fetchone()[
            0
        ] == 2 * len(ids)
    finally:
        db.close()


@pytest.mark.parametrize("change", ["none", "append", "freeze", "restart", "clock_jump"])
def test_cooperative_idle_checks_do_not_claim_a_round(case: Case, change: str) -> None:
    case.memory("stable")
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        interval_seconds=60,
        incremental=True,
        cooperative=True,
    )
    with (
        patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1),
        patch("noyra.mind.consolidation.time.monotonic", return_value=1000) as clock,
    ):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            before = snapshot(case)
            success = w.observation()["last_success_at"]
            case.now += timedelta(seconds=60)
            with patch.object(w, "_write_members", side_effect=AssertionError("idle write")):
                assert w.run_due() is None
            assert w.observation()["status"] == "verified_idle"
            assert w.observation()["last_success_at"] == success
            assert snapshot(case) == before
            with patch.object(w, "_recheck_pages", side_effect=AssertionError("hot loop")):
                assert w.run_due() is None
            if change == "none":
                for i in range(2, 7):
                    clock.return_value += 60
                    case.now += timedelta(seconds=60)
                    assert w.run_due() is None
                    assert w.observation()["idle_checks"] == i
                assert snapshot(case) == before
                clock.return_value += 60
                case.now += timedelta(seconds=60)
            elif change == "append":
                case.memory("new")
            elif change == "freeze":
                with case.database.transaction() as c:
                    c.execute("UPDATE memory_plan_state SET frozen=1")
                assert w.run_due() is None and w._baseline is None
                assert w.observation()["status"] == "suspended"
                return
            elif change == "restart":
                w.discard_plan()
            else:
                case.now += timedelta(days=8)
            assert w.run_due() == "memory_consolidation_no_change"
            assert w.observation()["idle_checks"] == 0
            assert len(snapshot(case)["memory_consolidation_runs"]) == 2
            MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
        finally:
            w.discard_plan()


def test_cooperative_writer_yields_once_then_revalidates(case: Case) -> None:
    from collections.abc import Iterator

    case.memory("stable")
    w = MemoryConsolidator(
        case.database, case.subject, clock=case.clock, incremental=True, cooperative=True
    )
    original = w._recheck_pages

    def contend(*args: Any) -> Iterator[Any]:
        yield from original(*args)
        EventStore(case.database).append(case.subject, "experience", "test", {})

    with (
        patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1),
        patch("noyra.mind.consolidation.time.monotonic", return_value=1000) as clock,
        patch.object(w, "_recheck_pages", side_effect=contend) as checks,
        patch.object(w, "_compare_snapshots", wraps=w._compare_snapshots) as compare,
    ):
        try:
            assert w.run_due() is None and w.latest() is None
            assert w.observation()["writer_retry_seconds"] == 30
            assert w.run_due() is None and checks.call_count == 1 and not compare.called
            clock.return_value += 30
            assert w.run_due() == "memory_consolidation_no_change"
            assert compare.call_count == 1
            MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
        finally:
            w.discard_plan()


def test_cooperative_setting_requires_incremental(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    from noyra.cognition.settings import CognitionSettings

    monkeypatch.delenv("NOYRA_COOPERATIVE_MEMORY_MAINTENANCE", raising=False)
    assert not CognitionSettings.from_env().cooperative_memory_maintenance
    monkeypatch.setenv("NOYRA_COOPERATIVE_MEMORY_MAINTENANCE", "true")
    assert CognitionSettings.from_env().cooperative_memory_maintenance
    assert not MemoryConsolidator(case.database, case.subject, cooperative=True).cooperative


@pytest.mark.parametrize("change", ["append", "freeze", "competing_round"])
def test_cooperative_rechecks_boundary_after_read(case: Case, change: str) -> None:
    case.memory("stable")
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        incremental=True,
        cooperative=True,
        interval_seconds=60,
    )
    original = w._can_wait

    def intervene(*args: Any) -> bool:
        assert original(*args)
        if change == "append":
            case.memory("added during check")
        elif change == "freeze":
            with case.database.transaction() as c:
                c.execute("UPDATE memory_plan_state SET frozen=1")
        else:
            assert case.worker().run_due() == "memory_consolidation_no_change"
        return True

    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            case.now += timedelta(seconds=60)
            with patch.object(w, "_can_wait", side_effect=intervene):
                assert w.run_due() is None
            assert w.observation()["status"] == "retry" and w._baseline is None
            assert len(snapshot(case)["memory_consolidation_runs"]) == (
                2 if change == "competing_round" else 1
            )
        finally:
            w.discard_plan()


def test_cooperative_time_sensitive_rows_always_take_writer(case: Case) -> None:
    event = EventStore(case.database).append(case.subject, "experience", "fixture", {})
    store = MemoryStore(case.database, clock=case.clock)
    store.create(
        case.subject,
        "episodic",
        "age",
        salience=0.1,
        confidence=0.2,
        source_event_ids=(event.event_id,),
    )
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        incremental=True,
        cooperative=True,
        interval_seconds=60,
        minimum_active_memories=0,
        archive_after_days=1,
    )
    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            case.now += timedelta(seconds=60)
            assert w.run_due() == "memory_consolidation_no_change"
            store.verify_lifecycle_integrity(case.subject)
        finally:
            w.discard_plan()


@pytest.mark.parametrize("fault", ["normal", "rollback", "tamper", "restart", "action", "off"])
def test_retained_delta_history(case: Case, fault: str, tmp_path: Path) -> None:
    import sqlite3
    import time

    from noyra.core.at_rest import BackupKeyring, EncryptedBackupManager
    from noyra.core.memory_receipts import LOGICAL_MEMBERS, verify_deltas
    from noyra.core.runtime_export import RuntimeLogExporter
    from noyra.interaction.erasure import _review_memory_consolidation_lineage
    from noyra.interaction.reflection_lineage import _memory_counts

    first = case.memory("first")
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        incremental=True,
        delta_receipts=fault != "off",
        interval_seconds=60,
    )
    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            case.now += timedelta(seconds=60)
            case.memory("FIRST" if fault == "action" else "second")
            if fault == "restart":
                w.discard_plan()
            if fault == "rollback":
                before = snapshot(case)
                with case.database.transaction() as c:
                    c.execute(
                        "CREATE TRIGGER stop_delta BEFORE INSERT ON memory_receipt_deltas "
                        "BEGIN SELECT RAISE(ABORT,'stop'); END"
                    )
                with pytest.raises(sqlite3.IntegrityError, match="stop"):
                    w.run_due()
                assert snapshot(case) == before
                return
            assert w.run_due() == (
                "memory_consolidation_committed"
                if fault == "action"
                else "memory_consolidation_no_change"
            )
            with case.database.read_transaction() as c:
                assert (
                    c.execute(LOGICAL_MEMBERS + "SELECT count(*) FROM logical_members").fetchone()[
                        0
                    ]
                    == 3
                )
                count = c.execute("SELECT count(*) FROM memory_receipt_deltas").fetchone()[0]
                assert count == int(fault in {"normal", "tamper", "action"})
                assert (
                    c.execute("SELECT count(*) FROM memory_consolidation_members").fetchone()[0]
                    == 3 - count
                )
                verify_deltas(c, case.subject)
            MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
            if fault == "tamper":
                with case.database.transaction() as c:
                    c.execute("DROP TRIGGER memory_receipt_delta_update")
                    c.execute("UPDATE memory_receipt_deltas SET evidence_hash=printf('%064d',0)")
                with pytest.raises(IntegrityError, match="delta hash"):
                    MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
            if fault == "normal":
                with case.database.read_transaction() as c:
                    assert _review_memory_consolidation_lineage(
                        c, case.subject, {first.memory_id}, time.monotonic() + 10
                    ) == (set(), {})
                    counts = _memory_counts(
                        c, case.subject, {first.memory_id}, 100, time.monotonic() + 10
                    )
                    assert counts["memory_consolidations_using_lineage"] == 2
                assert (
                    RuntimeLogExporter(case.database).export(case.subject, actor="test").row_count
                    > 0
                )
                w.discard_plan()
                key = tmp_path.parent / (tmp_path.name + ".key")
                BackupKeyring.initialize(key)
                manager = EncryptedBackupManager(tmp_path, key)
                archive = tmp_path.parent / (tmp_path.name + ".noyra-backup")
                manager.create(archive)
                restored = manager.restore(archive, tmp_path.parent / (tmp_path.name + "-restored"))
                MemoryStore(Database(restored / "noyra.sqlite3")).verify_lifecycle_integrity(
                    case.subject
                )
        finally:
            w.discard_plan()


def test_delta_matches_full_and_rebases_without_chaining(case: Case, tmp_path: Path) -> None:
    import sqlite3

    from noyra.core.memory_receipts import LOGICAL_MEMBERS, verify_deltas

    case.memory("first")
    target = Database(tmp_path / "full.sqlite3")
    delta = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        interval_seconds=0,
        incremental=True,
        delta_receipts=True,
    )
    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            for i in range(8):
                if i:
                    case.now += timedelta(seconds=60)
                    case.memory(f"second-{i}")
                with case.database.connection() as c, target.connection() as other:
                    c.backup(other)
                full = MemoryConsolidator(
                    target, case.subject, clock=case.clock, interval_seconds=0
                )
                assert full.run_due() == delta.run_due() == "memory_consolidation_no_change"

                def members(worker: MemoryConsolidator) -> list[tuple[Any, ...]]:
                    last = worker.latest()
                    assert last is not None
                    with worker.database.read_transaction() as db:
                        verify_deltas(db, case.subject)
                        return [
                            tuple(r)
                            for r in db.execute(
                                LOGICAL_MEMBERS
                                + "SELECT source_memory_id,result_memory_id,disposition,"
                                "reason,created_at FROM logical_members "
                                "WHERE consolidation_id=? ORDER BY source_memory_id",
                                (last.consolidation_id,),
                            )
                        ]

                assert members(full) == members(delta)
            from noyra.core.errors import PayloadLimitError

            with case.database.read_transaction() as c:
                queries: list[str] = []
                c.set_trace_callback(queries.append)
                assert len(verify_deltas(c, case.subject)) == 6
                assert sum("SELECT m.*,s.subject_id AS owner" in q for q in queries) == 7
                with pytest.raises(PayloadLimitError):
                    verify_deltas(c, case.subject, limit=26)
            with case.database.transaction() as c:
                assert tuple(
                    c.execute(
                        "SELECT count(*),count(DISTINCT baseline_id) FROM memory_receipt_deltas"
                    ).fetchone()
                ) == (6, 1)
                with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                    c.execute("DELETE FROM memory_receipt_deltas")
            MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
        finally:
            delta.discard_plan()


@pytest.mark.parametrize("race", ["quiet", "business", "memory"])
def test_delta_read_compare_requires_exact_promotion(case: Case, race: str) -> None:
    from collections.abc import Iterator

    case.memory("one")
    w = MemoryConsolidator(
        case.database, case.subject, clock=case.clock, incremental=True, delta_receipts=True
    )
    check = w._recheck_pages
    compare = w._compare_snapshots

    def interfere(*args: Any) -> Iterator[Any]:
        yield from check(*args)
        EventStore(case.database).append(case.subject, "experience", "other", {})

    calls = 0

    def compare_then_race(*args: Any) -> None:
        nonlocal calls
        compare(*args)
        calls += 1
        if calls == 1 and race == "business":
            EventStore(case.database).append(case.subject, "experience", "again", {})
        if calls == 1 and race == "memory":
            case.memory("changed after comparison")

    with (
        patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1),
        patch.object(w, "_recheck_pages", side_effect=interfere),
        patch.object(w, "_compare_snapshots", side_effect=compare_then_race),
    ):
        try:
            result = w.run_due()
            timings = w.observation()["timings"]
            assert isinstance(timings, dict) and "read_compare_ms" in timings
            if race == "memory":
                assert result is None and w.latest() is None
                assert not snapshot(case)["memory_consolidation_members"]
            else:
                assert result == "memory_consolidation_no_change"
                assert ("compare_ms" in timings) == (race == "business")
                MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
        finally:
            w.discard_plan()


@pytest.mark.parametrize("mode", ["strengthen", "archive", "summary", "prefix", "rollback"])
def test_mixed_receipts_preserve_actions(case: Case, mode: str) -> None:
    import sqlite3
    import time

    from noyra.core.memory_receipts import LOGICAL_MEMBERS, verify_deltas
    from noyra.interaction.erasure import _review_memory_consolidation_lineage

    base = case.memory("old", salience=0.7)
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        interval_seconds=0,
        incremental=True,
        delta_receipts=True,
        minimum_active_memories=0,
    )
    store = MemoryStore(case.database, clock=case.clock)
    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            case.now += timedelta(seconds=60)
            if mode == "strengthen":
                item = case.memory("uniquestrengthtoken", salience=0.8)
                for index in range(3):
                    store.recall(
                        case.subject,
                        "uniquestrengthtoken",
                        context_type="test",
                        context_id=str(index),
                        limit=1,
                    )
            elif mode == "summary":
                e = EventStore(case.database).append(case.subject, "experience", "fixture", {})
                for text in ("weak a", "weak b"):
                    item = store.create(
                        case.subject,
                        "episodic",
                        text,
                        salience=0.1,
                        confidence=0.2,
                        source_event_ids=(e.event_id,),
                    )
                case.now += timedelta(days=181)
            else:
                item = case.memory("OLD", salience=0.9 if mode == "prefix" else 0.1)
            if mode == "rollback":
                before = snapshot(case)
                with case.database.transaction() as c:
                    c.execute(
                        "CREATE TRIGGER fail_tail BEFORE INSERT ON memory_receipt_deltas "
                        "BEGIN SELECT RAISE(ABORT,'reject'); END"
                    )
                with pytest.raises(sqlite3.IntegrityError, match="reject"):
                    w.run_due()
                assert snapshot(case) == before
                return
            assert w.run_due() == "memory_consolidation_committed"
            last = w.latest()
            assert last
            with case.database.read_transaction() as c:
                inherited = verify_deltas(c, case.subject)
                assert bool(inherited) == (mode != "prefix")
                rows = dict(
                    c.execute(
                        LOGICAL_MEMBERS
                        + "SELECT source_memory_id,disposition FROM logical_members "
                        "WHERE consolidation_id=?",
                        (last.consolidation_id,),
                    )
                )
                assert len(rows) == last.reviewed_count
                if mode == "prefix":
                    assert rows[base.memory_id] == "archived_duplicate"
                else:
                    assert rows[base.memory_id] == "retained"
                    assert (
                        rows[item.memory_id]
                        == {
                            "summary": "summarized",
                            "archive": "archived_duplicate",
                            "strengthen": "strengthened",
                        }[mode]
                    )
                    _review_memory_consolidation_lineage(
                        c, case.subject, {base.memory_id, item.memory_id}, time.monotonic() + 10
                    )
            store.verify_lifecycle_integrity(case.subject)
        finally:
            w.discard_plan()


@pytest.mark.parametrize("change", ["unrelated", "new_memory", "freeze"])
def test_yield_keeps_only_current_delta_baseline(case: Case, change: str) -> None:
    from collections.abc import Iterator

    from noyra.core.memory_maintenance import plan_boundary
    from noyra.core.memory_receipts import verify_deltas

    case.memory("initial", salience=0.8)
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        interval_seconds=60,
        incremental=True,
        cooperative=True,
        delta_receipts=True,
    )
    original = w._recheck_pages

    def race(*args: Any) -> Iterator[Any]:
        yield from original(*args)
        if change == "new_memory":
            case.memory("more work")
        elif change == "freeze":
            with case.database.transaction() as c:
                c.execute("UPDATE memory_plan_state SET frozen=1")
        else:
            EventStore(case.database).append(case.subject, "experience", "test", {})

    with (
        patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1),
        patch("noyra.mind.consolidation.time.monotonic", return_value=1000) as clock,
    ):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            base = w._baseline
            case.now += timedelta(seconds=60)
            case.memory("INITIAL", salience=0.1)
            with case.database.read_transaction() as c:
                before = plan_boundary(c, case.subject)
            with patch.object(w, "_recheck_pages", side_effect=race):
                assert w.run_due() is None
            assert w.observation()["status"] == "yielded"
            assert w._baseline is (base if change == "unrelated" else None)
            with case.database.read_transaction() as c:
                assert plan_boundary(c, case.subject).acknowledged == before.acknowledged
            clock.return_value += 31
            if change == "freeze":
                assert w.run_due() is None and w.observation()["status"] == "suspended"
                return
            assert w.run_due() == "memory_consolidation_committed"
            with case.database.read_transaction() as c:
                assert bool(verify_deltas(c, case.subject)) == (change == "unrelated")
            MemoryStore(case.database).verify_lifecycle_integrity(case.subject)
        finally:
            w.discard_plan()


@pytest.mark.parametrize("mode", ["replace", "removed", "tamper", "rollback", "strengthen"])
def test_sparse_receipt_differences(case: Case, mode: str) -> None:
    import sqlite3
    import time

    from noyra.core.memory_receipts import LOGICAL_MEMBERS, verify_deltas
    from noyra.core.runtime_export import RuntimeLogExporter
    from noyra.interaction.erasure import _review_memory_consolidation_lineage
    from noyra.interaction.reflection_lineage import _memory_counts

    stable = case.memory("stable")
    old = case.memory("uniquechanged", salience=0.4)
    store = MemoryStore(case.database, clock=case.clock)
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        incremental=True,
        delta_receipts=True,
        interval_seconds=0,
    )
    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            case.now += timedelta(seconds=60)
            if mode == "removed":
                store.revise(
                    old.memory_id,
                    content=old.content,
                    status="archived",
                    salience=0.4,
                    confidence=0.8,
                    source_event_ids=store.source_event_ids(old.memory_id),
                    reason="fixture",
                )
            elif mode == "strengthen":
                for i in range(3):
                    store.recall(
                        case.subject,
                        "uniquechanged",
                        limit=1,
                        context_type="test",
                        context_id=str(i),
                    )
            else:
                case.memory("UNIQUECHANGED", salience=0.9)
            if mode == "rollback":
                with case.database.transaction() as c:
                    c.execute(
                        "CREATE TRIGGER reject BEFORE INSERT ON memory_receipt_exclusions "
                        "BEGIN SELECT RAISE(ABORT,'reject'); END"
                    )
                before = snapshot(case)
                with pytest.raises(sqlite3.IntegrityError, match="reject"):
                    w.run_due()
                assert snapshot(case) == before
                with case.database.connection() as c:
                    assert not verify_deltas(c, case.subject)
                return
            assert w.run_due() == (
                "memory_consolidation_no_change"
                if mode == "removed"
                else "memory_consolidation_committed"
            )
            last = w.latest()
            assert last
            with case.database.read_transaction() as c:
                assert verify_deltas(c, case.subject) == {last.consolidation_id: 1}
                assert (
                    c.execute("SELECT source_memory_id FROM memory_receipt_exclusions").fetchone()[
                        0
                    ]
                    == old.memory_id
                )
                rows = dict(
                    c.execute(
                        LOGICAL_MEMBERS
                        + "SELECT source_memory_id,disposition FROM logical_members "
                        "WHERE consolidation_id=?",
                        (last.consolidation_id,),
                    )
                )
                assert len(rows) == last.reviewed_count and rows[stable.memory_id] == "retained"
                assert rows.get(old.memory_id) == (
                    {"removed": None, "strengthen": "strengthened"}.get(mode, "archived_duplicate")
                )
                assert _memory_counts(c, case.subject, {old.memory_id}, 100, time.monotonic() + 10)[
                    "memory_consolidations_using_lineage"
                ] == (1 if mode == "removed" else 2)
                _review_memory_consolidation_lineage(
                    c, case.subject, {old.memory_id}, time.monotonic() + 10
                )
            store.verify_lifecycle_integrity(case.subject)
            if mode == "replace":
                assert (
                    RuntimeLogExporter(case.database).export(case.subject, actor="test").row_count
                    > 0
                )
            if mode == "tamper":
                with case.database.transaction() as c:
                    c.execute("DROP TRIGGER memory_exclusion_delete")
                    c.execute("DELETE FROM memory_receipt_exclusions")
                with pytest.raises(IntegrityError, match="exclusions"):
                    store.verify_lifecycle_integrity(case.subject)
        finally:
            w.discard_plan()


def test_sparse_summary_restore_and_subject_isolation(case: Case, tmp_path: Path) -> None:
    import io
    import sqlite3
    import zipfile

    from noyra.core.at_rest import BackupKeyring, EncryptedBackupManager
    from noyra.core.memory_receipts import LOGICAL_MEMBERS, verify_deltas
    from noyra.core.runtime_export import RuntimeLogExporter

    store = MemoryStore(case.database, clock=case.clock)
    case.memory("stable")
    event = EventStore(case.database).append(case.subject, "experience", "fixture", {})
    for text in ("episodic one", "episodic two"):
        store.create(
            case.subject,
            "episodic",
            text,
            salience=0.1,
            confidence=0.2,
            source_event_ids=(event.event_id,),
        )
    IdentityStore(case.database).ensure("other", content_hash("other"))
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        interval_seconds=0,
        incremental=True,
        delta_receipts=True,
        minimum_active_memories=0,
    )
    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            case.now += timedelta(days=181)
            assert w.run_due() == "memory_consolidation_committed"
            last = w.latest()
            assert last and len(last.summary_memory_ids) == 1
            with case.database.transaction() as c:
                assert verify_deltas(c, case.subject) == {last.consolidation_id: 1}
                assert not verify_deltas(c, "other")
                assert (
                    c.execute(
                        LOGICAL_MEMBERS
                        + "SELECT count(*) FROM logical_members WHERE disposition='summarized'"
                    ).fetchone()[0]
                    == 2
                )
                with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                    c.execute("DELETE FROM memory_receipt_exclusions")
            for subject, n in ((case.subject, 2), ("other", 0)):
                archive = RuntimeLogExporter(case.database).export(subject, actor="test")
                with zipfile.ZipFile(io.BytesIO(archive.content)) as z:
                    assert len(z.read("tables/memory_receipt_exclusions.jsonl").splitlines()) == n
        finally:
            w.discard_plan()
    key = tmp_path.parent / (tmp_path.name + ".key")
    BackupKeyring.initialize(key)
    manager = EncryptedBackupManager(tmp_path, key)
    backup = tmp_path.parent / (tmp_path.name + ".noyra-backup")
    manager.create(backup)
    restored = manager.restore(backup, tmp_path.parent / (tmp_path.name + "-restored"))
    restored_db = Database(restored / "noyra.sqlite3", strict_schema_contract=True)
    MemoryStore(restored_db).verify_lifecycle_integrity(case.subject)
    with restored_db.read_transaction() as c:
        assert verify_deltas(c, case.subject) == {last.consolidation_id: 1}


@pytest.mark.parametrize(
    "change",
    [
        "event",
        "append",
        "recall",
        "revision",
        "other",
        "freeze",
        "ddl",
        "missing",
        "rollback",
        "aba",
    ],
)
def test_fenced_promotion_only_reuses_unchanged_projection(case: Case, change: str) -> None:
    from collections.abc import Iterator

    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        interval_seconds=0,
        incremental=True,
        delta_receipts=True,
        fenced_writes=True,
    )
    memory = case.memory("original")
    store = MemoryStore(case.database, clock=case.clock)
    check = w._recheck_pages

    def intervene(*args: Any) -> Iterator[Any]:
        yield from check(*args)
        if change == "append":
            case.memory("second")
        elif change == "recall":
            store.recall(case.subject, "original", context_type="test", context_id="read")
        elif change == "revision":
            store.revise(
                memory.memory_id,
                content="new",
                status="active",
                salience=0.6,
                confidence=0.7,
                source_event_ids=store.source_event_ids(memory.memory_id),
                reason="new",
            )
        elif change == "other":
            IdentityStore(case.database).ensure("other", content_hash("other"))
            Case(case.database, case.now, "other").memory("other")
        elif change == "freeze":
            with case.database.transaction() as c:
                c.execute("UPDATE memory_plan_state SET frozen=1")
        elif change == "ddl":
            with case.database.transaction() as c:
                c.execute("CREATE TABLE unrelated_test (x INTEGER)")
        elif change == "aba":
            with case.database.transaction() as c:
                c.execute("UPDATE memories SET salience=salience")
                c.execute("DELETE FROM memory_plan_dirty")
                c.execute("UPDATE memory_plan_state SET sequence=acknowledged,pending_count=0")
        else:
            EventStore(case.database).append(case.subject, "experience", "other", {})

    with patch("noyra.mind.consolidation._OPTIMISTIC_MIN_ROWS", 1):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            previous = w.latest()
            if change == "missing":
                with case.database.transaction() as c:
                    c.execute("DROP TRIGGER fence_memory_accesses_insert")
            with (
                patch.object(w, "_recheck_pages", side_effect=intervene),
                patch.object(w, "_compare_snapshots", wraps=w._compare_snapshots) as compare,
            ):
                if change == "rollback":
                    with (
                        patch.object(w, "_write_members", side_effect=RuntimeError("stop")),
                        pytest.raises(RuntimeError, match="stop"),
                    ):
                        w.run_due()
                    assert w.latest() == previous
                else:
                    result = w.run_due()
                    if change in {"append", "revision", "recall", "freeze"}:
                        assert result is None and w.latest() == previous
                    else:
                        assert result == "memory_consolidation_no_change"
                assert compare.called == (change not in {"event", "rollback"})
                timings = w.observation()["timings"]
                assert isinstance(timings, dict) and ("fence_ms" in timings) == (
                    change in {"event", "rollback"}
                )
        finally:
            w.discard_plan()


@pytest.mark.parametrize("change", ["none", "append", "freeze", "other", "deadline", "event"])
def test_budgeted_readonly_check_never_authorizes_a_write(case: Case, change: str) -> None:
    from noyra.mind import consolidation as mod

    for name in ("first", "second", "third"):
        case.memory(name)
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        interval_seconds=60,
        incremental=True,
        cooperative=True,
        fenced_writes=True,
        budgeted=True,
    )
    with (
        patch.object(mod, "_OPTIMISTIC_MIN_ROWS", 1),
        patch.object(mod, "_PAGE_SIZE", 1),
        patch.object(mod, "_SLICE_PAGES", 1),
        patch.object(mod, "memory_pressure", return_value="normal"),
    ):
        try:
            assert w.run_due() == "memory_consolidation_no_change"
            before = snapshot(case)
            case.now += timedelta(seconds=60)
            assert w.run_due() is None
            assert w.observation()["validated_rows"] == 1
            with case.database.transaction() as c:
                if change == "freeze":
                    c.execute("UPDATE memory_plan_state SET frozen=1")
            if change == "append":
                case.memory("new")
            if change == "event":
                EventStore(case.database).append(case.subject, "experience", "fixture", {})
            if change == "other":
                IdentityStore(case.database).ensure("other", content_hash("other"))
                Case(case.database, case.now, "other").memory("foreign")
            if change == "deadline":
                case.now += timedelta(days=8)
            with patch.object(w, "_recheck_pages", wraps=w._recheck_pages) as checks:
                result = w.run_due()
                if change in {"none", "event"}:
                    assert result is None and w.observation()["validated_rows"] == 2
                    assert w.run_due() is None and w.observation()["status"] == "verified_idle"
                    assert not checks.called
                    assert (
                        snapshot(case)["memory_consolidation_members"]
                        == before["memory_consolidation_members"]
                    )
                elif change == "freeze":
                    assert result is None and w._baseline is None
                else:
                    assert checks.called
                    if change != "other":
                        assert result == "memory_consolidation_no_change"
            assert w.observation()["validated_rows"] == 0
        finally:
            w.discard_plan()


def test_memory_pressure_retry_is_bounded(case: Case) -> None:
    case.memory("one")
    w = MemoryConsolidator(
        case.database, case.subject, clock=case.clock, incremental=True, budgeted=True
    )
    with (
        patch("noyra.mind.consolidation.memory_pressure", return_value="critical") as probe,
        patch("noyra.mind.consolidation.time.monotonic", return_value=1000) as timer,
    ):
        try:
            for i in range(3):
                assert w.run_due() is None and w.latest() is None
                assert w.observation()["pressure_waits"] == i + 1
                assert w.run_due() is None and probe.call_count == i + 1
                timer.return_value += 60
            assert w.run_due() == "memory_consolidation_no_change"
            assert w.observation()["pressure_waits"] == 0
        finally:
            w.discard_plan()


def test_critical_pressure_does_not_restart_cooldown_per_batch(case: Case) -> None:
    for text in ("first", "second", "third"):
        case.memory(text)
    w = MemoryConsolidator(
        case.database,
        case.subject,
        clock=case.clock,
        incremental=True,
        budgeted=True,
        planning_batch=1,
    )
    with (
        patch("noyra.mind.consolidation.memory_pressure", return_value="critical"),
        patch("noyra.mind.consolidation.time.monotonic", return_value=1000) as timer,
    ):
        try:
            for _ in range(3):
                assert w.run_due() is None and w.observation()["status"] == "pressure_wait"
                timer.return_value += 60
            for _ in range(2):
                assert w.run_due() is None and w.observation()["status"] == "planning"
            assert w.run_due() == "memory_consolidation_no_change"
        finally:
            w.discard_plan()
