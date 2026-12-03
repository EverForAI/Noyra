"""Provider-neutral archive interface for cold subject data.

The runtime never hands provider credentials to a model.  Providers receive
bytes and object keys only; failures are reported to the caller and can be
queued for a later retry.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from .admission import current_commit_scope
from .archive_provider import (
    ArchiveProvider as ArchiveProvider,
)
from .archive_provider import (
    S3ArchiveProvider as S3ArchiveProvider,
)
from .archive_provider import (
    archive_provider_id as archive_provider_id,
)
from .archive_provider import (
    get_archive_payload as get_archive_payload,
)
from .archive_staging import ArchiveStagingLedger as ArchiveStagingLedger
from .archive_storage import (
    ARCHIVE_KEYRING_FORMAT as ARCHIVE_KEYRING_FORMAT,
)
from .archive_storage import (
    MAX_ARCHIVE_KEYRING_BYTES as MAX_ARCHIVE_KEYRING_BYTES,
)
from .archive_storage import (
    MAX_ARCHIVE_KEYS as MAX_ARCHIVE_KEYS,
)
from .archive_storage import (
    ArchiveKeyMaterial as ArchiveKeyMaterial,
)
from .archive_storage import (
    ArchiveKeyring as ArchiveKeyring,
)
from .archive_storage import (
    LocalArchiveProvider as LocalArchiveProvider,
)
from .database import Database
from .errors import (
    ArchiveKeyUnavailableError,
    IntegrityError,
    PayloadLimitError,
)
from .identity import IdentityStore, validate_subject_id
from .subject_storage import SubjectStorageDirectory
from .types import content_hash, new_id, utc_now

ARCHIVE_EXPIRED_LEASE_RECOVERY_BUDGET = 1_000
ARCHIVE_ORPHAN_REFERENCE_BUDGET = 100_000


def resolve_subject_archive_root(
    database: Database,
    subject_id: str,
    root: Path | str,
    *,
    create: bool = False,
    read_only: bool = False,
) -> Path:
    """Resolve the keyed archive directory while retaining legacy fallback.

    Production callers pass ``<data-root>/subject/cold``.  The physical
    archive is stored below the immutable subject storage key.  Direct callers
    that already pass a concrete archive directory (including older fixtures)
    keep that directory when it contains legacy data, so migration is gradual
    and never silently moves an existing object tree during a read.
    """
    if read_only and create:
        raise ValueError("read-only archive resolution cannot create directories")
    # Validate the un-resolved path first.  Resolving a symlink/junction before
    # checking it would turn an archive root that escapes the data directory
    # into an apparently trusted absolute path and bypass the provider's
    # parent-link checks.
    configured_input = Path(root).expanduser()
    _assert_archive_root_has_no_reparse_points(configured_input)
    configured = configured_input.resolve()
    # When callers pass an already-keyed ``subject/<storage_key>/cold`` path,
    # bind that directory to the requested subject as well.  Without this
    # check a caller could accidentally read/write another subject's archive
    # while all SQL predicates still use the current subject ID.
    if configured.name == "cold" and configured.parent.parent.name == "subject":
        expected_storage_key = IdentityStore(database).storage_key(subject_id)
        if configured.parent.name != expected_storage_key:
            raise IntegrityError("archive root subject binding mismatch")
    subject_base = configured
    if configured.name == "cold" and configured.parent.name == "subject":
        subject_base = configured.parent
    elif configured.name == "subject":
        subject_base = configured
    else:
        with database.connection() as connection:
            subject_count = int(
                connection.execute("SELECT COUNT(*) FROM subject_identity").fetchone()[0]
            )
        if subject_count > 1:
            raise IntegrityError(
                "arbitrary archive root is not subject-scoped in a multi-subject database"
            )
        return configured
    if configured.name == "cold" and configured.is_dir():
        try:
            has_legacy_content = next(configured.iterdir(), None) is not None
        except OSError as error:
            raise IntegrityError("legacy archive root cannot be inspected") from error
        if has_legacy_content:
            with database.connection() as connection:
                count = int(
                    connection.execute("SELECT COUNT(*) FROM subject_identity").fetchone()[0]
                )
            if count != 1:
                raise IntegrityError("shared legacy archive root is ambiguous")
            return configured
    identities = IdentityStore(database)
    storage_key = identities.storage_key(subject_id)
    legacy_allowed = identities.legacy_storage_path_is_unambiguous(subject_id)
    keyed = SubjectStorageDirectory.locate(
        subject_base,
        storage_key,
        legacy_subject_id=subject_id,
        legacy_migration_allowed=legacy_allowed,
        create=create,
        read_only=read_only,
    )
    if keyed is not None:
        keyed_archive = keyed / "cold"
        if keyed_archive.exists() or create:
            if create:
                keyed_archive.mkdir(parents=True, exist_ok=True)
            return keyed_archive
    # Legacy direct roots remain readable until a successful write migrates
    # them.  This branch is deliberately after keyed lookup.
    if configured.exists() or not create:
        return configured
    configured.mkdir(parents=True, exist_ok=True)
    return configured


def _assert_archive_root_has_no_reparse_points(path: Path) -> None:
    """Reject symlink/junction components before canonicalizing an archive root."""
    try:
        absolute = path.absolute()
    except OSError as error:
        raise IntegrityError("archive root cannot be resolved") from error
    current = Path(absolute.anchor) if absolute.anchor else Path()
    for part in absolute.parts[1:] if absolute.anchor else absolute.parts:
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            # Missing leaf/ancestors are safe to create below the validated
            # existing boundary; later provider writes re-check each parent.
            break
        except OSError as error:
            raise IntegrityError("archive root cannot be inspected") from error
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(metadata.st_mode) or bool(
            getattr(metadata, "st_file_attributes", 0) & reparse_flag
        ):
            raise IntegrityError("archive root cannot contain a symbolic link or reparse point")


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


class ArchiveRecovery:
    """Restore a verified object atomically into an explicitly bounded root."""

    @staticmethod
    def restore(
        provider: ArchiveProvider,
        object_key: str,
        target_root: Path | str,
        relative_path: str,
        *,
        expected_hash: str,
    ) -> Path:
        root = Path(target_root).expanduser().resolve()
        target = (root / relative_path).resolve()
        if target == root or root not in target.parents:
            raise ValueError("archive restore path escapes target root")
        payload = provider.get(object_key)
        if hashlib.sha256(payload).hexdigest() != expected_hash:
            raise OSError("restored archive checksum mismatch")
        current = target.parent
        while current != root:
            if current.is_symlink():
                raise ValueError("archive restore path contains a symbolic link")
            current = current.parent
        if target.is_symlink():
            raise ValueError("archive restore target cannot be a symbolic link")
        target.parent.mkdir(parents=True, exist_ok=True)
        current = target.parent
        while current != root:
            if current.is_symlink():
                raise ValueError("archive restore path contains a symbolic link")
            current = current.parent
        if target.is_symlink():
            raise ValueError("archive restore target cannot be a symbolic link")
        temporary = target.with_name(f".{new_id('arestore')}.tmp")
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
                        raise OSError("archive restore write made no progress")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, target)
            LocalArchiveProvider._fsync_parent_directory(target.parent)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return target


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
            expected_ciphertext_hash = str(row["ciphertext_hash"])
            try:
                local_stored = local_provider.get_stored(
                    object_key, max_bytes=int(row["byte_size"])
                )
            except FileNotFoundError as error:
                self.replicas.transition(
                    str(pending["replica_id"]),
                    "missing",
                    reason="local archive disappeared before garbage collection",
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
        assert self.local_archive_root is not None
        assert self.keyring is not None
        table = (
            "event_payload_segments"
            if object_key.startswith("events/")
            else "observation_content_segments"
        )
        with self.database.connection() as connection:
            row = connection.execute(
                f"SELECT compressed_hash, encryption_key_id, encryption_key_fingerprint "
                f"FROM {table} WHERE subject_id = ? AND object_key = ?",
                (self.subject_id, object_key),
            ).fetchone()
        if row is None:
            raise IntegrityError("archive segment metadata is missing")
        provider = self.keyring.provider(
            self.local_archive_root,
            key_id=row["encryption_key_id"],
            fingerprint=row["encryption_key_fingerprint"],
            create_root=False,
        )
        return provider, str(row["compressed_hash"])


@dataclass(frozen=True)
class StorageQuota:
    subject_bytes: int = 2_000_000_000
    training_bytes: int = 5_000_000_000
    workspace_bytes: int = 20_000_000_000
    warning_ratio: float = 0.8

    def __post_init__(self) -> None:
        if min(self.subject_bytes, self.training_bytes, self.workspace_bytes) < 1:
            raise ValueError("storage quotas must be positive")
        if not 0 < self.warning_ratio < 1:
            raise ValueError("warning ratio must be between zero and one")


@dataclass(frozen=True)
class StorageUsage:
    subject_bytes: int
    training_bytes: int
    workspace_bytes: int
    free_bytes: int

    def over_quota(self, quota: StorageQuota) -> tuple[str, ...]:
        over: list[str] = []
        if self.subject_bytes > quota.subject_bytes:
            over.append("subject")
        if self.training_bytes > quota.training_bytes:
            over.append("training")
        if self.workspace_bytes > quota.workspace_bytes:
            over.append("workspace")
        return tuple(over)

    def warnings(self, quota: StorageQuota) -> tuple[str, ...]:
        warnings: list[str] = []
        for name, value, limit in (
            ("subject", self.subject_bytes, quota.subject_bytes),
            ("training", self.training_bytes, quota.training_bytes),
            ("workspace", self.workspace_bytes, quota.workspace_bytes),
        ):
            if value >= limit * quota.warning_ratio:
                warnings.append(name)
        return tuple(warnings)


class StorageUsageScanner:
    def __init__(self, root: Path | str):
        self.root = Path(root).expanduser().resolve()

    def scan(self) -> StorageUsage:
        database_paths = (
            self.root / "noyra.sqlite3",
            self.root / "noyra.sqlite3-wal",
            self.root / "noyra.sqlite3-shm",
        )
        database_bytes = sum(self._file_size(path) for path in database_paths)
        # Long-running exports use same-volume SQLite backup images.  Include
        # both active and abandoned images in quota accounting so a crash
        # cannot hide full-database copies from storage pressure handling.
        database_bytes += sum(
            self._file_size(path) for path in self.root.glob(".noyra.sqlite3.snapshot_*.sqlite*")
        )
        return StorageUsage(
            subject_bytes=(
                self._size(self.root / "subject")
                + self._size(self.root / "exports")
                + self._size(self.root / "secrets")
                + database_bytes
            ),
            training_bytes=self._size(self.root / "training_raw"),
            workspace_bytes=self._size(self.root / "workspace"),
            free_bytes=shutil.disk_usage(self.root).free,
        )

    @staticmethod
    def _file_size(path: Path) -> int:
        try:
            if path.is_symlink() or not path.is_file():
                return 0
            return path.stat().st_size
        except OSError:
            return 0

    @staticmethod
    def _size(path: Path) -> int:
        if not path.exists():
            return 0
        try:
            if path.is_symlink():
                return 0
            if path.is_file():
                return path.stat().st_size
        except OSError:
            return 0
        total = 0
        try:
            entries = path.rglob("*")
            for item in entries:
                try:
                    if item.is_symlink() or not item.is_file():
                        continue
                    total += item.stat().st_size
                except OSError:
                    continue
        except OSError:
            return total
        return total


# Re-export after archive contracts and replica state are defined to avoid an import cycle.
from .archive_replica_resolver import ArchiveReplicaResolver as ArchiveReplicaResolver  # noqa: E402
from .archive_transfer_queue import ArchiveTransferQueue as ArchiveTransferQueue  # noqa: E402
