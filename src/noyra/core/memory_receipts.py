"""One-hop retained receipt evidence. Full member histories stay immutable."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable, Iterable
from typing import Any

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
    WHERE NOT EXISTS (SELECT 1 FROM memory_receipt_exclusions x
        WHERE x.consolidation_id=d.consolidation_id AND x.source_memory_id=m.source_memory_id)
) """


_REASONS = {
    "retained": "retained",
    "strengthened": "repeated recall",
    "archived_duplicate": "exact duplicate",
    "summarized": "archived without deleting history",
}


def _extend(digest: Any, mid: str) -> None:
    encoded = mid.encode()
    digest.update(len(encoded).to_bytes(8, "big"))
    digest.update(encoded)


def membership(ids: Iterable[str]) -> str:
    digest = hashlib.sha256(b"noyra-retained-v1")
    for mid in ids:
        _extend(digest, mid)
    return digest.hexdigest()


def mixed_seal(retained_seal: str, hashes: Iterable[str]) -> str:
    return content_hash(["mixed-tail-v1", retained_seal, list(hashes)])


def seal(subject: str, run: str, base: str, count: int, now: str, root: str) -> str:
    return content_hash(["retained-v1", subject, run, base, count, now, root])


def sparse_seal(
    subject: str,
    run: str,
    base: str,
    count: int,
    now: str,
    baseline_root: str,
    excluded: Iterable[str],
    hashes: Iterable[str],
) -> str:
    return content_hash(
        ["sparse-v1", subject, run, base, count, now, baseline_root, sorted(excluded), list(hashes)]
    )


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
    sparse = (
        c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_receipt_exclusions'"
        ).fetchone()
        is not None
    )
    inherited: dict[str, int] = {}
    # Only one SHA state, local to a single verification snapshot. Autocommit
    # readers cannot reuse a proof across statements.
    cached: tuple[str, int, str, Any] | None = None
    checked = 0
    for row in c.execute(
        """SELECT d.*,r.created_at,r.reviewed_count,r.status,b.status AS base_status,
           b.reviewed_count AS base_count,b.created_at AS base_time,b.subject_id AS owner,
           b.rowid<r.rowid AS earlier, parent.consolidation_id AS nested
           FROM memory_receipt_deltas d JOIN memory_consolidation_runs r USING(consolidation_id)
           LEFT JOIN memory_consolidation_runs b ON b.consolidation_id=d.baseline_id
           LEFT JOIN memory_receipt_deltas parent ON parent.consolidation_id=d.baseline_id
           WHERE r.subject_id=? ORDER BY d.baseline_id,r.rowid""",
        (subject,),
    ):
        n = row["inherited_count"]
        if not (
            row["owner"] == subject
            and row["earlier"]
            and row["nested"] is None
            and row["base_status"] == "no_change"
            and row["status"] in {"no_change", "committed"}
            and row["reviewed_count"] - n <= 4096
            and 0 < n <= row["reviewed_count"]
            and 0 <= row["base_count"] - n <= 4096
            and (n < row["reviewed_count"] or n < row["base_count"])
        ):
            raise IntegrityError("invalid memory receipt baseline")
        run, base = row["consolidation_id"], row["baseline_id"]

        if limit is not None and checked + row["reviewed_count"] > limit:
            raise PayloadLimitError("memory receipt verification bound exceeded")
        base_count = row["base_count"]
        excluded = set()
        if sparse:
            excluded = {
                r[0]
                for r in c.execute(
                    "SELECT source_memory_id FROM memory_receipt_exclusions "
                    "WHERE consolidation_id=? LIMIT 4097",
                    (run,),
                )
            }
        if len(excluded) != base_count - n:
            raise IntegrityError("incomplete receipt exclusions")
        if (
            excluded
            and c.execute(
                """SELECT 1 FROM memory_receipt_exclusions x
                WHERE x.consolidation_id=? AND NOT EXISTS (
                SELECT 1 FROM memory_consolidation_members b WHERE b.consolidation_id=?
                AND b.source_memory_id=x.source_memory_id) LIMIT 1""",
                (run, base),
            ).fetchone()
        ):
            raise IntegrityError("unknown receipt exclusion")
        overlap = c.execute(
            """SELECT s.source_memory_id FROM memory_consolidation_members s
            JOIN memory_consolidation_members b ON b.source_memory_id=s.source_memory_id
            AND b.consolidation_id=? WHERE s.consolidation_id=? LIMIT 4097""",
            (base, run),
        )
        if any(r[0] not in excluded for r in overlap):
            raise IntegrityError("overlapping memory receipt delta")
        baseline_root = ""
        digest = hashlib.sha256(b"noyra-retained-v1")
        hashes: list[str] = []
        changed = False
        for rid, expected, stamp in (
            (base, base_count, row["base_time"]),
            (run, row["reviewed_count"] - n, row["created_at"]),
        ):
            if (
                rid == base
                and cached is not None
                and cached[:3] == (base, base_count, stamp)
                and c.in_transaction
                and checkpoint is None
            ):
                digest = cached[3].copy()
                baseline_root = digest.hexdigest()
                checked += n  # Review budgets count logical members even on cache hits.
                continue
            seen = 0
            for m in c.execute(
                """SELECT m.*,s.subject_id AS owner,t.subject_id AS target
                FROM memory_consolidation_members m
                LEFT JOIN memories s ON s.memory_id=m.source_memory_id
                LEFT JOIN memories t ON t.memory_id=m.result_memory_id
                WHERE m.consolidation_id=? ORDER BY m.member_id""",
                (rid,),
            ):
                if checkpoint is not None and checked % 512 == 0:
                    checkpoint()
                if rid != base or m["source_memory_id"] not in excluded:
                    checked += 1
                if (limit is not None and checked > limit) or (
                    deadline is not None and time.monotonic() >= deadline
                ):
                    raise PayloadLimitError("memory receipt verification bound exceeded")
                mid, result, action = m["source_memory_id"], m["result_memory_id"], m["disposition"]
                if (
                    seen >= expected
                    or m["owner"] != subject
                    or m["created_at"] != stamp
                    or (result is not None and m["target"] != subject)
                    or (rid == base and action != "retained")
                    or action not in _REASONS
                    or m["reason"] != _REASONS[action]
                    or (action in {"retained", "strengthened"} and mid != result)
                    or (action == "archived_duplicate" and result in {None, mid})
                    or m["state_hash"]
                    != content_hash(
                        dict(
                            source_memory_id=mid,
                            result_memory_id=result,
                            disposition=action,
                            reason=m["reason"],
                            created_at=stamp,
                        )
                    )
                ):
                    raise IntegrityError("invalid memory receipt member")
                if rid == run:
                    hashes.append(m["state_hash"])
                    changed |= action != "retained"
                seen += 1
                _extend(digest, mid)
            if seen != expected:
                raise IntegrityError("incomplete memory receipt delta")
            if rid == base:
                baseline_root = digest.hexdigest()
                if c.in_transaction and checkpoint is None:
                    cached = (base, base_count, stamp, digest.copy())
        expected_hash = seal(subject, run, base, n, row["created_at"], digest.hexdigest())
        if excluded:
            expected_hash = sparse_seal(
                subject, run, base, n, row["created_at"], baseline_root, excluded, hashes
            )
        elif changed:
            expected_hash = mixed_seal(expected_hash, hashes)
        if changed != (row["status"] == "committed") or expected_hash != row["evidence_hash"]:
            raise IntegrityError("memory receipt delta hash mismatch")
        inherited[run] = n
    return inherited
