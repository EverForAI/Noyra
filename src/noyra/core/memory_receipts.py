"""One-hop retained receipt evidence. Full member histories stay immutable."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable, Iterable

from .errors import IntegrityError, PayloadLimitError
from .types import content_hash

# The inherited receipt keeps its original hashed fields. The child binds the
# exact ordered membership, its timestamp and both run IDs in a separate seal.
LOGICAL_MEMBERS = """WITH logical_members AS (
    SELECT m.*,1 AS segment,m.rowid AS ordinal,m.created_at AS proof_time
    FROM memory_consolidation_members m
    UNION ALL
    SELECT m.member_id,d.consolidation_id,m.source_memory_id,m.result_memory_id,
           m.disposition,m.reason,m.state_hash,r.created_at,0,m.rowid,m.created_at
    FROM memory_receipt_deltas d JOIN memory_consolidation_runs r USING(consolidation_id)
    JOIN memory_consolidation_members m ON m.consolidation_id=d.baseline_id
) """


def membership(ids: Iterable[str]) -> str:
    digest = hashlib.sha256(b"noyra-retained-v1")
    for mid in ids:
        encoded = mid.encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def seal(subject: str, run: str, base: str, count: int, now: str, root: str) -> str:
    return content_hash(["retained-v1", subject, run, base, count, now, root])


def verify_deltas(
    c: sqlite3.Connection,
    subject: str,
    *,
    limit: int | None = None,
    deadline: float | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, int]:
    if not c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_receipt_deltas'"
    ).fetchone():
        return {}
    inherited: dict[str, int] = {}
    checked = 0
    for row in c.execute(
        """SELECT d.*,r.created_at,r.reviewed_count,r.status,b.status AS base_status,
           b.reviewed_count AS base_count,b.created_at AS base_time,b.subject_id AS owner,
           b.rowid<r.rowid AS earlier, parent.consolidation_id AS nested
           FROM memory_receipt_deltas d JOIN memory_consolidation_runs r USING(consolidation_id)
           LEFT JOIN memory_consolidation_runs b ON b.consolidation_id=d.baseline_id
           LEFT JOIN memory_receipt_deltas parent ON parent.consolidation_id=d.baseline_id
           WHERE r.subject_id=?""",
        (subject,),
    ):
        n = row["inherited_count"]
        if not (
            row["owner"] == subject
            and row["earlier"]
            and row["nested"] is None
            and row["status"] == row["base_status"] == "no_change"
            and n == row["base_count"]
            and 0 < n < row["reviewed_count"]
        ):
            raise IntegrityError("invalid memory receipt baseline")
        run, base = row["consolidation_id"], row["baseline_id"]

        if limit is not None and checked + row["reviewed_count"] > limit:
            raise PayloadLimitError("memory receipt verification bound exceeded")
        if c.execute(
            """SELECT 1 FROM memory_consolidation_members s
            JOIN memory_consolidation_members b ON b.source_memory_id=s.source_memory_id
            AND b.consolidation_id=? WHERE s.consolidation_id=? LIMIT 1""",
            (base, run),
        ).fetchone():
            raise IntegrityError("overlapping memory receipt delta")

        def sources(base: str, run: str, n: int, row: sqlite3.Row) -> Iterable[str]:
            nonlocal checked
            for rid, expected, stamp in (
                (base, n, row["base_time"]),
                (run, row["reviewed_count"] - n, row["created_at"]),
            ):
                seen = 0
                for m in c.execute(
                    """SELECT m.*,s.subject_id AS owner FROM memory_consolidation_members m
                    LEFT JOIN memories s ON s.memory_id=m.source_memory_id
                    WHERE m.consolidation_id=? ORDER BY m.member_id""",
                    (rid,),
                ):
                    if checkpoint is not None and checked % 512 == 0:
                        checkpoint()
                    checked += 1
                    if (limit is not None and checked > limit) or (
                        deadline is not None and time.monotonic() >= deadline
                    ):
                        raise PayloadLimitError("memory receipt verification bound exceeded")
                    mid = m["source_memory_id"]
                    if not (
                        m["owner"] == subject
                        and mid == m["result_memory_id"]
                        and m["disposition"] == m["reason"] == "retained"
                        and m["created_at"] == stamp
                        and m["state_hash"]
                        == content_hash(
                            dict(
                                source_memory_id=mid,
                                result_memory_id=mid,
                                disposition="retained",
                                reason="retained",
                                created_at=stamp,
                            )
                        )
                    ):
                        raise IntegrityError("invalid retained receipt")
                    seen += 1
                    yield mid
                if seen != expected:
                    raise IntegrityError("incomplete memory receipt delta")

        if (
            seal(subject, run, base, n, row["created_at"], membership(sources(base, run, n, row)))
            != row["evidence_hash"]
        ):
            raise IntegrityError("memory receipt delta hash mismatch")
        inherited[run] = n
    return inherited
