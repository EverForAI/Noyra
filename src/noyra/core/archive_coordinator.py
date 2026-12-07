"""Orchestration for staged cloud archive uploads and local replica lifecycle."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from .admission import current_commit_scope
from .archive import resolve_subject_archive_root
from .archive_provider import (
    ArchiveProvider,
    archive_provider_id,
    get_archive_payload,
)
from .archive_replica_ledger import ArchiveReplicaLedger
from .archive_storage import ArchiveKeyring, LocalArchiveProvider
from .archive_transfer_queue import ArchiveTransferQueue
from .database import Database
from .errors import ArchiveKeyUnavailableError, IntegrityError, PayloadLimitError
from .identity import validate_subject_id


class CloudArchiveCoordinator:
    """Copy compacted snapshots to optional cloud storage without blocking local runtime."""

    def __init__(
        self,
        database: Database,
        subject_id: str,
        staging_root: Path | str,
        provider: ArchiveProvider | None = None,
        local_archive_root: Path | str | None = None,
    ):
        from .storage import ArchiveStore

        self.database = database
        self.subject_id = validate_subject_id(subject_id)
        self.provider = provider
        self.queue = ArchiveTransferQueue(database, subject_id, staging_root)
        self.archives = ArchiveStore(database)
        self.replicas = ArchiveReplicaLedger(database)
        self.local_archive_root = (
            None
            if local_archive_root is None
            else resolve_subject_archive_root(
                database,
                self.subject_id,
                local_archive_root,
                create=False,
            )
        )
        self.keyring = ArchiveKeyring.from_env() if ArchiveKeyring.configured() else None

    def tick(
        self,
        *,
        garbage_collect_local: bool = False,
        allow_staging: bool = True,
        checkpoint: Callable[[], None] | None = None,
    ) -> dict[str, int]:
        """Run one bounded cloud maintenance pass.

        ``allow_staging=False`` preserves pressure-relieving work on payloads
        that are already queued while preventing this tick from copying any
        additional snapshots or local archive segments into the staging area.
        """
        orphaned = 0
        if checkpoint is not None:
            checkpoint()
        if self.keyring is not None and allow_staging:
            self.keyring.record_revision(self.database, self.subject_id)
            if checkpoint is not None:
                checkpoint()
        if garbage_collect_local:
            orphaned = self.queue.gc_orphans(limit=4)
            if checkpoint is not None:
                checkpoint()
        self._recover_local_transitions()
        if checkpoint is not None:
            checkpoint()
        if self.provider is None:
            return {
                "uploaded": 0,
                "failed": 0,
                "dead": 0,
                "garbage_collected": orphaned,
            }
        readiness = getattr(self.provider, "readiness", None)
        if callable(readiness):
            status = readiness()
            if not isinstance(status, dict) or not bool(status.get("ready")):
                # Do not burn durable queue attempts while a provider circuit
                # is open.  After cooldown, readiness performs the single
                # half-open probe and a successful tick resumes normal work.
                return {
                    "uploaded": 0,
                    "failed": 0,
                    "dead": 0,
                    "garbage_collected": orphaned,
                }
        if allow_staging:
            with self.database.connection() as connection:
                rows = connection.execute(
                    """SELECT s.* FROM snapshot_archives s
                       LEFT JOIN storage_archives a
                         ON a.subject_id = s.subject_id
                        AND a.object_key = 'snapshots/' || s.archive_id || '.zlib'
                       WHERE s.subject_id = ?
                         AND (a.archive_id IS NULL OR a.status != 'verified')
                       ORDER BY s.created_at LIMIT 4""",
                    (self.subject_id,),
                ).fetchmany(4)
            for row in rows:
                if checkpoint is not None:
                    checkpoint()
                object_key = f"snapshots/{row['archive_id']}.zlib"
                payload = bytes(row["compressed_payload"])
                with self.database.connection() as connection:
                    transfer = connection.execute(
                        "SELECT status FROM archive_transfer_queue "
                        "WHERE subject_id = ? AND object_key = ?",
                        (self.subject_id, object_key),
                    ).fetchone()
                    archive = connection.execute(
                        "SELECT archive_id FROM storage_archives "
                        "WHERE subject_id = ? AND object_key = ?",
                        (self.subject_id, object_key),
                    ).fetchone()
                if archive is None:
                    self.archives.register(
                        self.subject_id,
                        storage_class="cloud",
                        object_key=object_key,
                        byte_size=len(payload),
                        payload=payload,
                    )
                if transfer is None:
                    self.queue.enqueue(object_key, payload)
            self._queue_event_segments()
            self._queue_observation_segments()
        result = self.queue.drain(self.provider, limit=4, checkpoint=checkpoint)
        result["garbage_collected"] = orphaned + (
            self._garbage_collect_local(limit=4) if garbage_collect_local else 0
        )
        return result

    def _queue_event_segments(self) -> None:
        if self.local_archive_root is None or self.provider is None:
            return
        provider_id = archive_provider_id(self.provider)
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT s.* FROM event_payload_segments s
                   WHERE s.subject_id = ? AND NOT EXISTS (
                       SELECT 1 FROM archive_object_replicas r
                       WHERE r.subject_id = s.subject_id AND r.object_key = s.object_key
                         AND r.replica_type = 'cloud' AND r.provider_id = ?
                         AND r.state = 'verified'
                    ) ORDER BY s.created_at LIMIT 4""",
                (self.subject_id, provider_id),
            ).fetchmany(4)
        root = self.local_archive_root
        for row in rows:
            object_key = str(row["object_key"])
            payload_path = (root / object_key).resolve()
            if root not in payload_path.parents or not payload_path.is_file():
                continue
            size = payload_path.stat().st_size
            with payload_path.open("rb") as stream:
                payload = stream.read(size + 1)
            if len(payload) != size:
                raise IntegrityError("local event archive size changed during cloud staging")
            ciphertext_hash = hashlib.sha256(payload).hexdigest()
            self.replicas.ensure(
                self.subject_id,
                object_key,
                replica_type="local",
                provider_id="local-cold-v1",
                ciphertext_hash=ciphertext_hash,
                byte_size=size,
                state="present",
                reason="local event archive discovered",
            )
            with self.database.connection() as connection:
                archive = connection.execute(
                    "SELECT archive_id FROM storage_archives "
                    "WHERE subject_id = ? AND object_key = ?",
                    (self.subject_id, object_key),
                ).fetchone()
                transfer = connection.execute(
                    "SELECT status FROM archive_transfer_queue "
                    "WHERE subject_id = ? AND object_key = ?",
                    (self.subject_id, object_key),
                ).fetchone()
            if archive is None:
                self.archives.register(
                    self.subject_id,
                    storage_class="cloud",
                    object_key=object_key,
                    byte_size=len(payload),
                    payload=payload,
                )
            if transfer is None or transfer["status"] not in {"queued", "uploading"}:
                self.queue.enqueue(object_key, payload)

    def _queue_observation_segments(self) -> None:
        if self.local_archive_root is None or self.provider is None:
            return
        provider_id = archive_provider_id(self.provider)
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT s.* FROM observation_content_segments s
                   WHERE s.subject_id = ? AND NOT EXISTS (
                       SELECT 1 FROM archive_object_replicas r
                       WHERE r.subject_id = s.subject_id AND r.object_key = s.object_key
                         AND r.replica_type = 'cloud' AND r.provider_id = ?
                         AND r.state = 'verified'
                    ) ORDER BY s.created_at LIMIT 4""",
                (self.subject_id, provider_id),
            ).fetchmany(4)
        root = self.local_archive_root
        for row in rows:
            object_key = str(row["object_key"])
            payload_path = (root / object_key).resolve()
            if root not in payload_path.parents or not payload_path.is_file():
                continue
            size = payload_path.stat().st_size
            with payload_path.open("rb") as stream:
                payload = stream.read(size + 1)
            if len(payload) != size:
                raise IntegrityError("local observation archive size changed during cloud staging")
            ciphertext_hash = hashlib.sha256(payload).hexdigest()
            self.replicas.ensure(
                self.subject_id,
                object_key,
                replica_type="local",
                provider_id="local-cold-v1",
                ciphertext_hash=ciphertext_hash,
                byte_size=size,
                state="present",
                reason="local observation archive discovered",
            )
            with self.database.connection() as connection:
                archive = connection.execute(
                    "SELECT archive_id FROM storage_archives "
                    "WHERE subject_id = ? AND object_key = ?",
                    (self.subject_id, object_key),
                ).fetchone()
                transfer = connection.execute(
                    "SELECT status FROM archive_transfer_queue "
                    "WHERE subject_id = ? AND object_key = ?",
                    (self.subject_id, object_key),
                ).fetchone()
            if archive is None:
                self.archives.register(
                    self.subject_id,
                    storage_class="cloud",
                    object_key=object_key,
                    byte_size=len(payload),
                    payload=payload,
                )
            if transfer is None or transfer["status"] not in {"queued", "uploading"}:
                self.queue.enqueue(object_key, payload)

    def _recover_local_transitions(self) -> None:
        if self.local_archive_root is None:
            return
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM archive_object_replicas WHERE subject_id = ? "
                "AND replica_type = 'local' AND state IN ('gc_pending', 'restoring') "
                "ORDER BY updated_at, replica_id LIMIT 100",
                (self.subject_id,),
            ).fetchmany(100)
        for row in rows:
            path = (self.local_archive_root / str(row["object_key"])).resolve()
            state = "absent"
            error_code = None
            if self.local_archive_root not in path.parents or path.is_symlink():
                state = "corrupt"
                error_code = "invalid_local_path"
            elif path.is_file():
                try:
                    with path.open("rb") as stream:
                        payload = stream.read(int(row["byte_size"]) + 1)
                    if (
                        len(payload) == int(row["byte_size"])
                        and hashlib.sha256(payload).hexdigest() == row["ciphertext_hash"]
                    ):
                        state = "present"
                    else:
                        state = "corrupt"
                        error_code = "ciphertext_mismatch"
                except OSError as error:
                    state = "unavailable"
                    error_code = type(error).__name__
            self.replicas.transition(
                str(row["replica_id"]),
                state,
                reason="archive replica transition recovered after interruption",
                error_code=error_code,
            )

    def _garbage_collect_local(self, *, limit: int) -> int:
        if self.local_archive_root is None or self.provider is None or self.keyring is None:
            return 0
        provider_id = archive_provider_id(self.provider)
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT local.*, cloud.replica_id AS cloud_replica_id "
                "FROM archive_object_replicas local "
                "JOIN archive_object_replicas cloud ON cloud.subject_id = local.subject_id "
                "AND cloud.object_key = local.object_key AND cloud.replica_type = 'cloud' "
                "AND cloud.provider_id = ? AND cloud.state = 'verified' "
                "WHERE local.subject_id = ? AND local.replica_type = 'local' "
                "AND local.state = 'present' ORDER BY local.updated_at, local.replica_id LIMIT ?",
                (provider_id, self.subject_id, max(1, min(limit, 100))),
            ).fetchmany(max(1, min(limit, 100)))
        removed = 0
        for row in rows:
            object_key = str(row["object_key"])
            pending = self.replicas.transition(
                str(row["replica_id"]),
                "gc_pending",
                reason="local archive garbage collection started",
            )
            try:
                local_provider, expected_plaintext_hash = self._segment_provider(object_key)
            except ArchiveKeyUnavailableError as error:
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive garbage collection awaits its encryption key",
                    error_code=type(error).__name__,
                )
                continue
            except IntegrityError as error:
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive retained because its segment metadata is invalid",
                    error_code=type(error).__name__,
                )
                continue
            expected_ciphertext_hash = str(row["ciphertext_hash"])
            try:
                local_stored = local_provider.get_stored(
                    object_key, max_bytes=int(row["byte_size"])
                )
            except FileNotFoundError as error:
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "absent",
                    reason="local archive was already absent before garbage collection",
                    error_code=type(error).__name__,
                )
                continue
            except OSError as error:
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive garbage collection could not read the local object",
                    error_code=type(error).__name__,
                )
                continue
            if (
                len(local_stored) != int(row["byte_size"])
                or hashlib.sha256(local_stored).hexdigest() != expected_ciphertext_hash
            ):
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "corrupt",
                    reason="local archive failed verification before garbage collection",
                    error_code="ciphertext_mismatch",
                )
                raise IntegrityError("local archive ciphertext mismatch before garbage collection")
            try:
                remote_stored = get_archive_payload(
                    self.provider, object_key, max_bytes=int(row["byte_size"])
                )
            except FileNotFoundError as error:
                self._mark_cloud_replica_failure(row, "missing", error)
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive retained because the cloud replica is missing",
                )
                continue
            except OSError as error:
                self._mark_cloud_replica_failure(row, "unavailable", error)
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive retained because the cloud replica is unavailable",
                    error_code=type(error).__name__,
                )
                continue
            except (IntegrityError, PayloadLimitError) as error:
                self._mark_cloud_replica_failure(row, "corrupt", error)
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive retained because cloud verification failed",
                    error_code=type(error).__name__,
                )
                continue
            except Exception as error:
                self._mark_cloud_replica_failure(row, "unavailable", error)
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive retained because the cloud provider failed",
                    error_code=type(error).__name__,
                )
                continue
            if (
                len(remote_stored) != int(row["byte_size"])
                or remote_stored != local_stored
                or hashlib.sha256(remote_stored).hexdigest() != expected_ciphertext_hash
            ):
                mismatch_error = IntegrityError("cloud archive replica ciphertext mismatch")
                self._mark_cloud_replica_failure(row, "corrupt", mismatch_error)
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive retained because the cloud replica is corrupt",
                    error_code=type(mismatch_error).__name__,
                )
                continue
            try:
                plaintext = local_provider.decrypt_stored(object_key, remote_stored)
                if hashlib.sha256(plaintext).hexdigest() != expected_plaintext_hash:
                    raise IntegrityError("archive replica plaintext hash mismatch before local GC")
            except Exception as error:
                self._mark_cloud_replica_failure(row, "corrupt", error)
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "corrupt",
                    reason="local archive plaintext failed verification before garbage collection",
                    error_code=type(error).__name__,
                )
                raise
            try:
                with current_commit_scope():
                    local_provider.delete(object_key)
                    self.replicas.transition(
                        str(pending["replica_id"]),
                        "absent",
                        reason="local archive garbage collection completed",
                    )
            except OSError as error:
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "present",
                    reason="local archive garbage collection delete was deferred",
                    error_code=type(error).__name__,
                )
                continue
            removed += 1
        return removed

    def _mark_cloud_replica_failure(self, row: Any, state: str, error: Exception) -> None:
        with suppress(IntegrityError):
            self.replicas.transition(
                str(row["cloud_replica_id"]),
                state,
                reason="cloud archive verification failed before local garbage collection",
                error_code=type(error).__name__,
            )

    def _segment_provider(self, object_key: str) -> tuple[LocalArchiveProvider, str]:
        if self.local_archive_root is None or self.keyring is None:
            raise IntegrityError("local archive storage is unavailable")
        if object_key.startswith("events/"):
            query = (
                "SELECT compressed_hash, encryption_key_id, encryption_key_fingerprint "
                "FROM event_payload_segments WHERE subject_id = ? AND object_key = ?"
            )
        elif object_key.startswith("observations/"):
            query = (
                "SELECT compressed_hash, encryption_key_id, encryption_key_fingerprint "
                "FROM observation_content_segments WHERE subject_id = ? AND object_key = ?"
            )
        else:
            raise IntegrityError("archive segment object kind is unsupported")
        with self.database.connection() as connection:
            row = connection.execute(query, (self.subject_id, object_key)).fetchone()
        if row is None:
            raise IntegrityError("archive segment metadata is missing")
        provider = self.keyring.provider(
            self.local_archive_root,
            key_id=row["encryption_key_id"],
            fingerprint=row["encryption_key_fingerprint"],
            create_root=False,
        )
        return provider, str(row["compressed_hash"])
