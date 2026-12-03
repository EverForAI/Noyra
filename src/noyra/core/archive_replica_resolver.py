"""Verified cloud-to-local read-through for encrypted archive replicas."""

from __future__ import annotations

import hashlib
import os
from contextlib import suppress
from typing import Any

from .admission import current_commit_scope
from .archive import (
    ArchiveProvider,
    ArchiveReplicaLedger,
    S3ArchiveProvider,
    archive_provider_id,
    get_archive_payload,
)
from .archive_storage import LocalArchiveProvider
from .database import Database
from .errors import (
    ArchiveAuthenticationError,
    ArchiveUnavailableError,
    IntegrityError,
    PayloadLimitError,
)
from .identity import validate_subject_id


class ArchiveReplicaResolver:
    """Restore a missing local encrypted object from a fully verified cloud replica."""

    def __init__(
        self,
        database: Database,
        subject_id: str,
        *,
        cloud_provider: ArchiveProvider | None = None,
    ):
        self.database = database
        self.subject_id = validate_subject_id(subject_id)
        self._cloud_provider = cloud_provider
        self.replicas = ArchiveReplicaLedger(database)

    def cloud_provider(self) -> ArchiveProvider:
        if self._cloud_provider is not None:
            return self._cloud_provider
        if not os.getenv("NOYRA_ARCHIVE_S3_BUCKET", "").strip():
            raise ArchiveUnavailableError("cloud archive provider is not configured")
        try:
            self._cloud_provider = S3ArchiveProvider.from_env()
        except Exception as error:
            raise ArchiveUnavailableError("cloud archive provider is unavailable") from error
        return self._cloud_provider

    def restore_local(
        self,
        object_key: str,
        local_provider: LocalArchiveProvider,
        *,
        cache: bool = True,
        expected_plaintext_hash: str | None = None,
        max_plaintext_bytes: int | None = None,
    ) -> bytes:
        with self.database.connection() as connection:
            manifest = connection.execute(
                "SELECT * FROM storage_archives WHERE subject_id = ? AND object_key = ? "
                "AND storage_class = 'cloud' AND status = 'verified'",
                (self.subject_id, object_key),
            ).fetchone()
        if manifest is None:
            raise IntegrityError("verified cloud archive metadata is missing")
        provider = self.cloud_provider()
        provider_id = archive_provider_id(provider)
        with self.database.connection() as connection:
            configured_replica = connection.execute(
                "SELECT * FROM archive_object_replicas WHERE subject_id = ? AND object_key = ? "
                "AND replica_type = 'cloud' AND provider_id = ? ORDER BY updated_at DESC LIMIT 1",
                (self.subject_id, object_key, provider_id),
            ).fetchone()
            other_verified = connection.execute(
                "SELECT 1 FROM archive_object_replicas WHERE subject_id = ? AND object_key = ? "
                "AND replica_type = 'cloud' AND state = 'verified' AND provider_id != ? LIMIT 1",
                (self.subject_id, object_key, provider_id),
            ).fetchone()
        if configured_replica is None and other_verified is not None:
            raise ArchiveUnavailableError(
                "cloud archive provider does not match the verified replica"
            )
        if configured_replica is not None and (
            configured_replica["verified_at"] is None
            or configured_replica["state"] not in {"verified", "unavailable", "missing", "corrupt"}
        ):
            raise ArchiveUnavailableError("configured cloud archive replica is not verified")
        expected_size = int(manifest["byte_size"])
        expected_hash = str(manifest["content_hash"])
        stored_limit = local_provider._stored_limit(max_plaintext_bytes)
        if stored_limit is not None and expected_size > stored_limit:
            raise PayloadLimitError("cloud archive object exceeds the configured read limit")
        if not cache:
            try:
                stored = get_archive_payload(provider, object_key, max_bytes=expected_size)
            except FileNotFoundError as error:
                raise IntegrityError("verified cloud archive object is missing") from error
            except (PermissionError, OSError) as error:
                raise ArchiveUnavailableError("cloud archive object is unavailable") from error
            return self._verify_restored_payload(
                object_key,
                local_provider,
                stored,
                expected_size=expected_size,
                expected_ciphertext_hash=expected_hash,
                expected_plaintext_hash=expected_plaintext_hash,
                max_plaintext_bytes=max_plaintext_bytes,
            )
        local = self.replicas.ensure(
            self.subject_id,
            object_key,
            replica_type="local",
            provider_id="local-cold-v1",
            ciphertext_hash=expected_hash,
            byte_size=expected_size,
            state="absent",
            reason="local archive object is absent",
        )
        local = self.replicas.transition(
            str(local["replica_id"]),
            "restoring",
            reason="cloud read-through restore started",
        )
        try:
            stored = get_archive_payload(provider, object_key, max_bytes=expected_size)
            plaintext = self._verify_restored_payload(
                object_key,
                local_provider,
                stored,
                expected_size=expected_size,
                expected_ciphertext_hash=expected_hash,
                expected_plaintext_hash=expected_plaintext_hash,
                max_plaintext_bytes=max_plaintext_bytes,
            )
        except FileNotFoundError as error:
            self.replicas.transition(
                str(local["replica_id"]),
                "missing",
                reason="verified cloud replica is missing",
                error_code=type(error).__name__,
            )
            self._mark_cloud_failure(configured_replica, "missing", error)
            raise IntegrityError("verified cloud archive object is missing") from error
        except (PermissionError, OSError) as error:
            self.replicas.transition(
                str(local["replica_id"]),
                "unavailable",
                reason="cloud read-through restore is unavailable",
                error_code=type(error).__name__,
            )
            self._mark_cloud_failure(configured_replica, "unavailable", error)
            raise ArchiveUnavailableError("cloud archive object is unavailable") from error
        except (ArchiveAuthenticationError, IntegrityError, PayloadLimitError) as error:
            self.replicas.transition(
                str(local["replica_id"]),
                "corrupt",
                reason="cloud read-through restore failed integrity verification",
                error_code=type(error).__name__,
            )
            self._mark_cloud_failure(configured_replica, "corrupt", error)
            raise
        except Exception as error:
            self.replicas.transition(
                str(local["replica_id"]),
                "unavailable",
                reason="cloud read-through restore provider failed",
                error_code=type(error).__name__,
            )
            self._mark_cloud_failure(configured_replica, "unavailable", error)
            raise ArchiveUnavailableError("cloud archive object is unavailable") from error
        try:
            # Cache publication and its replica state are one fenced commit.
            # If a pause/quarantine wins before this scope is entered, no
            # stale worker can materialize a local object after the boundary.
            with current_commit_scope():
                local_provider.put_stored(object_key, stored)
                self.replicas.transition(
                    str(local["replica_id"]),
                    "present",
                    reason="cloud read-through restore completed",
                )
        except OSError as error:
            self.replicas.transition(
                str(local["replica_id"]),
                "unavailable",
                reason="cloud read-through local cache write failed",
                error_code=type(error).__name__,
            )
            raise ArchiveUnavailableError("local archive cache is unavailable") from error
        self.replicas.ensure(
            self.subject_id,
            object_key,
            replica_type="cloud",
            provider_id=provider_id,
            ciphertext_hash=expected_hash,
            byte_size=expected_size,
            state="verified",
            reason="cloud replica verified during read-through",
        )
        return plaintext

    @staticmethod
    def _verify_restored_payload(
        object_key: str,
        local_provider: LocalArchiveProvider,
        stored: bytes,
        *,
        expected_size: int,
        expected_ciphertext_hash: str,
        expected_plaintext_hash: str | None,
        max_plaintext_bytes: int | None,
    ) -> bytes:
        if (
            len(stored) != expected_size
            or hashlib.sha256(stored).hexdigest() != expected_ciphertext_hash
        ):
            raise IntegrityError("cloud archive read-through checksum mismatch")
        plaintext = local_provider.decrypt_stored(object_key, stored)
        if max_plaintext_bytes is not None and len(plaintext) > max_plaintext_bytes:
            raise PayloadLimitError("archive object exceeds the configured read limit")
        if (
            expected_plaintext_hash is not None
            and hashlib.sha256(plaintext).hexdigest() != expected_plaintext_hash
        ):
            raise IntegrityError("cloud archive read-through plaintext hash mismatch")
        return plaintext

    def _mark_cloud_failure(self, replica: Any | None, state: str, error: Exception) -> None:
        if replica is None:
            return
        with suppress(IntegrityError):
            self.replicas.transition(
                str(replica["replica_id"]),
                state,
                reason="cloud archive read-through verification failed",
                error_code=type(error).__name__,
            )
