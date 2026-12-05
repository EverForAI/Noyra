"""Durable leased upload and orphan-GC queue for archive replicas."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

from .admission import current_commit_scope
from .archive import (
    ARCHIVE_EXPIRED_LEASE_RECOVERY_BUDGET,
    ARCHIVE_ORPHAN_REFERENCE_BUDGET,
    ArchiveProvider,
    ArchiveReplicaLedger,
    archive_provider_id,
    get_archive_payload,
)
from .archive_storage import LocalArchiveProvider
from .database import Database
from .errors import IntegrityError, PayloadLimitError
from .identity import IdentityStore, validate_subject_id
from .subject_storage import SubjectStorageDirectory
from .types import new_id, utc_now


class ArchiveTransferQueue:
    """Durable upload queue with leased claims, CAS completion, and bounded retries."""

    def __init__(self, database: Database, subject_id: str, root: Path | str):
        self.database = database
        self.subject_id = validate_subject_id(subject_id)
        self.root = Path(root).expanduser().resolve()
        self.storage_key: str | None = None
        self.legacy_storage_path_is_unambiguous = False

    def enqueue(self, object_key: str, payload: bytes, *, storage_class: str = "cloud") -> str:
        if storage_class not in {"cold", "cloud"}:
            raise ValueError("invalid transfer storage class")
        key_parts = object_key.split("/")
        if (
            not object_key.strip()
            or object_key.startswith("/")
            or "\\" in object_key
            or any(part in {"", ".", ".."} for part in key_parts)
        ):
            raise ValueError("archive transfer object key must be a canonical relative POSIX path")
        # Queue staging is a filesystem write followed by its durable queue
        # row.  Keep both under the active runtime commit fence when called
        # from a leased background tick; otherwise a quarantine between the
        # two steps could leave an unowned payload with no recovery row.
        with current_commit_scope():
            queue_root = self._queue_root(create=True)
            payload_path = queue_root / object_key
            payload_path = payload_path.resolve()
            if queue_root not in payload_path.parents:
                raise ValueError("archive queue path escapes its root")
            payload_path.parent.mkdir(parents=True, exist_ok=True)
            current = payload_path.parent
            while current != queue_root:
                if current.is_symlink():
                    raise ValueError("archive queue path contains a symbolic link")
                current = current.parent
            if payload_path.is_symlink():
                raise ValueError("archive queue target cannot be a symbolic link")
            now = utc_now()
            payload_hash = hashlib.sha256(payload).hexdigest()
            with self.database.transaction() as connection:
                existing = connection.execute(
                    "SELECT * FROM archive_transfer_queue WHERE subject_id = ? AND object_key = ?",
                    (self.subject_id, object_key),
                ).fetchone()
                if existing is not None:
                    if (
                        str(existing["storage_class"]) != storage_class
                        or int(existing["byte_size"]) != len(payload)
                        or str(existing["content_hash"]) != payload_hash
                    ):
                        raise IntegrityError(
                            "archive transfer object key cannot be rebound to different content"
                        )
                    transfer_id = str(existing["transfer_id"])
                    if existing["status"] == "uploading":
                        return transfer_id
                    payload_path = self._queued_payload_path(existing["payload_path"])
                else:
                    transfer_id = new_id("transfer")

                temporary = payload_path.with_name(f".{new_id('qwrite')}.tmp")
                try:
                    descriptor = os.open(
                        temporary,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                        0o600,
                    )
                    try:
                        view = memoryview(payload)
                        while view:
                            written = os.write(descriptor, view)
                            if written <= 0:
                                raise OSError("archive queue write made no progress")
                            view = view[written:]
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                    os.replace(temporary, payload_path)
                    LocalArchiveProvider._fsync_parent_directory(payload_path.parent)
                except Exception:
                    temporary.unlink(missing_ok=True)
                    raise

                if existing is not None:
                    connection.execute(
                        "UPDATE archive_transfer_queue SET status = 'queued', attempts = 0, "
                        "next_attempt_at = ?, last_error = NULL, claim_token = NULL, "
                        "lease_owner = NULL, lease_expires_at = NULL, updated_at = ? "
                        "WHERE transfer_id = ?",
                        (now, now, transfer_id),
                    )
                    return transfer_id
                connection.execute(
                    """INSERT INTO archive_transfer_queue(
                        transfer_id, subject_id, storage_class, object_key, payload_path,
                        byte_size, content_hash, status, attempts, next_attempt_at,
                        last_error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, NULL, ?, ?)
                    """,
                    (
                        transfer_id,
                        self.subject_id,
                        storage_class,
                        object_key,
                        str(payload_path),
                        len(payload),
                        payload_hash,
                        now,
                        now,
                        now,
                    ),
                )
            return transfer_id

    def drain(
        self,
        provider: ArchiveProvider,
        *,
        limit: int = 10,
        max_attempts: int = 5,
        lease_seconds: int = 900,
        worker_owner: str | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> dict[str, int]:
        if isinstance(lease_seconds, bool) or not 1 <= lease_seconds <= 86_400:
            raise ValueError("archive transfer lease must be between 1 and 86400 seconds")
        owner = worker_owner or new_id("archive-worker")
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("archive transfer worker owner is required")
        if checkpoint is not None:
            checkpoint()
        provider_id = archive_provider_id(provider)
        now = utc_now()
        recovered = 0
        while recovered < ARCHIVE_EXPIRED_LEASE_RECOVERY_BUDGET:
            with self.database.transaction() as connection:
                transfer = connection.execute(
                    "SELECT transfer_id, object_key FROM archive_transfer_queue "
                    "WHERE subject_id = ? AND status = 'uploading' "
                    "AND (lease_expires_at IS NULL OR lease_expires_at <= ?) "
                    "ORDER BY lease_expires_at, transfer_id LIMIT 1",
                    (self.subject_id, now),
                ).fetchone()
                if transfer is None:
                    break
                changed = connection.execute(
                    "UPDATE archive_transfer_queue SET status = 'failed', last_error = ?, "
                    "next_attempt_at = ?, claim_token = NULL, lease_owner = NULL, "
                    "lease_expires_at = NULL, updated_at = ? WHERE transfer_id = ? "
                    "AND subject_id = ? AND status = 'uploading' "
                    "AND (lease_expires_at IS NULL OR lease_expires_at <= ?)",
                    (
                        "expired_upload_lease_recovered",
                        now,
                        now,
                        transfer["transfer_id"],
                        self.subject_id,
                        now,
                    ),
                )
                if changed.rowcount != 1:
                    continue
                replica = connection.execute(
                    "SELECT * FROM archive_object_replicas WHERE subject_id = ? "
                    "AND object_key = ? AND replica_type = 'cloud' AND provider_id = ? "
                    "AND state = 'uploading' ORDER BY updated_at DESC, replica_id DESC LIMIT 1",
                    (self.subject_id, transfer["object_key"], provider_id),
                ).fetchone()
                if replica is not None:
                    replicas = ArchiveReplicaLedger(self.database)
                    replicas._transition_connection(
                        connection,
                        replica,
                        "unavailable",
                        reason="expired archive upload lease recovered",
                        error_code="expired_upload_lease_recovered",
                    )
            recovered += 1
        bounded_limit = max(1, min(limit, 100))
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM archive_transfer_queue WHERE subject_id = ? "
                "AND status IN ('queued','failed') AND next_attempt_at <= ? "
                "ORDER BY next_attempt_at, transfer_id LIMIT ?",
                (self.subject_id, now, bounded_limit),
            ).fetchmany(bounded_limit)
        result = {"uploaded": 0, "failed": 0, "dead": 0}
        replicas = ArchiveReplicaLedger(self.database)
        for candidate in rows:
            if checkpoint is not None:
                checkpoint()
            claim_now = utc_now()
            transfer_id = str(candidate["transfer_id"])
            claim_token = new_id("archive-claim")
            lease_expires_at = self._lease_expiry(claim_now, lease_seconds)
            replica_id: str | None = None
            with self.database.transaction() as connection:
                claimed = connection.execute(
                    "UPDATE archive_transfer_queue SET status = 'uploading', "
                    "attempts = attempts + 1, claim_token = ?, lease_owner = ?, "
                    "lease_expires_at = ?, updated_at = ? WHERE transfer_id = ? "
                    "AND subject_id = ? AND status IN ('queued','failed') "
                    "AND next_attempt_at <= ?",
                    (
                        claim_token,
                        owner,
                        lease_expires_at,
                        claim_now,
                        transfer_id,
                        self.subject_id,
                        claim_now,
                    ),
                )
                if claimed.rowcount != 1:
                    continue
                row = connection.execute(
                    "SELECT * FROM archive_transfer_queue WHERE transfer_id = ? "
                    "AND claim_token = ?",
                    (transfer_id, claim_token),
                ).fetchone()
                if row is None:
                    continue
                object_key = str(row["object_key"])
                attempts = int(row["attempts"])
                if object_key.startswith(("events/", "observations/")):
                    replica = replicas._ensure_connection(
                        connection,
                        self.subject_id,
                        object_key,
                        replica_type="cloud",
                        provider_id=provider_id,
                        ciphertext_hash=str(row["content_hash"]),
                        byte_size=int(row["byte_size"]),
                        state="uploading",
                        reason="archive upload claim acquired",
                    )
                    replica_id = str(replica["replica_id"])
            try:
                if checkpoint is not None:
                    checkpoint()
                payload_path = self._queued_payload_path(row["payload_path"])
                with payload_path.open("rb") as stream:
                    payload = stream.read(int(row["byte_size"]) + 1)
                if len(payload) != int(row["byte_size"]) or (
                    hashlib.sha256(payload).hexdigest() != row["content_hash"]
                ):
                    raise OSError("archive queue payload checksum mismatch")
                digest = provider.put(object_key, payload)
                if not self._renew_claim(
                    transfer_id,
                    claim_token,
                    owner,
                    lease_seconds=lease_seconds,
                ):
                    # The provider result is now deliberately unknown.  A new
                    # owner will reconcile the idempotent object key after the
                    # expired lease is recovered; this worker must not commit.
                    continue
                if checkpoint is not None:
                    checkpoint()
                if digest != row["content_hash"]:
                    raise OSError("archive provider checksum mismatch")
                restored = get_archive_payload(
                    provider,
                    object_key,
                    max_bytes=int(row["byte_size"]),
                )
                if len(restored) != int(row["byte_size"]) or (
                    hashlib.sha256(restored).hexdigest() != row["content_hash"]
                ):
                    raise IntegrityError("archive provider readback checksum mismatch")
            except Exception as error:
                if checkpoint is not None:
                    checkpoint()
                dead = attempts >= max(1, max_attempts)
                status = "dead" if dead else "failed"
                retry_at = (
                    datetime.fromisoformat(utc_now()) + timedelta(seconds=min(3_600, 2**attempts))
                ).isoformat(timespec="milliseconds")
                updated = False
                with self.database.transaction() as connection:
                    changed = connection.execute(
                        "UPDATE archive_transfer_queue SET status = ?, last_error = ?, "
                        "next_attempt_at = ?, claim_token = NULL, lease_owner = NULL, "
                        "lease_expires_at = NULL, updated_at = ? WHERE transfer_id = ? "
                        "AND status = 'uploading' AND claim_token = ? AND lease_owner = ?",
                        (
                            status,
                            type(error).__name__,
                            retry_at,
                            utc_now(),
                            transfer_id,
                            claim_token,
                            owner,
                        ),
                    )
                    updated = changed.rowcount == 1
                    if updated and replica_id is not None:
                        replica = connection.execute(
                            "SELECT * FROM archive_object_replicas WHERE replica_id = ?",
                            (replica_id,),
                        ).fetchone()
                        replica_state = (
                            "missing"
                            if isinstance(error, FileNotFoundError)
                            else "corrupt"
                            if isinstance(error, (IntegrityError, PayloadLimitError))
                            else "unavailable"
                        )
                        replicas._transition_connection(
                            connection,
                            replica,
                            replica_state,
                            reason="archive upload verification failed",
                            error_code=type(error).__name__,
                        )
                if updated:
                    result[status] += 1
                continue
            committed = False
            with current_commit_scope():
                if checkpoint is not None:
                    checkpoint()
                with self.database.transaction() as connection:
                    completed_at = utc_now()
                    changed = connection.execute(
                        "UPDATE archive_transfer_queue SET status = 'uploaded', last_error = NULL, "
                        "claim_token = NULL, lease_owner = NULL, lease_expires_at = NULL, "
                        "updated_at = ? WHERE transfer_id = ? AND status = 'uploading' "
                        "AND claim_token = ? AND lease_owner = ? AND lease_expires_at > ?",
                        (
                            completed_at,
                            transfer_id,
                            claim_token,
                            owner,
                            completed_at,
                        ),
                    )
                    if changed.rowcount == 1:
                        connection.execute(
                            "UPDATE storage_archives SET status = 'verified', verified_at = ? "
                            "WHERE subject_id = ? AND object_key = ? AND content_hash = ?",
                            (
                                completed_at,
                                self.subject_id,
                                row["object_key"],
                                row["content_hash"],
                            ),
                        )
                        if replica_id is not None:
                            replica = connection.execute(
                                "SELECT * FROM archive_object_replicas WHERE replica_id = ?",
                                (replica_id,),
                            ).fetchone()
                            replicas._transition_connection(
                                connection,
                                replica,
                                "verified",
                                reason="archive cloud readback verified",
                                error_code=None,
                            )
                        committed = True
            if not committed:
                continue
            # A crash after the committed CAS can only leave a redundant queue
            # payload.  Uploaded rows are authoritative, so cleanup is safe
            # and repeatable on every subsequent drain.
            with suppress(OSError):
                payload_path.unlink(missing_ok=True)
            result["uploaded"] += 1
        self._cleanup_uploaded_payloads(limit=max(1, min(limit, 100)))
        return result

    @staticmethod
    def _lease_expiry(now: str, lease_seconds: int) -> str:
        return (datetime.fromisoformat(now) + timedelta(seconds=lease_seconds)).isoformat(
            timespec="milliseconds"
        )

    def _renew_claim(
        self,
        transfer_id: str,
        claim_token: str,
        owner: str,
        *,
        lease_seconds: int,
    ) -> bool:
        now = utc_now()
        expires_at = self._lease_expiry(now, lease_seconds)
        with self.database.transaction() as connection:
            changed = connection.execute(
                "UPDATE archive_transfer_queue SET lease_expires_at = ?, updated_at = ? "
                "WHERE transfer_id = ? AND subject_id = ? AND status = 'uploading' "
                "AND claim_token = ? AND lease_owner = ? AND lease_expires_at > ?",
                (
                    expires_at,
                    now,
                    transfer_id,
                    self.subject_id,
                    claim_token,
                    owner,
                    now,
                ),
            )
        return changed.rowcount == 1

    def _cleanup_uploaded_payloads(self, *, limit: int) -> int:
        bounded_limit = max(1, min(limit, 1_000))
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT transfer_id, payload_path FROM archive_transfer_queue WHERE subject_id = ? "
                "AND status = 'uploaded' ORDER BY updated_at, transfer_id LIMIT ?",
                (self.subject_id, bounded_limit),
            ).fetchmany(bounded_limit)
        removed = 0
        for row in rows:
            deleted = False
            try:
                path = self._queued_payload_path(row["payload_path"])
                # Keep the SQLite write lock while unlinking the local staging
                # file.  ``enqueue`` also updates the row under BEGIN IMMEDIATE;
                # this serialization prevents a fresh queued payload from being
                # written between the SELECT and unlink and then removed by a
                # stale cleanup pass.
                with self.database.transaction() as connection:
                    current = connection.execute(
                        "SELECT payload_path FROM archive_transfer_queue "
                        "WHERE transfer_id = ? AND subject_id = ? AND status = 'uploaded'",
                        (str(row["transfer_id"]), self.subject_id),
                    ).fetchone()
                    if current is None or str(current["payload_path"]) != str(row["payload_path"]):
                        continue
                    deleted = path.exists()
                    path.unlink(missing_ok=True)
            except (IntegrityError, OSError, ValueError):
                continue
            removed += int(deleted)
        return removed

    def gc_orphans(self, *, grace_seconds: int = 3_600, limit: int = 100) -> int:
        """Delete bounded, aged queue files that have no durable queue row."""
        try:
            queue_root = self._queue_root(create=False)
        except (FileNotFoundError, ValueError):
            return 0
        if not queue_root.is_dir():
            return 0
        referenced: set[Path] = set()
        reference_cursor: str | None = None
        reference_count = 0
        while True:
            with self.database.connection() as connection:
                if reference_cursor is None:
                    row = connection.execute(
                        "SELECT transfer_id, payload_path FROM archive_transfer_queue "
                        "WHERE subject_id = ? ORDER BY transfer_id LIMIT 1",
                        (self.subject_id,),
                    ).fetchone()
                else:
                    row = connection.execute(
                        "SELECT transfer_id, payload_path FROM archive_transfer_queue "
                        "WHERE subject_id = ? AND transfer_id > ? ORDER BY transfer_id LIMIT 1",
                        (self.subject_id, reference_cursor),
                    ).fetchone()
            if row is None:
                break
            reference_cursor = str(row["transfer_id"])
            reference_count += 1
            if reference_count > ARCHIVE_ORPHAN_REFERENCE_BUDGET:
                # A complete reference set is required before deleting any
                # orphan.  Preserve all files when the bounded read is not
                # sufficient to prove completeness.
                return 0
            try:
                referenced.add(self._queued_payload_path(row["payload_path"]).resolve())
            except (IntegrityError, OSError, ValueError):
                # A malformed durable path is an integrity finding.  Preserve
                # every file rather than guessing which one belongs to it.
                return 0

        cutoff = time.time() - max(0, grace_seconds)
        bounded_limit = max(1, min(limit, 1_000))
        scan_limit = max(100, bounded_limit * 20)
        stack: list[tuple[Path, bool]] = [(queue_root, False)]
        removed = examined = 0
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        while stack and removed < bounded_limit and examined < scan_limit:
            directory, closing = stack.pop()
            if closing:
                with suppress(OSError):
                    directory.rmdir()
                continue
            try:
                entries = os.scandir(directory)
            except OSError:
                continue
            with entries:
                for entry in entries:
                    if removed >= bounded_limit or examined >= scan_limit:
                        break
                    examined += 1
                    try:
                        metadata = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(metadata.st_mode) or bool(
                        getattr(metadata, "st_file_attributes", 0) & reparse_flag
                    ):
                        continue
                    path = Path(entry.path)
                    if stat.S_ISDIR(metadata.st_mode):
                        stack.append((path, True))
                        stack.append((path, False))
                        continue
                    if (
                        not stat.S_ISREG(metadata.st_mode)
                        or metadata.st_mtime > cutoff
                        or path.resolve() in referenced
                    ):
                        continue
                    with current_commit_scope():
                        try:
                            path.unlink()
                        except OSError:
                            continue
                    removed += 1
        return removed

    def _queued_payload_path(self, value: object) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise IntegrityError("archive queue payload path is invalid")
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            raise IntegrityError("archive queue payload path is invalid")
        try:
            queue_root = self._queue_root(create=False)
        except ValueError as error:
            raise IntegrityError("archive queue subject directory is invalid") from error
        legacy_root = Path(os.path.abspath(self.root / "archive_queue" / self.subject_id))
        try:
            relative = candidate.relative_to(queue_root)
        except ValueError:
            try:
                relative = candidate.relative_to(legacy_root)
            except ValueError as error:
                raise IntegrityError("archive queue payload path escapes its root") from error
            candidate = queue_root / relative
        if not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
            raise IntegrityError("archive queue payload path escapes its root")
        resolved = candidate.resolve()
        if resolved == queue_root or queue_root not in resolved.parents:
            raise IntegrityError("archive queue payload path escapes its root")
        current = candidate.parent
        while current != queue_root:
            if current.parent == current:
                raise IntegrityError("archive queue payload path escapes its root")
            if current.is_symlink():
                raise IntegrityError("archive queue payload path contains a symbolic link")
            current = current.parent
        if candidate.is_symlink():
            raise IntegrityError("archive queue payload path cannot be a symbolic link")
        return candidate

    def _queue_root(self, *, create: bool) -> Path:
        if self.storage_key is None:
            identities = IdentityStore(self.database)
            self.storage_key = identities.storage_key(self.subject_id)
            self.legacy_storage_path_is_unambiguous = identities.legacy_storage_path_is_unambiguous(
                self.subject_id
            )
        located = SubjectStorageDirectory.locate(
            self.root / "archive_queue",
            self.storage_key,
            legacy_subject_id=self.subject_id,
            legacy_migration_allowed=self.legacy_storage_path_is_unambiguous,
            create=create,
        )
        if located is None:
            raise ValueError("archive queue subject directory is missing")
        return located
