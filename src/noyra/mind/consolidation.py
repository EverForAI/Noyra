from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
from bisect import insort
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import zip_longest

from noyra.core.admission import current_commit_scope
from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.events import EventStore
from noyra.core.memory_maintenance import (
    PlanBoundary,
    acknowledge_in_transaction,
    memory_pressure,
    plan_boundary,
    writer_fence,
)
from noyra.core.memory_receipts import membership, mixed_seal, seal, sparse_seal
from noyra.core.private_sources import assert_private_inputs_available
from noyra.core.source_provenance import MAX_SOURCE_EVENT_IDS
from noyra.core.types import canonical_json, content_hash, new_id, utc_now

from .memory import MemoryStore
from .plan_pages import PlanPages, PlanUnavailable
from .types import MemoryConsolidationRecord, MemoryRecord

_ROW_ENCODER = json.JSONEncoder(allow_nan=False, ensure_ascii=False, separators=(",", ":"))
_PAGE_SIZE = 64
_SLICE_PAGES = 128
_OPTIMISTIC_MIN_ROWS = 1024
_MAX_RESIDENT_BYTES = 64 * 1024 * 1024


class _IdleCheck(Exception):
    """Scheduling only: no new round, receipt, acknowledgement or success."""


class _YieldWriter(Exception):
    """One bounded courtesy delay before the serialized fallback."""


class _SnapshotChanged(Exception):
    """The selected plan no longer describes the active memory set."""


@dataclass(frozen=True, slots=True)
class _Entry:
    memory_id: str
    fingerprint: bytes
    access_count: int
    keeper: str
    position: int


class _Prepared:
    # A flat ID/action vector and one round prefix avoid per-row UUIDs for each
    # retained row. The same index binds receipts to the verified traversal.
    def __init__(self) -> None:
        self.rows: list[str | _Entry] = []
        self.root: str | None = None
        self.inherit = 0
        self.excluded: set[str] = set()
        self.explicit: list[int] = []
        # One random namespace per round keeps inserts on adjacent PK leaves.
        # Retain the 32-hex wire shape; these are opaque internal IDs, not secrets.
        self.prefix = "mconmember_" + uuid.uuid4().hex[:24]

    def append(self, item: _Entry, retained: bool) -> None:
        self.rows.append(item.memory_id if retained else item)

    def receipt(self, index: int, source: str) -> str:
        row = self.rows[index]
        if (row if isinstance(row, str) else row.memory_id) != source:
            raise IntegrityError("consolidation plan order changed")
        return self.prefix + format(index, "08x") if index < 2**32 else new_id("mconmember")


class _Plan:
    """Disposable private metadata only. No source text, no persistent sidecar."""

    def __init__(self, key: str, pages: PlanPages | None = None):
        self.storage = pages
        self.key = key
        self.generation: str | None = None
        self.water = -1
        self.full_receipts: tuple[str, int, str, int] | None = None
        self.anchor: str | None = None
        self.idle_checks = 0
        self.scan_after: str | None = None
        self.scan_count = 0
        self.scan_fence: tuple[int, int, PlanBoundary] | None = None
        self.checked_at: float | None = None
        self.seal = -1
        self.refresh_input: PlanBoundary | None = None
        self.cursor: int | None = None
        self.db = pages.db if pages else sqlite3.connect(":memory:", check_same_thread=False)
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute("""CREATE TABLE plan (
            id TEXT PRIMARY KEY, kind TEXT, digest BLOB, fingerprint BLOB,
            confidence REAL, salience REAL, uses INTEGER, created TEXT, updated TEXT,
            position INTEGER
        ) WITHOUT ROWID""")

    def close(self) -> None:
        if self.storage is not None:
            self.storage.close()
        else:
            self.db.close()

    def check_storage(self) -> None:
        if self.storage is not None:
            self.storage.check()

    def __len__(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM plan").fetchone()[0])

    def finish(self) -> None:
        # Rank globally before acquiring the subject write lock. Store only
        # non-identity mappings so the common all-unique case stays small.
        self.db.execute("""CREATE TABLE duplicates AS SELECT id,keeper FROM (
            SELECT id,first_value(id) OVER (PARTITION BY kind,digest ORDER BY
                confidence DESC,salience DESC,uses DESC,created,id) keeper FROM plan
        ) WHERE id!=keeper""")
        self.db.execute("CREATE UNIQUE INDEX duplicate_ids ON duplicates(id)")
        self.db.execute("CREATE INDEX plan_order ON plan(updated,id)")
        self.db.commit()

    def retain(self) -> bool:
        # Bound cross-round residency independently of the cold planning path.
        page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
        if (self.storage is None or self.storage.directory is None) and self.db.execute(
            "PRAGMA page_count"
        ).fetchone()[0] * page_size > _MAX_RESIDENT_BYTES:
            return False
        self.seal = self.db.total_changes
        return True

    def reusable(self) -> bool:
        # A closed or modified private cache is disposable. Never suppress
        # errors on the authoritative subject database.
        try:
            return self.seal == self.db.total_changes and not self.db.in_transaction
        except sqlite3.ProgrammingError:
            return False

    def rerank(self, groups: set[tuple[str, bytes]]) -> None:
        for group in groups:
            ordered = self.db.execute(
                "SELECT id FROM plan WHERE kind=? AND digest=? ORDER BY "
                "confidence DESC,salience DESC,uses DESC,created,id",
                group,
            )
            winner = ordered.fetchone()
            if winner is not None:
                self.db.execute("DELETE FROM duplicates WHERE id=?", winner)
                self.db.executemany(
                    "INSERT OR REPLACE INTO duplicates VALUES(?,?)",
                    ((row[0], winner[0]) for row in ordered),
                )

    def pages(self) -> Iterator[list[_Entry]]:
        cursor = self.db.execute("""
            SELECT p.id,p.fingerprint,p.uses,coalesce(d.keeper,p.id),p.position
            FROM plan p LEFT JOIN duplicates d ON d.id=p.id ORDER BY p.updated,p.id""")
        while rows := cursor.fetchmany(_PAGE_SIZE):
            yield [_Entry(*row) for row in rows]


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
        planning_batch: int | None = None,
        incremental: bool = False,
        protected_pages: bool = False,
        cooperative: bool = False,
        delta_receipts: bool = False,
        fenced_writes: bool = False,
        budgeted: bool = False,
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
        self.planning_batch = planning_batch
        self.incremental = incremental
        self.protected_pages = protected_pages and incremental
        self.cooperative = cooperative and incremental
        self.delta_receipts = delta_receipts and incremental
        self.fenced_writes = fenced_writes and incremental
        self.budgeted = budgeted and incremental
        self._pressure = "unknown"
        self._scan_progress = 0
        self._pressure_waits = 0
        self._reduced_round: str | None = None
        self._yielded_key: str | None = None
        self._yield_until = 0.0
        self._idle_checks = 0
        self._deferred_until = 0.0
        self._metrics_lock = threading.Lock()
        self._deferrals = 0
        self._success_at: str | None = None
        self._mode = "pending" if self.protected_pages else "memory"
        self._fallback: str | None = None
        self._status = "idle"
        self._times: dict[str, int] = {}
        self._started = 0.0
        self._baseline: _Plan | None = None
        self._plan: _Plan | None = None
        self._retry_whole = False

    def discard_plan(self) -> None:
        if self._baseline is not None:
            self._baseline.close()
            self._baseline = None
        if self._plan is not None:
            self._plan.close()
            self._plan = None
        self._retry_whole = False
        with self._metrics_lock:
            self._idle_checks = 0

    def _new_plan(self, key: str) -> _Plan:
        if not self.protected_pages:
            return _Plan(key)
        pages = PlanPages(self.database.path.parent, self.subject_id)
        with self._metrics_lock:
            self._mode = "protected" if pages.directory is not None else "memory_fallback"
            self._fallback = pages.fallback_reason
        try:
            if self._pressure in {"critical", "low"}:
                pages.db.execute("PRAGMA cache_size=-4096")
            return _Plan(key, pages)
        except BaseException:
            pages.close()
            raise

    def observation(self) -> dict[str, object]:
        # Process-local only. Never serialize exception text or subject identifiers.
        with self._metrics_lock:
            return {
                "status": self._status,
                "idle_checks": self._idle_checks,
                "pressure": self._pressure,
                "pressure_waits": self._pressure_waits,
                "validated_rows": self._scan_progress if self._status == "validating" else 0,
                "writer_retry_seconds": max(0, math.ceil(self._yield_until - time.monotonic()))
                if self._status == "yielded"
                else 0,
                "last_mode": self._mode,
                "fallback_reason": self._fallback,
                "consecutive_deferrals": self._deferrals,
                "reason": "memory_pressure"
                if self._status == "pressure_wait"
                else "cache_unavailable"
                if self._deferrals
                else None,
                "retry_after_seconds": max(0, math.ceil(self._deferred_until - time.monotonic())),
                "last_success_at": self._success_at,
                "timings": self._times.copy(),
            }

    def _elapsed(self, key: str, start: float) -> None:
        with self._metrics_lock:
            self._times[key] = round((time.perf_counter() - start) * 1000)

    def run_due(self) -> str | None:
        with self._metrics_lock:
            if self._deferred_until and time.monotonic() < self._deferred_until:
                return None
            self._deferred_until = 0.0
            self._started = time.perf_counter()
        try:
            result = self._run_due()
        except PlanUnavailable:
            self.discard_plan()
            with self._metrics_lock:
                self._deferred_until = time.monotonic() + 300
                self._deferrals += 1
                self._status = "deferred"
            return None
        except BaseException:
            with self._metrics_lock:
                self._status = "failed"
            raise
        else:
            with self._metrics_lock:
                if result in {"memory_consolidation_committed", "memory_consolidation_no_change"}:
                    self._success_at = utc_now()
                    self._reduced_round = None
                    self._idle_checks = 0
                    self._yielded_key = None
                    self._yield_until = 0.0
                    self._deferrals = 0
                    self._status = "completed"
                elif self._status == "running":
                    self._status = (
                        "retry"
                        if self._retry_whole
                        else "planning"
                        if self._plan is not None
                        else "idle"
                    )
            return result

    def _run_due(self) -> str | None:
        latest = self.latest()
        key = self._round_key(latest)
        due = self._due_after(latest, self.clock())
        generation = None
        if self.incremental:
            with self.database.read_transaction() as c:
                state = c.execute(
                    "SELECT generation,frozen,sequence,acknowledged,rebuild_required,"
                    "pending_count,overflow FROM memory_plan_state WHERE subject_id=?",
                    (self.subject_id,),
                ).fetchone()
            if state is None or state["frozen"]:
                self.discard_plan()
                with self._metrics_lock:
                    self._status = "suspended"
                return None
            generation = state["generation"]
            if any(
                p is not None and p.generation != generation for p in (self._plan, self._baseline)
            ):
                self.discard_plan()
            base = self._baseline
            if due and self.cooperative:
                if self._yielded_key == key and time.monotonic() < self._yield_until:
                    with self._metrics_lock:
                        self._status = "yielded"
                    return None
                if (
                    base is not None
                    and base.checked_at is not None
                    and latest is not None
                    and base.anchor == latest.consolidation_id
                    and (
                        self._parse_time(self.clock()) - self._parse_time(latest.created_at)
                    ).total_seconds()
                    < min(7 * self.interval_seconds, 7 * 86400)
                    and time.monotonic() - base.checked_at < self.interval_seconds
                    # New work must not be hidden by a previous idle check.
                    and state["sequence"] == state["acknowledged"] == base.water
                    and not state["rebuild_required"]
                    and not state["pending_count"]
                    and not state["overflow"]
                ):
                    return None
        if self._plan is not None and (not due or self._plan.key != key):
            self.discard_plan()
        if not due:
            with self._metrics_lock:
                self._status = "idle"
            return None
        with self._metrics_lock:
            self._status = "running"
            self._times = {}
        if self.budgeted:
            pressure = memory_pressure()
            with self._metrics_lock:
                self._pressure = pressure
                if pressure != "critical":
                    self._reduced_round = None
                if (
                    pressure == "critical"
                    and self._reduced_round != key
                    and self._pressure_waits < 3
                ):
                    self._pressure_waits += 1
                    self._deferred_until = time.monotonic() + 60
                    self._status = "pressure_wait"
                    return None
                self._pressure_waits = 0
                if pressure == "critical":
                    self._reduced_round = key
        plan = self._take_baseline() if self.incremental else None
        if plan is None:
            if self.planning_batch is None or self._retry_whole:
                plan = self._candidates()
            else:
                plan = self._plan if self._plan is not None else self._new_plan(key)
                self._plan = None
                plan.generation = generation
                try:
                    batch = max(1, self.planning_batch)
                    if self._pressure in {"critical", "low"}:
                        batch = min(batch, 256)
                    if not self._extend(plan, batch):
                        self._plan = plan
                        self._elapsed("planning_ms", self._started)
                        return None
                    plan.finish()
                except BaseException:
                    plan.close()
                    raise
            plan.generation = generation
            if self.incremental:
                try:
                    plan.db.execute("CREATE INDEX plan_groups ON plan(kind,digest)")
                except BaseException:
                    plan.close()
                    raise
        try:
            plan.check_storage()
            retain = self.incremental and plan.retain()
            self._elapsed("planning_ms", self._started)
            if self.budgeted and plan.storage is not None:
                plan.db.execute(
                    "PRAGMA cache_size=-4096"
                    if self._pressure in {"critical", "low"}
                    else "PRAGMA cache_size=-16384"
                )
            if (
                retain
                and self.budgeted
                and self.cooperative
                and self.fenced_writes
                and plan.anchor
                and plan.refresh_input is not None
                and not plan.refresh_input.pending
                and not self._deferrals
                and plan.idle_checks < 6
                and self.interval_seconds > 0
                and len(plan) >= _OPTIMISTIC_MIN_ROWS
                and self._idle_slice(plan)
            ):
                self._baseline = plan
                return None
            plan.scan_after = None
            plan.scan_count = 0
            plan.scan_fence = None
            result = self._commit(key, plan)
            self._retry_whole = False
            if retain and result in {
                "memory_consolidation_committed",
                "memory_consolidation_no_change",
            }:
                self._baseline = plan
            return result
        except _IdleCheck:
            completed_fence = plan.scan_fence
            plan.scan_after = None
            plan.scan_count = 0
            plan.scan_fence = None
            # A writer may have advanced during the read. Never suppress a new
            # generation, a privacy freeze or a competing completed round.
            with self.database.read_transaction() as fresh:
                assert_private_inputs_available(fresh)
                if (
                    (
                        completed_fence is not None
                        and writer_fence(fresh, self.subject_id) != completed_fence
                    )
                    or plan_boundary(fresh, self.subject_id) != plan.refresh_input
                    or self._round_key(self._latest_connection(fresh)) != key
                ):
                    with self._metrics_lock:
                        self._status = "retry"
                    return None
            self._reduced_round = None
            plan.idle_checks += 1
            plan.checked_at = time.monotonic()
            self._baseline = plan
            with self._metrics_lock:
                self._status = "verified_idle"
                self._idle_checks = plan.idle_checks
            return None
        except _YieldWriter:
            # Promotion failed before any write. Preserve the disposable plan only
            # for an unchanged boundary; retry still refreshes and rechecks every
            # fingerprint. Never acknowledge the pending input on a courtesy yield.
            if retain and plan.refresh_input is not None and plan.full_receipts is not None:
                with self.database.read_transaction() as fresh:
                    assert_private_inputs_available(fresh)
                    if (
                        plan_boundary(fresh, self.subject_id) == plan.refresh_input
                        and self._round_key(self._latest_connection(fresh)) == key
                    ):
                        plan.checked_at = None
                        self._baseline = plan
            with self._metrics_lock:
                self._yielded_key = key
                self._yield_until = time.monotonic() + 30
                self._status = "yielded"
            return None
        except _SnapshotChanged:
            # Retry from one fresh snapshot next time, never in a tight loop.
            self._retry_whole = True
            return None
        finally:
            if self._baseline is not plan:
                plan.close()

    def _take_baseline(self) -> _Plan | None:
        plan, self._baseline = self._baseline, None
        if plan is None:
            return None
        try:
            with self.database.read_transaction() as c:
                boundary = plan_boundary(c, self.subject_id)
                if (
                    boundary.frozen
                    or boundary.rebuild_required
                    or boundary.generation != plan.generation
                    or boundary.acknowledged != plan.water
                    or not plan.reusable()
                ):
                    plan.close()
                    return None
                plan.check_storage()
                self._refresh_plan(c, plan, boundary)
                plan.refresh_input = boundary
            return plan
        except BaseException:
            plan.close()
            raise

    def _refresh_plan(self, c: sqlite3.Connection, plan: _Plan, boundary: PlanBoundary) -> None:
        # Never infer unchanged membership from a notification. The full
        # fingerprint and active-set checks still run at the write boundary.
        ids = [mid for mid, _ in boundary.pending]
        if not ids:
            return
        groups: set[tuple[str, bytes]] = set()
        with plan.db:
            for mid in ids:
                old = plan.db.execute("SELECT kind,digest FROM plan WHERE id=?", (mid,)).fetchone()
                if old is not None:
                    groups.add((old[0], old[1]))
                plan.db.execute("DELETE FROM duplicates WHERE id=?", (mid,))
                plan.db.execute("DELETE FROM plan WHERE id=?", (mid,))
            for offset in range(0, len(ids), _PAGE_SIZE):
                for row in self._rows(c, ids[offset : offset + _PAGE_SIZE]):
                    groups.add(self._stage_row(plan, row))
            plan.rerank(groups)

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

    def _rows(
        self,
        connection: sqlite3.Connection,
        ids: list[str] | None = None,
        *,
        after: int | None = None,
        limit: int | None = None,
        ordered_snapshot: bool = False,
        positions: list[int] | None = None,
    ) -> sqlite3.Cursor:
        clause = ""
        args: list[str | int] = [self.subject_id]
        if ids is not None:
            # SQLite can prefer the subject/status index for a 64-ID IN list,
            # rescanning the entire active set for every page. Resolve only the
            # requested primary keys, then seek those rowids in this statement.
            markers = ",".join("?" for _ in ids)
            clause = f" AND m.rowid IN (SELECT rowid FROM memories WHERE memory_id IN ({markers}))"
            args.extend(ids)
        if positions is not None:
            # Positions are hints from this disposable plan, never identities.
            # The caller still verifies IDs, fingerprints and active cardinality.
            clause = " AND m.rowid IN (" + ",".join("?" for _ in positions) + ")"
            args.extend(positions)
        if ordered_snapshot:
            # Sort only integer positions, never private content in a temp sorter.
            clause += (
                " AND m.rowid IN (SELECT rowid FROM memories WHERE subject_id=?"
                " AND status='active') ORDER BY m.rowid"
            )
            args.append(self.subject_id)
        if after is not None:
            clause += " AND m.rowid>?"
            args.append(after)
        if limit is not None:
            clause += " ORDER BY m.rowid LIMIT ?"
            args.append(limit + 1)
        # A rowid range scan avoids re-sorting the whole active set per tick.
        scan = (
            " NOT INDEXED"
            if ordered_snapshot or limit is not None or ids is not None or positions is not None
            else ""
        )
        return connection.execute(
            f"""SELECT m.rowid AS position,m.*,
                   COALESCE((SELECT SUM(a.access_count) FROM memory_accesses a
                   WHERE a.memory_id=m.memory_id),0) AS total_access_count,
                   r.source_event_ids_json
               FROM memories m{scan} LEFT JOIN memory_revisions r
                 ON r.memory_id=m.memory_id AND r.revision_number=m.current_revision
               WHERE m.subject_id=? AND m.status='active'"""
            + clause,
            args,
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

    @staticmethod
    def _fingerprint(row: sqlite3.Row) -> bytes:
        # Include raw content, stored hashes, provenance and access count.
        # Ignore only the transient SQLite row position.
        return hashlib.sha256(_ROW_ENCODER.encode(tuple(row)[1:]).encode()).digest()

    def _extend(self, plan: _Plan, limit: int | None) -> bool:
        plan.check_storage()
        with self.database.read_transaction() as connection:
            for index, row in enumerate(self._rows(connection, after=plan.cursor, limit=limit)):
                if index == limit:
                    return False
                self._stage_row(plan, row)
                plan.cursor = row["position"]
        return True

    def _stage_row(self, plan: _Plan, row: sqlite3.Row) -> tuple[str, bytes]:
        m, _ = self._decode(row)
        digest = bytes.fromhex(content_hash(" ".join(m.content.casefold().split())))
        plan.db.execute(
            "INSERT INTO plan VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                m.memory_id,
                m.memory_type,
                digest,
                self._fingerprint(row),
                m.confidence,
                m.salience,
                int(row["total_access_count"]),
                m.created_at,
                m.updated_at,
                row["position"],
            ),
        )
        return m.memory_type, digest

    def _candidates(self) -> _Plan:
        plan = self._new_plan("")
        try:
            self._extend(plan, None)
            plan.finish()
            return plan
        except BaseException:
            plan.close()
            raise

    def _recheck_pages(
        self, connection: sqlite3.Connection, candidates: _Plan
    ) -> Iterator[tuple[_Entry, sqlite3.Row]]:
        count = connection.execute(
            "SELECT COUNT(*) FROM memories WHERE subject_id=? AND status='active'",
            (self.subject_id,),
        ).fetchone()[0]
        if count != len(candidates):
            raise _SnapshotChanged
        for page in candidates.pages():
            rows = {
                row["memory_id"]: row
                for row in self._rows(connection, positions=[item.position for item in page])
            }
            for item in page:
                row = rows.get(item.memory_id)
                if row is None or self._fingerprint(row) != item.fingerprint:
                    raise _SnapshotChanged
                yield item, row
            rows.clear()

    def _compare_snapshots(self, reader: sqlite3.Connection, writer: sqlite3.Connection) -> None:
        # The reader still owns the exact WAL snapshot already fingerprinted.
        # Compare the complete projection, including current revision sources
        # and recall counts. Never trust a timestamp, count or stored hash alone.
        before = self._rows(reader, ordered_snapshot=True)
        after = self._rows(writer, ordered_snapshot=True)
        try:
            for old, new in zip_longest(before, after):
                if old != new:
                    raise _SnapshotChanged
        finally:
            before.close()
            after.close()

    @staticmethod
    def _always_retained(item: _Entry, row: sqlite3.Row) -> bool:
        return (
            item.keeper == item.memory_id
            and (item.access_count < 3 or row["salience"] >= 0.95)
            and (
                row["memory_type"] not in {"episodic", "reflection", "prediction"}
                or item.access_count > 0
                or row["salience"] >= 0.3
                or row["confidence"] >= 0.55
            )
        )

    def _idle_slice(self, plan: _Plan) -> bool:
        # No transaction, row data or prepared action survives a yield. Progress
        # is ONLY for a scheduling check, never accepted as proof for a write.
        start = time.perf_counter()
        low = self._pressure in {"critical", "low"}
        budget = 0.075 if low else 0.25
        with self.database.read_transaction() as db:
            assert_private_inputs_available(db)
            fence = writer_fence(db, self.subject_id)
            if (
                fence is None
                or fence[2] != plan.refresh_input
                or (plan.scan_fence is not None and fence != plan.scan_fence)
            ):
                return False
            latest = self._latest_connection(db)
            if (
                latest is None
                or latest.consolidation_id != plan.anchor
                or latest.status != "no_change"
                or latest.reviewed_count != len(plan)
            ):
                return False
            elapsed = (
                self._parse_time(self.clock()) - self._parse_time(latest.created_at)
            ).total_seconds()
            if not self.interval_seconds <= elapsed < min(7 * self.interval_seconds, 7 * 86400):
                return False
            plan.scan_fence = fence
            for _ in range(min(32, _SLICE_PAGES) if low else _SLICE_PAGES):
                where = "" if plan.scan_after is None else "WHERE p.id>?"
                args = () if plan.scan_after is None else (plan.scan_after,)
                page = [
                    _Entry(*r)
                    for r in plan.db.execute(
                        "SELECT p.id,p.fingerprint,p.uses,coalesce(d.keeper,p.id),p.position "
                        "FROM plan p LEFT JOIN duplicates d ON d.id=p.id "
                        + where
                        + " ORDER BY p.id LIMIT ?",
                        (*args, _PAGE_SIZE),
                    )
                ]
                if not page:
                    break
                rows = {
                    r["memory_id"]: r
                    for r in self._rows(db, positions=[item.position for item in page])
                }
                for item in page:
                    row = rows.get(item.memory_id)
                    if row is None or self._fingerprint(row) != item.fingerprint:
                        raise _SnapshotChanged
                    if not self._always_retained(item, row):
                        return False
                    self._parse_time(row["updated_at"])
                plan.scan_after = page[-1].memory_id
                plan.scan_count += len(page)
                if plan.scan_count >= latest.reviewed_count:
                    break
                if time.perf_counter() - start >= budget:
                    break
            self._elapsed("slice_ms", start)
            if plan.scan_count == latest.reviewed_count:
                if (
                    db.execute(
                        "SELECT count(*) FROM memories WHERE subject_id=? AND status='active'",
                        (self.subject_id,),
                    ).fetchone()[0]
                    != plan.scan_count
                ):
                    raise _SnapshotChanged
                raise _IdleCheck
            if not page or plan.scan_count > latest.reviewed_count:
                raise _SnapshotChanged
            with self._metrics_lock:
                self._status = "validating"
                self._scan_progress = plan.scan_count
            return True

    def _can_wait(self, db: sqlite3.Connection, plan: _Plan, prepared: _Prepared) -> bool:
        # Only the unchanged plan retained after our own completed no-op can
        # qualify. A notification is never proof: every fingerprint and action
        # was rechecked in this same read snapshot, including clock-sensitive rows.
        boundary = plan.refresh_input
        if (
            not self.cooperative
            or plan.anchor is None
            or boundary is None
            or boundary.pending
            or boundary.rebuild_required
            or boundary.frozen
            or boundary.sequence != plan.water
            or plan.idle_checks >= 6
            or self.interval_seconds <= 0
            or self._deferrals
            or not all(isinstance(row, str) for row in prepared.rows)
        ):
            return False
        latest = self._latest_connection(db)
        if (
            latest is None
            or latest.consolidation_id != plan.anchor
            or latest.status != "no_change"
            or latest.reviewed_count != len(prepared.rows)
            or plan_boundary(db, self.subject_id) != boundary
        ):
            return False
        elapsed = (
            self._parse_time(self.clock()) - self._parse_time(latest.created_at)
        ).total_seconds()
        return self.interval_seconds <= elapsed < min(7 * self.interval_seconds, 7 * 86400)

    @staticmethod
    def _sparse_receipts(
        db: sqlite3.Connection, plan: _Plan, prepared: _Prepared, base: str, count: int
    ) -> None:
        # Both indexes are sorted by binary memory ID. Merge in the verified read
        # snapshot, retaining only the bounded differences, never the whole set.
        actions: set[str] = set()
        for item in prepared.rows:
            if isinstance(item, _Entry):
                actions.add(item.memory_id)
                if len(actions) > 4096:
                    return
        if abs(len(prepared.rows) - count) > 4096:
            return
        previous = iter(
            db.execute(
                "SELECT source_memory_id FROM memory_consolidation_members "
                "WHERE consolidation_id=? ORDER BY source_memory_id",
                (base,),
            )
        )
        current = iter(plan.db.execute("SELECT id FROM plan ORDER BY id"))
        old, new = next(previous, None), next(current, None)
        excluded: set[str] = set()
        explicit = set(actions)
        while old is not None or new is not None:
            if new is None or (old is not None and old[0] < new[0]):
                assert old is not None
                excluded.add(old[0])
                old = next(previous, None)
            elif old is None or new[0] < old[0]:
                explicit.add(new[0])
                new = next(current, None)
            else:
                if old[0] in actions:
                    excluded.add(old[0])
                old, new = next(previous, None), next(current, None)
            if max(len(excluded), len(explicit)) > 4096:
                return
        inherited = count - len(excluded)
        if not excluded or inherited <= 0 or inherited + len(explicit) != len(prepared.rows):
            return
        positions = [
            i
            for i, item in enumerate(prepared.rows)
            if (item if isinstance(item, str) else item.memory_id) in explicit
        ]
        if len(positions) != len(explicit):
            raise _SnapshotChanged
        prepared.excluded = excluded
        prepared.explicit = positions
        prepared.inherit = inherited

    @contextmanager
    def _apply_snapshot(
        self, candidates: _Plan
    ) -> Iterator[tuple[sqlite3.Connection, _Prepared | None]]:
        # A WAL read transaction can become a writer only if the snapshot is
        # still current. Only reuse preparation after promotion or exact comparison.
        if len(candidates) >= _OPTIMISTIC_MIN_ROWS:
            with self.database.connection() as db:
                db.execute("BEGIN")
                try:
                    assert_private_inputs_available(db)
                    prepared = _Prepared()
                    validation_start = time.perf_counter()
                    for item, row in self._recheck_pages(db, candidates):
                        # Even if the clock advances, these rows cannot be
                        # archived or strengthened. Defer all other decisions.
                        retained = self._always_retained(item, row)
                        if retained:
                            self._parse_time(row["updated_at"])
                        prepared.append(item, retained)
                    if self.delta_receipts and prepared.rows:
                        baseline = candidates.full_receipts
                        if baseline is not None and candidates.refresh_input is not None:
                            base_id, count, digest, uses = baseline
                            if (
                                uses < 6
                                and count < len(prepared.rows) <= count + 4096
                                and all(isinstance(prepared.rows[i], str) for i in range(count))
                                and membership(str(prepared.rows[i]) for i in range(count))
                                == digest
                            ):
                                prepared.inherit = count
                            elif uses < 6:
                                self._sparse_receipts(db, candidates, prepared, base_id, count)
                        # Age-sensitive entries can still be retained at commit.
                        # A baseline is published only after all decisions are known.
                        if not prepared.excluded:
                            prepared.root = membership(
                                item if isinstance(item, str) else item.memory_id
                                for item in prepared.rows
                            )
                    self._elapsed("prepare_ms", validation_start)
                    if self._can_wait(db, candidates, prepared):
                        raise _IdleCheck
                    with current_commit_scope():
                        try:
                            # Acquire the writer without changing a single row.
                            db.execute("UPDATE memories SET salience=salience WHERE 0")
                        except sqlite3.OperationalError as exc:
                            if getattr(exc, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_BUSY:
                                raise
                        else:
                            acquired = time.perf_counter()
                            assert_private_inputs_available(db)
                            yield db, prepared
                            db.commit()
                            self._elapsed("writer_window_ms", acquired)
                            return
                    if self.cooperative and self._yielded_key != self._round_key(
                        self._latest_connection(db)
                    ):
                        raise _YieldWriter
                    # A different WAL writer may have touched only unrelated
                    # data. Compare under BEGIN IMMEDIATE, then release the old
                    # reader *before* applying changes. Never pin a rollback-mode
                    # reader while trying to commit on another connection.
                    if (
                        db.in_transaction
                        and db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                    ):
                        # The pinned reader already verified the entire plan. Take
                        # the independent fence from that same snapshot, never
                        # from an earlier tick. Check again under BEGIN IMMEDIATE.
                        fence = writer_fence(db, self.subject_id) if self.fenced_writes else None
                        if fence is not None:
                            with self.database.transaction() as writer:
                                acquired = time.perf_counter()
                                assert_private_inputs_available(writer)
                                if writer_fence(writer, self.subject_id) == fence:
                                    self._elapsed("fence_ms", acquired)
                                else:
                                    self._compare_snapshots(db, writer)
                                    self._elapsed("compare_ms", acquired)
                                db.rollback()
                                yield writer, prepared
                            self._elapsed("writer_window_ms", acquired)
                            return
                        # With a sporadic competing writer, do the expensive
                        # comparison read-only. Promotion must succeed on that exact
                        # second snapshot; a second race gets the serialized check.
                        if self.delta_receipts:
                            with self.database.connection() as fresh:
                                fresh.execute("BEGIN")
                                try:
                                    assert_private_inputs_available(fresh)
                                    comparison = time.perf_counter()
                                    self._compare_snapshots(db, fresh)
                                    self._elapsed("read_compare_ms", comparison)
                                    with current_commit_scope():
                                        try:
                                            fresh.execute(
                                                "UPDATE memories SET salience=salience WHERE 0"
                                            )
                                        except sqlite3.OperationalError as exc:
                                            if (
                                                getattr(exc, "sqlite_errorcode", 0) & 255
                                                != sqlite3.SQLITE_BUSY
                                            ):
                                                raise
                                        else:
                                            acquired = time.perf_counter()
                                            assert_private_inputs_available(fresh)
                                            db.rollback()
                                            yield fresh, prepared
                                            fresh.commit()
                                            self._elapsed("writer_window_ms", acquired)
                                            return
                                finally:
                                    if fresh.in_transaction:
                                        fresh.rollback()
                        with self.database.transaction() as writer:
                            acquired = time.perf_counter()
                            assert_private_inputs_available(writer)
                            comparison = time.perf_counter()
                            self._compare_snapshots(db, writer)
                            self._elapsed("compare_ms", comparison)
                            db.rollback()
                            yield writer, prepared
                        self._elapsed("writer_window_ms", acquired)
                        return
                finally:
                    if db.in_transaction:
                        db.rollback()
            # No pinned WAL reader: retain the original serialized validation.
            del prepared
        with self.database.transaction() as db:
            acquired = time.perf_counter()
            yield db, None
        self._elapsed("writer_window_ms", acquired)

    def _apply_rows(
        self,
        db: sqlite3.Connection,
        candidates: _Plan,
        prepared: _Prepared | None,
    ) -> Iterator[tuple[str, _Entry | None, sqlite3.Row | None]]:
        if prepared is None:
            for entry, row in self._recheck_pages(db, candidates):
                yield entry.memory_id, entry, row
            return
        if len(prepared.rows) != len(candidates):
            raise IntegrityError("incomplete consolidation preparation")
        for offset in range(0, len(prepared.rows), _PAGE_SIZE):
            page = prepared.rows[offset : offset + _PAGE_SIZE]
            changed = [item.memory_id for item in page if isinstance(item, _Entry)]
            rows = {row["memory_id"]: row for row in self._rows(db, changed)} if changed else {}
            if len(rows) != len(changed):
                raise _SnapshotChanged
            for item in page:
                if isinstance(item, str):
                    yield item, None, None
                else:
                    yield item.memory_id, item, rows.get(item.memory_id)

    @staticmethod
    def _write_members(
        connection: sqlite3.Connection,
        consolidation_id: str,
        now: str,
        dispositions: Sequence[str | tuple[str, str | None, str, str]],
        prepared: _Prepared | None,
    ) -> None:
        # Canonical JSON sorts created_at first. Retained members have the
        # same ID twice, so encode it once. The independent lifecycle verifier
        # still recomputes the full object with content_hash.
        prefix = (
            '{"created_at":'
            + canonical_json(now)
            + ',"disposition":"retained","reason":"retained","result_memory_id":'
        ).encode()
        sql = """INSERT INTO memory_consolidation_members(
            member_id, consolidation_id, source_memory_id, result_memory_id,
            disposition, reason, state_hash, created_at) VALUES """
        # Keep positional placeholders portable across sqlite3 versions.
        retained_sql = sql + ",".join(["(?,?,?,?,'retained','retained',?,?)"] * _PAGE_SIZE)
        if prepared is not None and len(prepared.rows) != len(dispositions):
            raise IntegrityError("incomplete consolidation receipts")
        for offset in range(0, len(dispositions), _PAGE_SIZE):
            batch = dispositions[offset : offset + _PAGE_SIZE]
            if len(batch) == _PAGE_SIZE and all(isinstance(item, str) for item in batch):
                retained_values: list[str] = []
                for index, source_id in enumerate(batch, offset):
                    assert isinstance(source_id, str)
                    member = (
                        prepared.receipt(index, source_id) if prepared else new_id("mconmember")
                    )
                    encoded = json.encoder.encode_basestring(source_id).encode()
                    digest = hashlib.sha256(
                        prefix + encoded + b',"source_memory_id":' + encoded + b"}"
                    ).hexdigest()
                    retained_values.extend(
                        (member, consolidation_id, source_id, source_id, digest, now)
                    )
                connection.execute(retained_sql, retained_values)
                continue
            page = [
                (item, item, "retained", "retained") if isinstance(item, str) else item
                for item in batch
            ]
            values: list[str | None] = []
            for index, (source, result, disposition, reason) in enumerate(page, offset):
                receipt = prepared.receipt(index, source) if prepared is not None else None
                if disposition == reason == "retained" and source == result:
                    encoded = json.encoder.encode_basestring(source).encode()
                    digest = hashlib.sha256(
                        prefix + encoded + b',"source_memory_id":' + encoded + b"}"
                    ).hexdigest()
                else:
                    digest = content_hash(
                        {
                            "source_memory_id": source,
                            "result_memory_id": result,
                            "disposition": disposition,
                            "reason": reason,
                            "created_at": now,
                        }
                    )
                values.extend(
                    (
                        receipt or new_id("mconmember"),
                        consolidation_id,
                        source,
                        result,
                        disposition,
                        reason,
                        digest,
                        now,
                    )
                )
            statement = sql + ",".join(["(?,?,?,?,?,?,?,?)"] * len(page))
            connection.execute(statement, values)

    def _commit(self, key: str, candidates: _Plan) -> str | None:
        archived: list[str] = []
        strengthened: list[str] = []
        summary_ids: list[str] = []
        active_count = len(candidates)
        reviewed_count = len(candidates)
        with self._apply_snapshot(candidates) as (connection, prepared):
            writer_start = time.perf_counter()
            if reviewed_count >= 16384:
                # Random source keys touch many index leaves. Keep the hot set
                # local to this short-lived writer, without disabling spill or
                # changing the database durability/checkpoint policy.
                connection.execute(
                    "PRAGMA main.cache_size=-8192"
                    if self._pressure in {"low", "critical"}
                    else "PRAGMA main.cache_size=-32768"
                )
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
            if self.incremental:
                # Acknowledge only the pre-commit snapshot. All subsequent
                # consolidation writes must remain pending for the next round.
                boundary = plan_boundary(connection, self.subject_id)
                if (
                    boundary.generation != candidates.generation
                    or (
                        candidates.refresh_input is not None
                        and candidates.refresh_input != boundary
                    )
                    or not acknowledge_in_transaction(connection, boundary)
                ):
                    raise _SnapshotChanged
                candidates.water = boundary.sequence
                candidates.refresh_input = None
            current = self._parse_time(now)
            # Clusters describe the original snapshot, not the shrinking set
            # of active rows. Preserve the eight smallest IDs across all pages.
            clusters: dict[str, list[str]] = defaultdict(list)
            for kind, identifier, updated in candidates.db.execute(
                "SELECT kind,id,updated FROM plan WHERE uses=0 AND salience<0.3 AND confidence<0.55"
            ):
                if (
                    max(0.0, (current - self._parse_time(updated)).total_seconds() / 86400)
                    >= self.stale_after_days
                ):
                    group_ids = clusters[kind]
                    insort(group_ids, identifier)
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
            dispositions: list[str | tuple[str, str | None, str, str]] = []
            for identifier, candidate, row in self._apply_rows(connection, candidates, prepared):
                if candidate is None:
                    dispositions.append(identifier)
                    continue
                if row is None:
                    raise _SnapshotChanged
                # The fingerprint proves equality with the validated snapshot.
                # Do not rebuild a full record for an unchanged member.
                age_days = max(
                    0.0, (current - self._parse_time(row["updated_at"])).total_seconds() / 86400
                )
                duplicate_keeper = candidate.keeper
                strengthen = candidate.access_count >= 3 and row["salience"] < 0.95
                archive = (
                    row["memory_type"] in {"episodic", "reflection", "prediction"}
                    and age_days >= self.archive_after_days
                    and candidate.access_count == 0
                    and row["salience"] < 0.3
                    and row["confidence"] < 0.55
                    and active_count > self.minimum_active_memories
                )
                if duplicate_keeper == candidate.memory_id and not strengthen and not archive:
                    dispositions.append(
                        (candidate.memory_id, candidate.memory_id, "retained", "retained")
                    )
                    continue
                memory, revision_sources = self._decode(row)
                if len(revision_sources) < MAX_SOURCE_EVENT_IDS:
                    revision_sources = (*revision_sources, event.event_id)
                # At capacity the consolidation run and member still record the operation.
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
                if strengthen:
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
                if archive:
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
            receipts = time.perf_counter()
            base = candidates.full_receipts
            next_base = None
            if prepared is not None and prepared.excluded and base is not None:
                base_id, _, root, uses = base
                if len(dispositions) != len(prepared.rows):
                    raise IntegrityError("incomplete sparse receipts")
                for item, decision in zip(prepared.rows, dispositions, strict=True):
                    if isinstance(item, str) and item != decision:
                        raise IntegrityError("unexpected retained receipt change")
                selected = _Prepared()
                selected.rows = [prepared.rows[i] for i in prepared.explicit]
                self._write_members(
                    connection,
                    consolidation_id,
                    now,
                    [dispositions[i] for i in prepared.explicit],
                    selected,
                )
                hashes = [
                    r[0]
                    for r in connection.execute(
                        "SELECT state_hash FROM memory_consolidation_members "
                        "WHERE consolidation_id=? "
                        "ORDER BY member_id",
                        (consolidation_id,),
                    )
                ]
                if len(hashes) + prepared.inherit != reviewed_count:
                    raise IntegrityError("incomplete sparse receipt actions")
                proof = sparse_seal(
                    self.subject_id,
                    consolidation_id,
                    base_id,
                    prepared.inherit,
                    now,
                    root,
                    prepared.excluded,
                    hashes,
                )
                connection.execute(
                    "INSERT INTO memory_receipt_deltas VALUES (?,?,?,?)",
                    (consolidation_id, base_id, prepared.inherit, proof),
                )
                connection.executemany(
                    "INSERT INTO memory_receipt_exclusions VALUES (?,?)",
                    ((consolidation_id, mid) for mid in sorted(prepared.excluded)),
                )
                next_base = (base_id, base[1], root, uses + 1)
            elif (
                prepared is not None
                and prepared.root is not None
                and len(dispositions) == len(prepared.rows)
                and (prepared.inherit or status == "no_change")
                and all(
                    (
                        a == b
                        if isinstance(b, str)
                        else a == (b.memory_id, b.memory_id, "retained", "retained")
                    )
                    for i, (a, b) in enumerate(zip(dispositions, prepared.rows, strict=True))
                    if not prepared.inherit or i < prepared.inherit
                )
            ):
                if prepared.inherit and base is not None:
                    base_id, count, root, uses = base
                    # Only omit an exact retained prefix, never an action. Persist the
                    # suffix and its direct full-baseline binding in this transaction.
                    suffix = _Prepared()
                    suffix.rows = prepared.rows[count:]
                    self._write_members(
                        connection, consolidation_id, now, dispositions[count:], suffix
                    )
                    proof = seal(
                        self.subject_id, consolidation_id, base_id, count, now, prepared.root
                    )
                    if status == "committed":
                        # Bind every physical tail action, including its result and reason.
                        hashes = [
                            r[0]
                            for r in connection.execute(
                                "SELECT state_hash FROM memory_consolidation_members "
                                "WHERE consolidation_id=? ORDER BY member_id",
                                (consolidation_id,),
                            )
                        ]
                        if len(hashes) != reviewed_count - count:
                            raise IntegrityError("incomplete mixed receipt tail")
                        proof = mixed_seal(proof, hashes)
                    connection.execute(
                        "INSERT INTO memory_receipt_deltas VALUES (?,?,?,?)",
                        (consolidation_id, base_id, count, proof),
                    )
                    next_base = (base_id, count, root, uses + 1)
                else:
                    self._write_members(connection, consolidation_id, now, dispositions, prepared)
                    next_base = (consolidation_id, reviewed_count, prepared.root, 0)
            else:
                self._write_members(connection, consolidation_id, now, dispositions, prepared)
            self._elapsed("receipts_ms", receipts)
        candidates.full_receipts = next_base
        candidates.anchor = consolidation_id if status == "no_change" else None
        candidates.idle_checks = 0
        candidates.checked_at = None
        self._elapsed("apply_commit_ms", writer_start)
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
