from __future__ import annotations

import json
import sqlite3
from bisect import insort
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.events import EventStore
from noyra.core.source_provenance import MAX_SOURCE_EVENT_IDS
from noyra.core.types import canonical_json, content_hash, new_id, utc_now

from .memory import MemoryStore
from .types import MemoryConsolidationRecord, MemoryRecord

_PAGE_SIZE = 64


class _SnapshotChanged(Exception):
    """The selected plan no longer describes the active memory set."""


@dataclass(frozen=True, slots=True)
class _ConsolidationCandidate:
    memory: MemoryRecord  # Metadata only; never retain the body across pages.
    normalized_hash: str
    sources_hash: str
    access_count: int


class MemoryConsolidator:
    """Deterministically decays, strengthens, and summarizes long-term memory state."""

    def __init__(
        self,
        database: Database,
        subject_id: str,
        *,
        clock: Callable[[], str] = utc_now,
        interval_seconds: float = 86_400,
        stale_after_days: float = 30,
        archive_after_days: float = 180,
        minimum_active_memories: int = 24,
    ):
        self.database = database
        self.subject_id = subject_id
        self.clock = clock
        self.interval_seconds = interval_seconds
        self.stale_after_days = stale_after_days
        self.archive_after_days = archive_after_days
        self.minimum_active_memories = minimum_active_memories
        self.memories = MemoryStore(database, clock=clock)
        self.events = EventStore(database)

    def run_due(self) -> str | None:
        latest = self.latest()
        if not self._due_after(latest, self.clock()):
            return None
        candidates = self._candidates()
        try:
            return self._commit(self._round_key(latest), candidates)
        except _SnapshotChanged:
            # The entire transaction rolled back, including earlier pages.
            # Let the next tick replan rather than retrying under contention.
            return None

    @staticmethod
    def _round_key(previous: MemoryConsolidationRecord | None) -> str:
        predecessor = "initial" if previous is None else previous.consolidation_id
        return f"memory-consolidation:v2:after:{predecessor}"

    def _latest_connection(
        self, connection: sqlite3.Connection
    ) -> MemoryConsolidationRecord | None:
        # Commit order identifies the predecessor even when timestamps tie or
        # callers express an instant using different timezone offsets.
        row = connection.execute(
            "SELECT * FROM memory_consolidation_runs WHERE subject_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (self.subject_id,),
        ).fetchone()
        return MemoryStore._consolidation_from_row(row) if row is not None else None

    def latest(self) -> MemoryConsolidationRecord | None:
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_consolidation_runs WHERE subject_id=? ORDER BY rowid DESC",
                (self.subject_id,),
            )
            latest = None
            for row in rows:
                record = MemoryStore._consolidation_from_row(row)
                if latest is None:
                    latest = record
            # Preserve the former history-wide hash checks while choosing the
            # predecessor by commit order rather than timestamp string order.
            return latest

    def _is_due(self) -> bool:
        return self._due_after(self.latest(), self.clock())

    def _due_after(self, latest: MemoryConsolidationRecord | None, now: str) -> bool:
        if latest is None:
            return True
        elapsed = self._parse_time(now) - self._parse_time(latest.created_at)
        return elapsed.total_seconds() >= self.interval_seconds

    def _rows(self, connection: sqlite3.Connection, ids: list[str] | None = None) -> sqlite3.Cursor:
        clause = ""
        if ids is not None:
            clause = " AND m.memory_id IN (" + ",".join("?" for _ in ids) + ")"
        return connection.execute(
            """SELECT m.*, COALESCE((SELECT SUM(a.access_count) FROM memory_accesses a
                   WHERE a.memory_id=m.memory_id),0) AS total_access_count,
                   r.source_event_ids_json
               FROM memories m LEFT JOIN memory_revisions r
                 ON r.memory_id=m.memory_id AND r.revision_number=m.current_revision
               WHERE m.subject_id=? AND m.status='active'"""
            + clause,
            (self.subject_id, *(ids or [])),
        )

    @staticmethod
    def _decode(row: sqlite3.Row) -> tuple[MemoryRecord, tuple[str, ...]]:
        memory = MemoryStore._from_row(row)
        if row["source_event_ids_json"] is None:
            raise IntegrityError(f"memory revision is missing: {memory.memory_id}")
        sources = json.loads(row["source_event_ids_json"])
        if not isinstance(sources, list) or not all(isinstance(item, str) for item in sources):
            raise IntegrityError(f"memory sources are invalid: {memory.memory_id}")
        return memory, tuple(sources)

    def _candidates(self) -> list[_ConsolidationCandidate]:
        candidates = []
        with self.database.read_transaction() as connection:
            for row in self._rows(connection):
                memory, sources = self._decode(row)
                normalized = " ".join(memory.content.casefold().split())
                candidates.append(
                    _ConsolidationCandidate(
                        replace(memory, content=""),
                        content_hash(normalized),
                        content_hash(sources),
                        int(row["total_access_count"]),
                    )
                )
        candidates.sort(key=lambda c: (c.memory.updated_at, c.memory.memory_id))
        return candidates

    def _recheck_pages(
        self, connection: sqlite3.Connection, candidates: list[_ConsolidationCandidate]
    ) -> Iterator[tuple[_ConsolidationCandidate, MemoryRecord, tuple[str, ...]]]:
        count = connection.execute(
            "SELECT COUNT(*) FROM memories WHERE subject_id=? AND status='active'",
            (self.subject_id,),
        ).fetchone()[0]
        if count != len(candidates):
            raise _SnapshotChanged
        for offset in range(0, len(candidates), _PAGE_SIZE):
            page = candidates[offset : offset + _PAGE_SIZE]
            rows = {
                row["memory_id"]: row
                for row in self._rows(connection, [item.memory.memory_id for item in page])
            }
            for item in page:
                row = rows.get(item.memory.memory_id)
                if row is None:
                    raise _SnapshotChanged
                memory, sources = self._decode(row)
                if (
                    replace(memory, content="") != item.memory
                    or content_hash(sources) != item.sources_hash
                    or int(row["total_access_count"]) != item.access_count
                ):
                    raise _SnapshotChanged
                yield item, memory, sources
            rows.clear()

    def _commit(self, key: str, candidates: list[_ConsolidationCandidate]) -> str | None:
        # Compute one global winner, including duplicates on opposite pages.
        winners: dict[tuple[str, str], tuple[float, float, int, str, str]] = {}
        for item in candidates:
            m = item.memory
            group = (m.memory_type, item.normalized_hash)
            rank = (-m.confidence, -m.salience, -item.access_count, m.created_at, m.memory_id)
            if group not in winners or rank < winners[group]:
                winners[group] = rank

        archived: list[str] = []
        strengthened: list[str] = []
        summary_ids: list[str] = []
        active_count = len(candidates)
        reviewed_count = len(candidates)
        with self.database.transaction() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM memory_consolidation_runs WHERE subject_id = ? "
                    "AND idempotency_key = ?",
                    (self.subject_id, key),
                ).fetchone()
                is not None
            ):
                return "memory_consolidation_replayed"
            # BEGIN IMMEDIATE serializes the predecessor check with all memory,
            # event and receipt writes. A stale worker must not start a new
            # round after another worker has already settled the selected one.
            previous = self._latest_connection(connection)
            now = self.clock()
            if key != self._round_key(previous) or not self._due_after(previous, now):
                return None
            current = self._parse_time(now)
            # Clusters describe the original snapshot, not the shrinking set
            # of active rows. Preserve the eight smallest IDs across all pages.
            clusters: dict[str, list[str]] = defaultdict(list)
            for item in candidates:
                m = item.memory
                if item.access_count or m.salience >= 0.3 or m.confidence >= 0.55:
                    continue
                if (
                    max(0.0, (current - self._parse_time(m.updated_at)).total_seconds() / 86400)
                    >= self.stale_after_days
                ):
                    group_ids = clusters[m.memory_type]
                    insort(group_ids, m.memory_id)
                    del group_ids[8:]
            summaries: dict[str, str] = {}
            event = self.events._append_connection(
                connection,
                self.subject_id,
                "memory_consolidation",
                "memory_supervisor",
                {"idempotency_key": key, "reviewed_count": reviewed_count},
                privacy_level="private",
                causal_parent_ids=(),
                occurred_at=now,
                event_id=None,
            )
            dispositions: list[tuple[str, str | None, str, str]] = []
            for candidate, memory, revision_sources in self._recheck_pages(connection, candidates):
                if len(revision_sources) < MAX_SOURCE_EVENT_IDS:
                    revision_sources = (*revision_sources, event.event_id)
                # At capacity the consolidation run and member still record the operation.
                age_days = max(
                    0.0,
                    (current - self._parse_time(memory.updated_at)).total_seconds() / 86_400,
                )
                duplicate_keeper = winners[(memory.memory_type, candidate.normalized_hash)][-1]
                if duplicate_keeper != memory.memory_id:
                    self.memories._revise_connection(
                        connection,
                        memory.memory_id,
                        content=memory.content,
                        salience=memory.salience,
                        confidence=memory.confidence,
                        status="archived",
                        reason=f"duplicate consolidated into {duplicate_keeper}",
                        source_event_ids=revision_sources,
                        expected_revision=memory.current_revision,
                    )
                    archived.append(memory.memory_id)
                    active_count -= 1
                    dispositions.append(
                        (
                            memory.memory_id,
                            duplicate_keeper,
                            "archived_duplicate",
                            "exact duplicate",
                        )
                    )
                    continue
                if candidate.access_count >= 3 and memory.salience < 0.95:
                    revised = self.memories._revise_connection(
                        connection,
                        memory.memory_id,
                        content=memory.content,
                        salience=min(
                            0.95, memory.salience + min(0.12, candidate.access_count * 0.02)
                        ),
                        confidence=memory.confidence,
                        status="active",
                        reason="repeated contextual recall strengthened accessibility",
                        source_event_ids=revision_sources,
                        expected_revision=memory.current_revision,
                    )
                    strengthened.append(revised.memory_id)
                    dispositions.append(
                        (memory.memory_id, memory.memory_id, "strengthened", "repeated recall")
                    )
                    continue
                forgettable = memory.memory_type in {"episodic", "reflection", "prediction"}
                stale = age_days >= self.archive_after_days and candidate.access_count == 0
                weak = memory.salience < 0.3 and memory.confidence < 0.55
                if forgettable and stale and weak and active_count > self.minimum_active_memories:
                    cluster = clusters[memory.memory_type]
                    summary_memory_id = summaries.get(memory.memory_type)
                    if len(cluster) >= 2 and summary_memory_id is None:
                        summary_content = "Consolidated memory cluster: " + ", ".join(cluster)
                        existing_summary = connection.execute(
                            "SELECT memory_id FROM memories WHERE subject_id = ? "
                            "AND content_hash = ? LIMIT 1",
                            (self.subject_id, content_hash(summary_content)),
                        ).fetchone()
                        if existing_summary is None:
                            summary_memory = self.memories._create_connection(
                                connection,
                                self.subject_id,
                                "reflection",
                                summary_content,
                                salience=0.45,
                                confidence=0.45,
                                source_event_ids=(event.event_id,),
                                reason="deterministic consolidation of low-access memories",
                            )
                            summary_memory_id = summary_memory.memory_id
                            summary_ids.append(summary_memory.memory_id)
                        else:
                            summary_memory_id = str(existing_summary["memory_id"])
                        summaries[memory.memory_type] = summary_memory_id
                    self.memories._revise_connection(
                        connection,
                        memory.memory_id,
                        content=memory.content,
                        salience=memory.salience,
                        confidence=memory.confidence,
                        status="archived",
                        reason="inactive low-salience memory moved out of active recall",
                        source_event_ids=revision_sources,
                        expected_revision=memory.current_revision,
                    )
                    archived.append(memory.memory_id)
                    active_count -= 1
                    dispositions.append(
                        (
                            memory.memory_id,
                            summary_memory_id,
                            "summarized",
                            "archived without deleting history",
                        )
                    )
                else:
                    dispositions.append(
                        (memory.memory_id, memory.memory_id, "retained", "retained")
                    )
            status = "committed" if archived or strengthened or summary_ids else "no_change"
            summary = (
                f"Reviewed {reviewed_count} memories; archived {len(archived)}, "
                f"strengthened {len(strengthened)}, created {len(summary_ids)} summaries."
            )
            consolidation_id = new_id("mcon")
            state_hash = self._state_hash(
                status,
                reviewed_count,
                tuple(archived),
                tuple(strengthened),
                tuple(summary_ids),
                summary,
                now,
            )
            connection.execute(
                """INSERT INTO memory_consolidation_runs(
                    consolidation_id, subject_id, idempotency_key, status, reviewed_count,
                    archived_memory_ids_json, strengthened_memory_ids_json,
                    summary_memory_ids_json, summary, state_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    consolidation_id,
                    self.subject_id,
                    key,
                    status,
                    reviewed_count,
                    canonical_json(archived),
                    canonical_json(strengthened),
                    canonical_json(summary_ids),
                    summary,
                    state_hash,
                    now,
                ),
            )
            for source_id, result_id, disposition, reason in dispositions:
                member_hash = content_hash(
                    {
                        "source_memory_id": source_id,
                        "result_memory_id": result_id,
                        "disposition": disposition,
                        "reason": reason,
                        "created_at": now,
                    }
                )
                connection.execute(
                    """INSERT INTO memory_consolidation_members(
                        member_id, consolidation_id, source_memory_id, result_memory_id,
                        disposition, reason, state_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        new_id("mconmember"),
                        consolidation_id,
                        source_id,
                        result_id,
                        disposition,
                        reason,
                        member_hash,
                        now,
                    ),
                )
        return f"memory_consolidation_{status}"

    @staticmethod
    def _state_hash(
        status: str,
        reviewed_count: int,
        archived: tuple[str, ...],
        strengthened: tuple[str, ...],
        summaries: tuple[str, ...],
        summary: str,
        created_at: str,
    ) -> str:
        return content_hash(
            {
                "status": status,
                "reviewed_count": reviewed_count,
                "archived_memory_ids": list(archived),
                "strengthened_memory_ids": list(strengthened),
                "summary_memory_ids": list(summaries),
                "summary": summary,
                "created_at": created_at,
            }
        )

    @staticmethod
    def _parse_time(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("memory consolidation time requires a timezone")
        return parsed.astimezone(UTC)
