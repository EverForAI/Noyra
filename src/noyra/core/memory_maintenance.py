"""Fences for disposable memory maintenance hints, not a replacement for plan validation."""

from __future__ import annotations

import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from .database import Database
from .schema.memory_plan import FENCE_DEFINITIONS, MAX_PENDING


@dataclass(frozen=True)
class PlanBoundary:
    subject_id: str
    generation: str
    sequence: int
    acknowledged: int
    rebuild_required: bool
    frozen: bool
    pending: tuple[tuple[str, int], ...]


def plan_boundary(connection: sqlite3.Connection, subject_id: str) -> PlanBoundary:
    """Read in the same transaction as the candidate data. Missing state is never clean."""
    if not connection.in_transaction:
        raise RuntimeError("memory plan boundary requires a transaction")
    row = connection.execute(
        "SELECT * FROM memory_plan_state WHERE subject_id=?", (subject_id,)
    ).fetchone()
    if row is None:
        raise RuntimeError("memory plan boundary unavailable")
    pending = tuple(
        (str(item[0]), int(item[1]))
        for item in connection.execute(
            "SELECT memory_id,sequence FROM memory_plan_dirty WHERE subject_id=? "
            "ORDER BY memory_id LIMIT ?",
            (subject_id, MAX_PENDING + 1),
        )
    )
    low, high = row["acknowledged"], row["sequence"]
    invalid = (
        len(pending) != row["pending_count"]
        or len(pending) > MAX_PENDING
        or any(not low < seq <= high for _, seq in pending)
        or max((seq for _, seq in pending), default=low) != high
    )
    return PlanBoundary(
        subject_id,
        row["generation"],
        high,
        low,
        bool(invalid or row["overflow"] or row["rebuild_required"] or row["frozen"]),
        bool(row["frozen"]),
        pending,
    )


def acknowledge_full_plan(db: Database, expected: PlanBoundary) -> bool:
    """Only after a full validated rebuild. Never clear a newer writer's hints."""
    if expected.frozen:
        return False
    with db.transaction() as c:
        return acknowledge_in_transaction(c, expected)


def acknowledge_in_transaction(c: sqlite3.Connection, expected: PlanBoundary) -> bool:
    """Consume the input before applying revisions in the same atomic transaction."""
    if expected.frozen or plan_boundary(c, expected.subject_id) != expected:
        return False
    c.execute("DELETE FROM memory_plan_dirty WHERE subject_id=?", (expected.subject_id,))
    c.execute(
        "UPDATE memory_plan_state SET acknowledged=sequence,pending_count=0,"
        "overflow=0,rebuild_required=0 WHERE subject_id=?",
        (expected.subject_id,),
    )
    return True


def check_restore_contract(path: Path) -> bool:
    """Historical backups without hints retain their existing migration path."""
    db = Database(path, initialize=False, read_only=True)
    with db.connection() as c:
        version = int(
            c.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]
        )
        if version < 127:
            return False
    db.assert_schema_contract()
    return True


def invalidate_restored_plans(path: Path) -> None:
    """Only on an unpublished restored tree, after privacy replay, before fsync."""
    if not check_restore_contract(path):
        return
    db = Database(path, initialize=False)
    with db.transaction() as c:
        c.execute("DELETE FROM memory_plan_dirty")
        c.execute("DELETE FROM memory_plan_state")
        c.execute("""INSERT INTO memory_plan_state(subject_id,generation,frozen)
            SELECT s.subject_id,hex(randomblob(16)),EXISTS(
                SELECT 1 FROM private_conversations p
                WHERE p.subject_id=s.subject_id AND p.status='deleting'
            ) FROM subject_identity s""")


def writer_fence(c: sqlite3.Connection, subject: str) -> tuple[int, int, PlanBoundary] | None:
    """Only compare within one pinned WAL reader and its immediate writer.

    Never trust the disposable planning queue as a write detector. A schema
    change, missing guard or incomplete tracking requires exact comparison.
    """
    if not c.in_transaction:
        raise RuntimeError("memory fence requires a transaction")
    definitions = frozenset(
        r[0]
        for r in c.execute(
            "SELECT sql FROM main.sqlite_master WHERE tbl_name='memory_write_fence' "
            "OR name GLOB 'fence_*'"
        )
    )
    if definitions != FENCE_DEFINITIONS:
        return None
    row = c.execute("SELECT revision FROM main.memory_write_fence WHERE singleton=1").fetchone()
    if row is None or type(row[0]) is not int or row[0] < 0:
        return None
    boundary = plan_boundary(c, subject)
    if boundary.rebuild_required or boundary.frozen:
        return None
    return c.execute("PRAGMA main.schema_version").fetchone()[0], row[0], boundary


def memory_pressure(proc: Path = Path("/proc"), groups: Path = Path("/sys/fs/cgroup")) -> str:
    """Advisory Linux working-set headroom. Unknown must never block maintenance."""
    if sys.platform != "linux":
        return "unknown"
    available = []
    try:
        for line in (proc / "meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                available.append(int(line.split()[1]) * 1024)
                break
    except (OSError, ValueError, IndexError):
        pass
    try:
        rel = next(
            line[3:]
            for line in (proc / "self/cgroup").read_text().splitlines()
            if line.startswith("0::/")
        )
        if ".." not in Path(rel).parts:
            folder = groups / rel.lstrip("/")
            for _ in range(16):
                if (folder / "memory.max").is_file():
                    raw = (folder / "memory.max").read_text().strip()
                    if raw != "max":
                        current = int((folder / "memory.current").read_text())
                        stats = dict(
                            line.split()
                            for line in (folder / "memory.stat").read_text().splitlines()
                        )
                        inactive = int(stats["inactive_file"])
                        if 0 <= inactive <= current and int(raw) > 0:
                            available.append(int(raw) - current + inactive)
                if folder == groups:
                    break
                folder = folder.parent
    except (OSError, ValueError, KeyError, StopIteration):
        pass
    if not available:
        return "unknown"
    headroom = min(available)
    if headroom < 96 << 20:
        return "critical"
    return "low" if headroom < 256 << 20 else "normal"
