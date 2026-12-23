"""Durable acquisition heartbeat, independent of new observation creation."""

from __future__ import annotations

import sqlite3
from typing import Any

from noyra.core.database import Database
from noyra.core.errors import IntegrityError
from noyra.core.scheduling_clock import aware_time
from noyra.core.types import content_hash

from .feed import FEED_FINGERPRINT_VERSION

# Bounded transient fragment identities plus complete entries. Completed
# fragments are compacted; this also accommodates the 2M-character reader
# limit under the minimum supported (1024-character) cognition budget.
MAX_SEEN_VERSIONS = 16_384
_POLL_STATE_COLUMNS = (
    "source_id",
    "subject_id",
    "fingerprint_version",
    "last_attempt_at",
    "last_success_at",
    "last_change_at",
    "outcome",
    "checks",
    "unchanged_checks",
    "new_item_versions",
    "baseline",
)
_POLL_STATE_UPSERT = """
    INSERT INTO world_poll_state(
        source_id, subject_id, fingerprint_version, last_attempt_at,
        last_success_at, last_change_at, outcome, checks, unchanged_checks,
        new_item_versions, baseline, state_hash
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(source_id) DO UPDATE SET
        fingerprint_version=excluded.fingerprint_version,
        last_attempt_at=excluded.last_attempt_at,
        last_success_at=excluded.last_success_at,
        last_change_at=excluded.last_change_at,
        outcome=excluded.outcome,
        checks=excluded.checks,
        unchanged_checks=excluded.unchanged_checks,
        new_item_versions=excluded.new_item_versions,
        baseline=excluded.baseline,
        state_hash=excluded.state_hash
"""


class SourcePollStore:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def _read(
        connection: sqlite3.Connection, subject_id: str, source_id: str
    ) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT p.*,s.subject_id AS source_subject_id FROM world_poll_state p "
            "LEFT JOIN world_sources s ON s.source_id=p.source_id WHERE p.source_id=? "
            "AND (p.subject_id=? OR s.subject_id=?)",
            (source_id, subject_id, subject_id),
        ).fetchone()
        if row is None:
            return None
        return SourcePollStore.verified_payload(row, subject_id)

    @staticmethod
    def verified_payload(row: Any, subject_id: str) -> dict[str, Any]:
        context = f"world poll state {row['source_id']}"
        if row["subject_id"] != subject_id or row["source_subject_id"] != subject_id:
            raise IntegrityError(f"{context} crosses a subject boundary")
        payload = dict(row)
        payload.pop("source_subject_id")
        state_hash = payload.pop("state_hash")
        try:
            expected_hash = content_hash(payload)
        except (TypeError, ValueError) as error:
            raise IntegrityError(f"{context} payload is invalid") from error
        if expected_hash != state_hash:
            raise IntegrityError(f"{context} hash mismatch")
        for name, minimum in (("checks", 1), ("unchanged_checks", 0), ("new_item_versions", 0)):
            if type(row[name]) is not int or row[name] < minimum:
                raise IntegrityError(f"{context} {name} is invalid")
        if (
            type(row["fingerprint_version"]) is not int
            or row["fingerprint_version"] != FEED_FINGERPRINT_VERSION
        ):
            raise IntegrityError(f"{context} fingerprint version is unsupported")
        if row["outcome"] not in ("changed", "unchanged", "failed"):
            raise IntegrityError(f"{context} outcome is invalid")
        if row["baseline"] not in ("fresh", "legacy_unavailable"):
            raise IntegrityError(f"{context} baseline is invalid")
        try:
            attempt = aware_time(row["last_attempt_at"])
            success = None if row["last_success_at"] is None else aware_time(row["last_success_at"])
            change = None if row["last_change_at"] is None else aware_time(row["last_change_at"])
        except (IntegrityError, OverflowError) as error:
            raise IntegrityError(f"{context} timestamp is invalid") from error
        if (
            (success is not None and success > attempt)
            or (change is not None and (success is None or change > success))
            or (row["outcome"] != "failed" and success != attempt)
            or (row["outcome"] == "changed" and change != attempt)
            or row["unchanged_checks"] > row["checks"]
            or (row["outcome"] != "unchanged" and row["unchanged_checks"] == row["checks"])
            or (row["unchanged_checks"] and success is None)
            or (change is not None and row["unchanged_checks"] == row["checks"])
            or (row["new_item_versions"] and change is None)
        ):
            raise IntegrityError(f"{context} history is inconsistent")
        return payload

    def last_checked_batch(
        self,
        subject_id: str,
        source_ids: list[str],
        *,
        quiet: set[str] | None = None,
        interval: float = 0,
    ) -> dict[str, str | None]:
        """One read snapshot; absent poll rows alone may use legacy observations."""
        result: dict[str, str | None] = dict.fromkeys(source_ids)
        ids = list(result)
        if not ids:
            return result
        with self.database.read_transaction() as connection:
            for start in range(0, len(ids), 128):
                batch = ids[start : start + 128]
                markers = ",".join("?" for _ in batch)
                for row in connection.execute(
                    "SELECT p.*,s.subject_id AS source_subject_id FROM world_poll_state p "
                    "LEFT JOIN world_sources s ON s.source_id=p.source_id "
                    f"WHERE p.source_id IN ({markers}) AND (p.subject_id=? OR s.subject_id=?)",
                    (*batch, subject_id, subject_id),
                ):
                    state = self.verified_payload(row, subject_id)
                    result[row["source_id"]] = str(state["last_attempt_at"])
                    # Lifetime unchanged counts are not a streak. Require both a
                    # long quiet window and a recent successful unchanged check.
                    if (
                        quiet is not None
                        and interval > 0
                        and state["outcome"] == "unchanged"
                        and state["last_change_at"]
                        and state["unchanged_checks"] >= 3
                        and (
                            aware_time(state["last_attempt_at"])
                            - aware_time(state["last_change_at"])
                        ).total_seconds()
                        >= 3 * interval
                    ):
                        quiet.add(row["source_id"])
                missing = [sid for sid in batch if result[sid] is None]
                if missing:
                    markers = ",".join("?" for _ in missing)
                    for sid, stamp in connection.execute(
                        "SELECT source_id,MAX(fetched_at) FROM observations WHERE subject_id=? "
                        f"AND source_id IN ({markers}) GROUP BY source_id",
                        (subject_id, *missing),
                    ):
                        result[sid] = stamp
        return result

    def last_checked_at(self, subject_id: str, source_id: str) -> str | None:
        with self.database.connection() as connection:
            state = self._read(connection, subject_id, source_id)
            if state is not None:
                return str(state["last_attempt_at"])
            # Only a genuinely absent row uses legacy observations. A missing
            # table is an incompatible schema and must fail closed.
            row = connection.execute(
                "SELECT MAX(fetched_at) FROM observations WHERE subject_id=? AND source_id=?",
                (subject_id, source_id),
            ).fetchone()
        return None if row is None else row[0]

    @classmethod
    def complete(
        cls,
        connection: sqlite3.Connection,
        subject_id: str,
        source_id: str,
        checked_at: str,
        *,
        outcome: str,
        new_versions: int = 0,
    ) -> None:
        previous = cls._read(connection, subject_id, source_id)
        if outcome not in ("changed", "unchanged", "failed") or (
            type(new_versions) is not int
            or new_versions < 0
            or (outcome != "changed" and new_versions != 0)
        ):
            raise IntegrityError("world poll completion evidence is invalid")
        checked = aware_time(checked_at)
        if previous is not None and checked < aware_time(previous["last_attempt_at"]):
            raise IntegrityError("world poll completion is out of order")
        legacy = previous is None and (
            connection.execute(
                "SELECT 1 FROM observations WHERE subject_id=? AND source_id=? LIMIT 1",
                (subject_id, source_id),
            ).fetchone()
            is not None
        )
        payload = {
            "source_id": source_id,
            "subject_id": subject_id,
            "fingerprint_version": FEED_FINGERPRINT_VERSION,
            "last_attempt_at": checked_at,
            "last_success_at": (
                checked_at
                if outcome != "failed"
                else previous["last_success_at"]
                if previous
                else None
            ),
            "last_change_at": (
                checked_at
                if outcome == "changed"
                else previous["last_change_at"]
                if previous
                else None
            ),
            "outcome": outcome,
            "checks": int(previous["checks"]) + 1 if previous else 1,
            "unchanged_checks": (int(previous["unchanged_checks"]) if previous else 0)
            + int(outcome == "unchanged"),
            "new_item_versions": (int(previous["new_item_versions"]) if previous else 0)
            + new_versions,
            "baseline": previous["baseline"]
            if previous
            else "legacy_unavailable"
            if legacy
            else "fresh",
        }
        connection.execute(
            _POLL_STATE_UPSERT,
            (*(payload[column] for column in _POLL_STATE_COLUMNS), content_hash(payload)),
        )

    def failed(self, subject_id: str, source_id: str, checked_at: str) -> None:
        with self.database.transaction() as connection:
            previous = self._read(connection, subject_id, source_id)
            if previous is not None and aware_time(checked_at) < aware_time(
                previous["last_attempt_at"]
            ):
                # A failed read during clock recovery cannot rewrite ordered history.
                return
            self.complete(connection, subject_id, source_id, checked_at, outcome="failed")

    @staticmethod
    def prune(connection: sqlite3.Connection, source_id: str) -> None:
        # Evict by first appearance, never by feed ordering or last sighting.
        # This is a bounded cache: an item returning after eviction may be
        # observed again. No historical observation is rewritten or deleted.
        connection.execute(
            "DELETE FROM world_feed_seen WHERE source_id=? AND rowid NOT IN ("
            "SELECT rowid FROM world_feed_seen WHERE source_id=? "
            "ORDER BY first_seen_at DESC,rowid DESC LIMIT ?)",
            (source_id, source_id, MAX_SEEN_VERSIONS),
        )
