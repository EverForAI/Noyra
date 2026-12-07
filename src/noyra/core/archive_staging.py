"""Durable two-phase ledger for provider-independent archive publication."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from .database import Database
from .errors import IntegrityError
from .types import canonical_json, content_hash, new_id, utc_now


class ArchiveStagingLedger:
    """Durable two-phase ledger for local archive object publication.

    Archive providers are outside SQLite's transaction boundary.  A manifest
    therefore records the immutable source selection before the provider write,
    then records the stored object's size/hash, and is marked ``committed`` in
    the same transaction that publishes source-row pointers.  Startup and
    maintenance can safely replay ``prepared``/``stored`` manifests; an object
    is deleted only after the database proves that no committed pointer or live
    staging manifest references it.
    """

    def __init__(self, database: Database):
        self.database = database

    def prepare(
        self,
        subject_id: str,
        *,
        archive_kind: str,
        segment_id: str,
        object_key: str,
        source_state: Any,
        item_count: int,
        first_item_at: str,
        last_item_at: str,
        plaintext_hash: str,
        archive_format: str,
        encryption_key_id: str,
        encryption_key_fingerprint: str,
    ) -> str:
        if item_count < 1:
            raise ValueError("archive staging item count must be positive")
        source_json = canonical_json(source_state)
        source_hash = content_hash(source_state)
        now = utc_now()
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM archive_staging_manifests WHERE segment_id = ?",
                (segment_id,),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["subject_id"]) != subject_id
                    or str(existing["archive_kind"]) != archive_kind
                    or str(existing["object_key"]) != object_key
                    or str(existing["source_state_json"]) != source_json
                    or str(existing["source_state_hash"]) != source_hash
                    or int(existing["item_count"]) != item_count
                    or str(existing["first_item_at"]) != first_item_at
                    or str(existing["last_item_at"]) != last_item_at
                    or str(existing["plaintext_hash"]) != plaintext_hash
                    or str(existing["archive_format"]) != archive_format
                    or str(existing["encryption_key_id"]) != encryption_key_id
                    or str(existing["encryption_key_fingerprint"]) != encryption_key_fingerprint
                ):
                    raise IntegrityError("archive staging segment identity changed")
                return str(existing["manifest_id"])
            committed_collision = connection.execute(
                "SELECT 1 FROM event_payload_segments WHERE segment_id = ? "
                "UNION ALL SELECT 1 FROM observation_content_segments WHERE segment_id = ? "
                "LIMIT 1",
                (segment_id, segment_id),
            ).fetchone()
            if committed_collision is not None:
                raise IntegrityError("archive staging segment is already committed")
            collision = connection.execute(
                "SELECT manifest_id FROM archive_staging_manifests WHERE object_key = ?",
                (object_key,),
            ).fetchone()
            if collision is not None:
                raise IntegrityError("archive staging object key is already bound")
            manifest_id = new_id("archive-manifest")
            connection.execute(
                """INSERT INTO archive_staging_manifests(
                    manifest_id, subject_id, archive_kind, segment_id, object_key,
                    source_state_json, source_state_hash, item_count, first_item_at,
                    last_item_at, plaintext_hash, archive_format, encryption_key_id,
                    encryption_key_fingerprint, stored_byte_size, stored_hash, status,
                    last_error, created_at, updated_at, finalized_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL,
                          'prepared', NULL, ?, ?, NULL)""",
                (
                    manifest_id,
                    subject_id,
                    archive_kind,
                    segment_id,
                    object_key,
                    source_json,
                    source_hash,
                    item_count,
                    first_item_at,
                    last_item_at,
                    plaintext_hash,
                    archive_format,
                    encryption_key_id,
                    encryption_key_fingerprint,
                    now,
                    now,
                ),
            )
            return manifest_id

    def mark_stored(self, manifest_id: str, *, byte_size: int, stored_hash: str) -> None:
        if byte_size < 0 or not stored_hash.strip():
            raise ValueError("archive staging stored metadata is invalid")
        now = utc_now()
        with self.database.transaction() as connection:
            changed = connection.execute(
                "UPDATE archive_staging_manifests SET status = 'stored', "
                "stored_byte_size = ?, stored_hash = ?, last_error = NULL, updated_at = ? "
                "WHERE manifest_id = ? AND status = 'prepared'",
                (byte_size, stored_hash, now, manifest_id),
            )
            if changed.rowcount == 0:
                row = connection.execute(
                    "SELECT status, stored_byte_size, stored_hash FROM archive_staging_manifests "
                    "WHERE manifest_id = ?",
                    (manifest_id,),
                ).fetchone()
                if row is None:
                    raise IntegrityError("archive staging manifest is missing")
                if row["status"] == "stored" and (
                    int(row["stored_byte_size"]) != byte_size
                    or str(row["stored_hash"]) != stored_hash
                ):
                    raise IntegrityError("archive staging stored hash changed")
                if row["status"] not in {"stored", "committed"}:
                    raise IntegrityError("archive staging manifest is not writable")

    def get(self, manifest_id: str) -> Any:
        with self.database.connection() as connection:
            return connection.execute(
                "SELECT * FROM archive_staging_manifests WHERE manifest_id = ?",
                (manifest_id,),
            ).fetchone()

    def replay_batch(self, subject_id: str, kind: str, *, limit: int) -> Iterator[Any]:
        # Capture only identifiers so deferring a row cannot cause the same
        # manifest to be examined again in this batch.
        with self.database.connection() as connection:
            candidates = connection.execute(
                "SELECT manifest_id FROM archive_staging_manifests WHERE subject_id=? "
                "AND archive_kind=? AND status IN ('prepared','stored') "
                "ORDER BY updated_at, manifest_id LIMIT ?",
                (subject_id, kind, max(1, min(limit, 100))),
            ).fetchall()
        for candidate in candidates:
            row = self.get(candidate["manifest_id"])
            if row is not None and row["status"] in {"prepared", "stored"}:
                yield row

    def defer_replay(self, manifest_id: str) -> bool:
        """Move a still-live manifest behind its peers after a non-terminal replay error.

        Replay loops are bounded.  Without rotating a row that cannot currently
        be finalized, the same oldest batch can consume every later maintenance
        pass forever.  ``updated_at`` is the queue's existing stable ordering
        field, so advancing it provides durable round-robin progress without
        changing the manifest identity or declaring questionable data abandoned.
        """
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT subject_id, archive_kind, status FROM archive_staging_manifests "
                "WHERE manifest_id = ?",
                (manifest_id,),
            ).fetchone()
            if row is None or str(row["status"]) not in {"prepared", "stored"}:
                return False
            latest = connection.execute(
                "SELECT MAX(updated_at) FROM archive_staging_manifests "
                "WHERE subject_id = ? AND archive_kind = ? "
                "AND status IN ('prepared', 'stored')",
                (row["subject_id"], row["archive_kind"]),
            ).fetchone()[0]
            now = datetime.now(UTC)
            try:
                latest_at = datetime.fromisoformat(str(latest))
                if latest_at.tzinfo is None:
                    latest_at = latest_at.replace(tzinfo=UTC)
                next_at = max(now, latest_at.astimezone(UTC) + timedelta(milliseconds=1))
            except (TypeError, ValueError, OverflowError):
                # A malformed schedule timestamp is independently covered by
                # integrity checks; do not let it prevent other valid manifests
                # from making progress.
                next_at = now
            changed = connection.execute(
                "UPDATE archive_staging_manifests SET updated_at = ? "
                "WHERE manifest_id = ? AND status IN ('prepared', 'stored')",
                (next_at.isoformat(timespec="milliseconds"), manifest_id),
            )
        return changed.rowcount == 1

    def mark_abandoned(self, manifest_id: str, error_code: str) -> bool:
        """CAS a live manifest to abandoned.

        Callers may delete the external object only when this returns true. A
        concurrent finalizer can move the manifest to ``committed`` after a
        replay worker read its stale row; deleting after a failed CAS would
        destroy a now-authoritative archive object.
        """
        now = utc_now()
        with self.database.transaction() as connection:
            changed = connection.execute(
                "UPDATE archive_staging_manifests SET status = 'abandoned', "
                "last_error = ?, updated_at = ? WHERE manifest_id = ? "
                "AND status IN ('prepared', 'stored')",
                (error_code[:256], now, manifest_id),
            )
        return changed.rowcount == 1

    def mark_removed(self, manifest_id: str) -> None:
        now = utc_now()
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE archive_staging_manifests SET status = 'removed', "
                "updated_at = ?, finalized_at = COALESCE(finalized_at, ?) "
                "WHERE manifest_id = ? AND status = 'abandoned'",
                (now, now, manifest_id),
            )

    def referenced(self, object_key: str) -> bool:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM archive_staging_manifests WHERE object_key = ? "
                "AND status IN ('prepared', 'stored', 'committed') LIMIT 1",
                (object_key,),
            ).fetchone()
            if row is not None:
                return True
            row = connection.execute(
                "SELECT 1 FROM event_payload_segments WHERE object_key = ? LIMIT 1",
                (object_key,),
            ).fetchone()
            if row is not None:
                return True
            return (
                connection.execute(
                    "SELECT 1 FROM observation_content_segments WHERE object_key = ? LIMIT 1",
                    (object_key,),
                ).fetchone()
                is not None
            )
