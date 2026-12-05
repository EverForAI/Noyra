from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Self

from noyra.core import Database, EventStore, IdentityStore
from noyra.core.database import CURRENT_SCHEMA_VERSION
from noyra.core.errors import IntegrityError
from noyra.core.types import canonical_json, content_hash
from noyra.mind import MemoryConsolidator, MemoryStore
from noyra.mind.types import MemoryRecord, MemoryType


class MemoryLifecycleTestCase(unittest.TestCase):
    def setUp(self: Self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_dir.name) / "noyra.sqlite3")
        self.subject_id = "Noyra-memory-lifecycle"
        IdentityStore(self.database).ensure(
            self.subject_id, content_hash({"seed": "memory-lifecycle"})
        )
        self.clock_value = "2026-08-12T00:00:00.000+00:00"
        self.events = EventStore(self.database)

    def tearDown(self: Self) -> None:
        self.temp_dir.cleanup()

    def create_memory(
        self: Self,
        content: str,
        *,
        memory_type: MemoryType = "semantic",
        salience: float = 0.5,
        confidence: float = 0.7,
        occurred_at: str | None = None,
    ) -> MemoryRecord:
        event = self.events.append(
            self.subject_id,
            "memory-evidence",
            "test",
            {"content_hash": content_hash(content)},
            occurred_at=occurred_at or self.clock_value,
        )
        store = MemoryStore(self.database, clock=lambda: occurred_at or self.clock_value)
        return store.create(
            self.subject_id,
            memory_type,
            content,
            salience=salience,
            confidence=confidence,
            source_event_ids=(event.event_id,),
        )

    def test_memory_revision_history_rejects_cross_subject_sources(self: Self) -> None:
        other_subject = "Noyra-memory-lifecycle-other"
        IdentityStore(self.database).ensure(other_subject, content_hash({"seed": other_subject}))
        foreign_event = self.events.append(
            other_subject, "memory-evidence", "test", {"content": "foreign evidence"}
        )
        memory = self.create_memory("Owned memory with a local source event.")
        with closing(sqlite3.connect(self.database.path)) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE")
            triggers = connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='trigger' "
                "AND tbl_name='memory_revisions'"
            ).fetchall()
            for (name,) in triggers:
                connection.execute(f'DROP TRIGGER "{name}"')
            connection.execute(
                "UPDATE memory_revisions SET source_event_ids_json=? "
                "WHERE memory_id=? AND revision_number=1",
                (canonical_json([foreign_event.event_id]), memory.memory_id),
            )
            connection.commit()

        with self.assertRaisesRegex(IntegrityError, "crosses a subject boundary"):
            MemoryStore(self.database).verify_lifecycle_integrity(self.subject_id)

    def test_source_event_ids_uses_the_persisted_current_revision(self: Self) -> None:
        foreign_subject = "Noyra-memory-lifecycle-orphan-revision"
        IdentityStore(self.database).ensure(
            foreign_subject, content_hash({"seed": foreign_subject})
        )
        local_event = self.events.append(
            self.subject_id, "memory-evidence", "test", {"content": "local source"}
        )
        foreign_event = self.events.append(
            foreign_subject, "memory-evidence", "test", {"content": "unselected source"}
        )
        memory = MemoryStore(self.database).create(
            self.subject_id,
            "semantic",
            "Memory with an explicit current revision.",
            salience=0.5,
            confidence=0.7,
            source_event_ids=(local_event.event_id,),
        )
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO memory_revisions(revision_id,memory_id,revision_number,content,"
                "content_hash,state_hash,salience,confidence,status,reason,source_event_ids_json,"
                "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "mrev_orphan_after_current",
                    memory.memory_id,
                    2,
                    memory.content,
                    memory.content_hash,
                    MemoryStore._state_hash(
                        memory.content, memory.salience, memory.confidence, memory.status
                    ),
                    memory.salience,
                    memory.confidence,
                    memory.status,
                    "unreferenced later revision",
                    canonical_json([foreign_event.event_id]),
                    self.clock_value,
                ),
            )

        self.assertEqual(
            MemoryStore(self.database).source_event_ids(memory.memory_id), (local_event.event_id,)
        )
        with self.assertRaisesRegex(IntegrityError, "revision history is incomplete"):
            MemoryStore(self.database).verify_lifecycle_integrity(self.subject_id)

    def test_memory_revision_integrity_checks_historical_content(self: Self) -> None:
        memory = self.create_memory("The first immutable memory revision.")
        store = MemoryStore(self.database)
        store.revise(
            memory.memory_id,
            content="The current immutable memory revision.",
            salience=memory.salience,
            confidence=memory.confidence,
            status="active",
            reason="append a current revision",
            source_event_ids=(
                self.events.append(
                    self.subject_id, "memory-evidence", "test", {"version": 2}
                ).event_id,
            ),
            expected_revision=memory.current_revision,
        )
        with closing(sqlite3.connect(self.database.path)) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE")
            triggers = connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='trigger' "
                "AND tbl_name='memory_revisions'"
            ).fetchall()
            for (name,) in triggers:
                connection.execute(f'DROP TRIGGER "{name}"')
            connection.execute(
                "UPDATE memory_revisions SET content=? WHERE memory_id=? AND revision_number=1",
                ("tampered historical content", memory.memory_id),
            )
            connection.commit()

        with self.assertRaisesRegex(IntegrityError, "content hash mismatch"):
            store.verify_lifecycle_integrity(self.subject_id)

    def test_memory_access_integrity_checks_memory_ownership(self: Self) -> None:
        other_subject = "Noyra-memory-lifecycle-access-owner"
        IdentityStore(self.database).ensure(other_subject, content_hash({"seed": other_subject}))
        foreign = MemoryStore(self.database).create(
            other_subject,
            "semantic",
            "Foreign memory access target.",
            salience=0.5,
            confidence=0.7,
            source_event_ids=(
                self.events.append(other_subject, "memory-evidence", "test", {"x": 1}).event_id,
            ),
        )
        query_hash = content_hash("local recall")
        access_hash = MemoryStore._access_hash(
            "test", "context", query_hash, 0.5, 1, self.clock_value, self.clock_value
        )
        with closing(sqlite3.connect(self.database.path)) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE")
            triggers = connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='trigger' AND tbl_name='memory_accesses'"
            ).fetchall()
            for (name,) in triggers:
                connection.execute(f'DROP TRIGGER "{name}"')
            connection.execute(
                "INSERT INTO memory_accesses(access_id,subject_id,memory_id,context_type,"
                "context_id,query_hash,relevance,access_count,state_hash,first_accessed_at,"
                "last_accessed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "macc_cross_subject",
                    self.subject_id,
                    foreign.memory_id,
                    "test",
                    "context",
                    query_hash,
                    0.5,
                    1,
                    access_hash,
                    self.clock_value,
                    self.clock_value,
                ),
            )
            connection.commit()

        with self.assertRaisesRegex(IntegrityError, "memory access ownership"):
            MemoryStore(self.database).verify_lifecycle_integrity(self.subject_id)

    def test_memory_consolidation_integrity_checks_member_ownership(self: Self) -> None:
        other_subject = "Noyra-memory-lifecycle-member-owner"
        IdentityStore(self.database).ensure(other_subject, content_hash({"seed": other_subject}))
        foreign = MemoryStore(self.database).create(
            other_subject,
            "semantic",
            "Foreign consolidation member.",
            salience=0.5,
            confidence=0.7,
            source_event_ids=(
                self.events.append(other_subject, "memory-evidence", "test", {"x": 2}).event_id,
            ),
        )
        created_at = self.clock_value
        consolidation_id = "mcon_cross_subject"
        summary = "Reviewed one cross-subject member."
        state_hash = content_hash(
            {
                "status": "no_change",
                "reviewed_count": 1,
                "archived_memory_ids": [],
                "strengthened_memory_ids": [],
                "summary_memory_ids": [],
                "summary": summary,
                "created_at": created_at,
            }
        )
        member_hash = content_hash(
            {
                "source_memory_id": foreign.memory_id,
                "result_memory_id": foreign.memory_id,
                "disposition": "retained",
                "reason": "retained",
                "created_at": created_at,
            }
        )
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO memory_consolidation_runs(consolidation_id,subject_id,"
                "idempotency_key,status,reviewed_count,archived_memory_ids_json,"
                "strengthened_memory_ids_json,summary_memory_ids_json,summary,state_hash,"
                "created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    consolidation_id,
                    self.subject_id,
                    "memory-consolidation:cross-subject",
                    "no_change",
                    1,
                    "[]",
                    "[]",
                    "[]",
                    summary,
                    state_hash,
                    created_at,
                ),
            )
            connection.execute(
                "INSERT INTO memory_consolidation_members(member_id,consolidation_id,"
                "source_memory_id,result_memory_id,disposition,reason,state_hash,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    "mconmember_cross_subject",
                    consolidation_id,
                    foreign.memory_id,
                    foreign.memory_id,
                    "retained",
                    "retained",
                    member_hash,
                    created_at,
                ),
            )

        with self.assertRaisesRegex(IntegrityError, "member source memory ownership"):
            MemoryStore(self.database).verify_lifecycle_integrity(self.subject_id)

    def test_contextual_recall_ranks_matches_and_records_access(self: Self) -> None:
        store = MemoryStore(self.database, clock=lambda: self.clock_value)
        related = self.create_memory(
            "Renewable storage evidence changed the energy forecast.", salience=0.55
        )
        self.create_memory("A conversation about poetry and color.", salience=0.9)
        recalls = store.recall(
            self.subject_id,
            "energy storage forecast",
            context_type="test",
            context_id="context-1",
            limit=4,
        )
        self.assertEqual(recalls[0].memory.memory_id, related.memory_id)
        self.assertGreater(recalls[0].lexical_score, 0)
        store.recall(
            self.subject_id,
            "energy storage forecast",
            context_type="test",
            context_id="context-1",
            limit=4,
        )
        history = store.access_history(related.memory_id)
        self.assertEqual(history[0]["access_count"], 2)
        self.assertEqual(len(history[0]["query_hash"]), 64)

    def test_recall_type_filter_is_allowlisted_and_keeps_typed_results(self: Self) -> None:
        store = MemoryStore(self.database, clock=lambda: self.clock_value)
        semantic = self.create_memory(
            "The rare memorytype marker appears in this fact.", memory_type="semantic"
        )
        self.create_memory(
            "The rare memorytype marker appears in this episode.", memory_type="episodic"
        )

        recalls = store.recall(
            self.subject_id,
            "rare memorytype marker",
            context_type="test",
            context_id="typed-filter",
            memory_types=("semantic",),
            record_access=False,
        )
        self.assertEqual([item.memory.memory_id for item in recalls], [semantic.memory_id])
        memory_types = ("semantic'legacy",)
        with (
            self.subTest(memory_types=memory_types),
            self.assertRaisesRegex(ValueError, "type filter"),
        ):
            store.recall(
                self.subject_id,
                "rare memorytype marker",
                context_type="test",
                context_id="invalid-filter",
                memory_types=memory_types,
                record_access=False,
            )

    def test_owned_id_query_rejects_unknown_sql_selector(self: Self) -> None:
        with self.assertRaisesRegex(IntegrityError, "source selector is invalid"):
            MemoryStore._verify_owned_ids(
                object(),
                "memories'legacy",
                "memory_id",
                self.subject_id,
                (),
                "test memory source",
            )

    def test_repeated_recall_strengthens_memory_during_consolidation(self: Self) -> None:
        store = MemoryStore(self.database, clock=lambda: self.clock_value)
        memory = self.create_memory("A repeatedly useful procedural clue.", salience=0.4)
        for index in range(3):
            store.recall(
                self.subject_id,
                "procedural clue useful",
                context_type="test",
                context_id=f"context-{index}",
                limit=1,
            )
        later = "2026-08-13T00:00:00.000+00:00"
        consolidator = MemoryConsolidator(
            self.database,
            self.subject_id,
            clock=lambda: later,
            interval_seconds=0,
            minimum_active_memories=1,
        )
        self.assertEqual(consolidator.run_due(), "memory_consolidation_committed")
        revised = MemoryStore(self.database).get(memory.memory_id)
        self.assertGreater(revised.salience, 0.4)
        self.assertEqual(revised.status, "active")
        latest = consolidator.latest()
        assert latest is not None
        self.assertEqual(latest.strengthened_memory_ids, (memory.memory_id,))

    def test_duplicate_and_stale_weak_memory_are_archived_without_deletion(self: Self) -> None:
        old = (datetime.fromisoformat(self.clock_value) - timedelta(days=365)).isoformat(
            timespec="milliseconds"
        )
        first = self.create_memory("The same exact episode.", memory_type="episodic")
        duplicate = self.create_memory("The same exact episode.", memory_type="episodic")
        stale = self.create_memory(
            "A weak old detail.",
            memory_type="episodic",
            salience=0.1,
            confidence=0.3,
            occurred_at=old,
        )
        self.create_memory("A retained anchor memory.", salience=0.8)
        consolidator = MemoryConsolidator(
            self.database,
            self.subject_id,
            clock=lambda: self.clock_value,
            interval_seconds=0,
            archive_after_days=180,
            minimum_active_memories=1,
        )
        self.assertEqual(consolidator.run_due(), "memory_consolidation_committed")
        statuses = {
            item.memory_id: item.status
            for item in (
                MemoryStore(self.database).get(first.memory_id),
                MemoryStore(self.database).get(duplicate.memory_id),
                MemoryStore(self.database).get(stale.memory_id),
            )
        }
        self.assertEqual(list(statuses.values()).count("archived"), 2)
        with self.database.connection() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM memories WHERE subject_id = ?", (self.subject_id,)
                ).fetchone()[0],
                4,
            )
        archived = MemoryStore(self.database).search(self.subject_id, query="weak old")
        self.assertEqual(archived, [])

    def test_memory_lifecycle_integrity_detects_access_tampering(self: Self) -> None:
        store = MemoryStore(self.database, clock=lambda: self.clock_value)
        memory = self.create_memory("Integrity relevant memory.")
        store.recall(
            self.subject_id,
            "integrity relevant",
            context_type="test",
            context_id="integrity",
        )
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE memory_accesses SET access_count = 99 WHERE memory_id = ?",
                (memory.memory_id,),
            )
        with self.assertRaises(IntegrityError):
            store.verify_lifecycle_integrity(self.subject_id)

    def test_memory_lifecycle_integrity_rejects_corrupt_access_numbers(self: Self) -> None:
        store = MemoryStore(self.database, clock=lambda: self.clock_value)
        memory = self.create_memory("Persisted access parser fixture.")
        store.recall(
            self.subject_id,
            "persisted access parser",
            context_type="test",
            context_id="numeric-corruption",
        )
        with self.database.connection() as connection:
            original = dict(
                connection.execute(
                    "SELECT * FROM memory_accesses WHERE memory_id = ?", (memory.memory_id,)
                ).fetchone()
            )
        for column, value in (("relevance", "nan"), ("access_count", 1.5)):
            with self.subTest(column=column):
                with self.database.transaction() as connection:
                    connection.execute("PRAGMA ignore_check_constraints = ON")
                    connection.execute(
                        f'UPDATE memory_accesses SET "{column}" = ? WHERE memory_id = ?',
                        (value, memory.memory_id),
                    )
                with self.assertRaises(IntegrityError):
                    store.verify_lifecycle_integrity(self.subject_id)
                with self.database.transaction() as connection:
                    connection.execute(
                        f'UPDATE memory_accesses SET "{column}" = ? WHERE memory_id = ?',
                        (original[column], memory.memory_id),
                    )

    def test_memory_lifecycle_integrity_rejects_corrupt_consolidation_fields(self: Self) -> None:
        self.create_memory("Consolidation parser fixture.")
        consolidator = MemoryConsolidator(
            self.database,
            self.subject_id,
            clock=lambda: self.clock_value,
            interval_seconds=0,
        )
        consolidator.run_due()
        store = MemoryStore(self.database)
        with self.database.transaction() as connection:
            connection.execute("DROP TRIGGER prevent_memory_consolidation_update")
            row = dict(
                connection.execute(
                    "SELECT * FROM memory_consolidation_runs WHERE subject_id = ?",
                    (self.subject_id,),
                ).fetchone()
            )
        cases = (
            ("archived_memory_ids_json", "{"),
            ("status", "invalid"),
            ("reviewed_count", 1.5),
        )
        for column, value in cases:
            with self.subTest(column=column):
                with self.database.transaction() as connection:
                    connection.execute("PRAGMA ignore_check_constraints = ON")
                    connection.execute(
                        f'UPDATE memory_consolidation_runs SET "{column}" = ? '
                        "WHERE consolidation_id = ?",
                        (value, row["consolidation_id"]),
                    )
                with self.assertRaises(IntegrityError):
                    store.verify_lifecycle_integrity(self.subject_id)
                with self.database.transaction() as connection:
                    connection.execute(
                        f'UPDATE memory_consolidation_runs SET "{column}" = ? '
                        "WHERE consolidation_id = ?",
                        (row[column], row["consolidation_id"]),
                    )

    def test_schema_version_sixteen_and_append_only_consolidation(self: Self) -> None:
        with self.database.connection() as connection:
            version = connection.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()[0]
        self.assertEqual(int(version), CURRENT_SCHEMA_VERSION)
        self.create_memory("One consolidation fixture.")
        consolidator = MemoryConsolidator(
            self.database,
            self.subject_id,
            clock=lambda: self.clock_value,
            interval_seconds=0,
        )
        consolidator.run_due()
        with (
            self.assertRaises(sqlite3.IntegrityError),
            self.database.transaction() as connection,
        ):
            connection.execute("DELETE FROM memory_consolidation_runs")


if __name__ == "__main__":
    unittest.main()
