"""Durable replica state and archive-object classification."""

from __future__ import annotations

from typing import Any, ClassVar

from .database import Database
from .errors import IntegrityError
from .types import content_hash, new_id, utc_now


def archive_object_kind(object_key: str) -> str:
    if object_key.startswith("events/"):
        return "event_segment"
    if object_key.startswith("observations/"):
        return "observation_segment"
    raise ValueError("archive object kind is unsupported")


class ArchiveReplicaLedger:
    """Durable current replica state backed by append-only full-state revisions."""

    _TRANSITIONS: ClassVar[dict[str, set[str]]] = {
        "pending": {"pending", "uploading", "unavailable", "missing", "corrupt"},
        "uploading": {"pending", "verified", "unavailable", "missing", "corrupt"},
        "present": {"present", "gc_pending", "absent", "restoring", "corrupt"},
        "verified": {"verified", "unavailable", "missing", "corrupt"},
        "gc_pending": {"present", "absent", "unavailable", "corrupt"},
        "absent": {"absent", "restoring", "unavailable", "missing", "corrupt"},
        "restoring": {"present", "absent", "unavailable", "missing", "corrupt"},
        "unavailable": {"pending", "uploading", "present", "verified", "absent", "restoring"},
        "missing": {"pending", "absent", "restoring", "verified", "corrupt"},
        "corrupt": {"pending", "absent", "restoring", "verified"},
    }

    def __init__(self, database: Database):
        self.database = database

    def ensure(
        self,
        subject_id: str,
        object_key: str,
        *,
        replica_type: str,
        provider_id: str,
        ciphertext_hash: str,
        byte_size: int,
        state: str,
        reason: str,
    ) -> Any:
        with self.database.transaction() as connection:
            return self._ensure_connection(
                connection,
                subject_id,
                object_key,
                replica_type=replica_type,
                provider_id=provider_id,
                ciphertext_hash=ciphertext_hash,
                byte_size=byte_size,
                state=state,
                reason=reason,
            )

    def _ensure_connection(
        self,
        connection: Any,
        subject_id: str,
        object_key: str,
        *,
        replica_type: str,
        provider_id: str,
        ciphertext_hash: str,
        byte_size: int,
        state: str,
        reason: str,
    ) -> Any:
        row = connection.execute(
            "SELECT * FROM archive_object_replicas WHERE subject_id = ? AND object_key = ? "
            "AND replica_type = ? AND provider_id = ?",
            (subject_id, object_key, replica_type, provider_id),
        ).fetchone()
        if row is not None:
            if (
                row["object_kind"] != archive_object_kind(object_key)
                or row["ciphertext_hash"] != ciphertext_hash
                or int(row["byte_size"]) != byte_size
            ):
                raise IntegrityError(f"archive replica immutable metadata mismatch: {object_key}")
            if row["state"] != state:
                return self._transition_connection(
                    connection, row, state, reason=reason, error_code=None
                )
            return row
        if replica_type not in {"local", "cloud"} or state not in self._TRANSITIONS:
            raise ValueError("archive replica state is invalid")
        now = utc_now()
        replica_id = new_id("archive-replica")
        values = self._state_values(
            state,
            now=now,
            previous=None,
            error_code=None,
        )
        state_hash = self._state_hash(
            subject_id,
            object_key,
            archive_object_kind(object_key),
            replica_type,
            provider_id,
            ciphertext_hash,
            byte_size,
            state,
            **values,
        )
        connection.execute(
            "INSERT INTO archive_object_replicas(replica_id, subject_id, object_key, "
            "object_kind, replica_type, provider_id, ciphertext_hash, byte_size, state, "
            "current_revision, verified_at, last_accessed_at, removed_at, restored_at, "
            "last_error_code, state_hash, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                replica_id,
                subject_id,
                object_key,
                archive_object_kind(object_key),
                replica_type,
                provider_id,
                ciphertext_hash,
                byte_size,
                state,
                values["verified_at"],
                values["last_accessed_at"],
                values["removed_at"],
                values["restored_at"],
                values["last_error_code"],
                state_hash,
                now,
                now,
            ),
        )
        row = connection.execute(
            "SELECT * FROM archive_object_replicas WHERE replica_id = ?", (replica_id,)
        ).fetchone()
        self._insert_revision(connection, row, reason, now)
        return row

    def transition(
        self,
        replica_id: str,
        state: str,
        *,
        reason: str,
        error_code: str | None = None,
    ) -> Any:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM archive_object_replicas WHERE replica_id = ?", (replica_id,)
            ).fetchone()
            if row is None:
                raise IntegrityError(f"archive replica is missing: {replica_id}")
            return self._transition_connection(
                connection, row, state, reason=reason, error_code=error_code
            )

    def _transition_connection(
        self,
        connection: Any,
        row: Any,
        state: str,
        *,
        reason: str,
        error_code: str | None,
    ) -> Any:
        current = str(row["state"])
        if state not in self._TRANSITIONS.get(current, set()):
            raise IntegrityError(f"invalid archive replica transition: {current}->{state}")
        now = utc_now()
        values = self._state_values(state, now=now, previous=row, error_code=error_code)
        revision = int(row["current_revision"]) + 1
        state_hash = self._state_hash(
            str(row["subject_id"]),
            str(row["object_key"]),
            str(row["object_kind"]),
            str(row["replica_type"]),
            str(row["provider_id"]),
            str(row["ciphertext_hash"]),
            int(row["byte_size"]),
            state,
            **values,
        )
        connection.execute(
            "UPDATE archive_object_replicas SET state = ?, current_revision = ?, "
            "verified_at = ?, last_accessed_at = ?, removed_at = ?, restored_at = ?, "
            "last_error_code = ?, state_hash = ?, updated_at = ? WHERE replica_id = ?",
            (
                state,
                revision,
                values["verified_at"],
                values["last_accessed_at"],
                values["removed_at"],
                values["restored_at"],
                values["last_error_code"],
                state_hash,
                now,
                row["replica_id"],
            ),
        )
        updated = connection.execute(
            "SELECT * FROM archive_object_replicas WHERE replica_id = ?", (row["replica_id"],)
        ).fetchone()
        self._insert_revision(connection, updated, reason, now)
        return updated

    def find(
        self,
        subject_id: str,
        object_key: str,
        *,
        replica_type: str,
        provider_id: str | None = None,
    ) -> Any | None:
        query = (
            "SELECT * FROM archive_object_replicas WHERE subject_id = ? AND object_key = ? "
            "AND replica_type = ?"
        )
        parameters: tuple[Any, ...] = (subject_id, object_key, replica_type)
        if provider_id is not None:
            query += " AND provider_id = ?"
            parameters += (provider_id,)
        query += " ORDER BY updated_at DESC, replica_id DESC LIMIT 1"
        with self.database.connection() as connection:
            return connection.execute(query, parameters).fetchone()

    @staticmethod
    def _state_values(
        state: str, *, now: str, previous: Any | None, error_code: str | None
    ) -> dict[str, str | None]:
        prior: dict[str, str | None] = (
            {
                "verified_at": None,
                "last_accessed_at": None,
                "removed_at": None,
                "restored_at": None,
            }
            if previous is None
            else {
                "verified_at": previous["verified_at"],
                "last_accessed_at": previous["last_accessed_at"],
                "removed_at": previous["removed_at"],
                "restored_at": previous["restored_at"],
            }
        )
        if state in {"verified", "present"}:
            prior["verified_at"] = prior["verified_at"] or now
            prior["last_accessed_at"] = now
        if state == "absent":
            prior["removed_at"] = now
        if state == "present" and previous is not None and previous["state"] == "restoring":
            prior["restored_at"] = now
            prior["removed_at"] = None
        return {**prior, "last_error_code": error_code}

    @staticmethod
    def _state_hash(
        subject_id: str,
        object_key: str,
        object_kind: str,
        replica_type: str,
        provider_id: str,
        ciphertext_hash: str,
        byte_size: int,
        state: str,
        *,
        verified_at: str | None,
        last_accessed_at: str | None,
        removed_at: str | None,
        restored_at: str | None,
        last_error_code: str | None,
    ) -> str:
        return content_hash(
            {
                "subject_id": subject_id,
                "object_key": object_key,
                "object_kind": object_kind,
                "replica_type": replica_type,
                "provider_id": provider_id,
                "ciphertext_hash": ciphertext_hash,
                "byte_size": byte_size,
                "state": state,
                "verified_at": verified_at,
                "last_accessed_at": last_accessed_at,
                "removed_at": removed_at,
                "restored_at": restored_at,
                "last_error_code": last_error_code,
            }
        )

    @classmethod
    def _insert_revision(cls, connection: Any, row: Any, reason: str, created_at: str) -> None:
        connection.execute(
            "INSERT INTO archive_object_replica_revisions(revision_id, replica_id, subject_id, "
            "revision_number, object_key, object_kind, replica_type, provider_id, "
            "ciphertext_hash, byte_size, state, verified_at, last_accessed_at, removed_at, "
            "restored_at, last_error_code, reason, state_hash, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id("archive-replica-rev"),
                row["replica_id"],
                row["subject_id"],
                row["current_revision"],
                row["object_key"],
                row["object_kind"],
                row["replica_type"],
                row["provider_id"],
                row["ciphertext_hash"],
                row["byte_size"],
                row["state"],
                row["verified_at"],
                row["last_accessed_at"],
                row["removed_at"],
                row["restored_at"],
                row["last_error_code"],
                reason,
                row["state_hash"],
                created_at,
            ),
        )
