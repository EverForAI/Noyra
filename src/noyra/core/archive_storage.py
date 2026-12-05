"""Encrypted local archive storage and its versioned keyring."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .at_rest import AtRestError, validate_keyring_path
from .database import Database
from .errors import (
    ArchiveAuthenticationError,
    ArchiveKeyUnavailableError,
    IntegrityError,
    PayloadLimitError,
)
from .identity import validate_subject_id
from .types import canonical_json, content_hash, new_id, strict_int, strict_json_loads, utc_now

ARCHIVE_KEYRING_FORMAT = "noyra-archive-keyring/v1"
MAX_ARCHIVE_KEYRING_BYTES = 1_000_000
MAX_ARCHIVE_KEYS = 64
_ARCHIVE_KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


@dataclass(frozen=True)
class ArchiveKeyMaterial:
    key_id: str
    key: bytes
    fingerprint: str
    status: str


class ArchiveKeyring:
    """Versioned external archive keys; SQLite records metadata, never key bytes."""

    def __init__(
        self,
        *,
        generation: int,
        active_key_id: str,
        legacy_key_id: str | None,
        keys: tuple[ArchiveKeyMaterial, ...],
    ):
        if type(generation) is not int or generation < 1:
            raise ValueError("archive keyring generation is invalid")
        if not keys or len(keys) > MAX_ARCHIVE_KEYS:
            raise ValueError("archive keyring key count is invalid")
        for item in keys:
            self._validate_key_id(item.key_id)
            if (
                not isinstance(item.key, bytes)
                or len(item.key) != 32
                or item.status not in {"active", "retired"}
                or item.fingerprint != hashlib.sha256(item.key).hexdigest()
            ):
                raise ValueError("archive keyring key material is inconsistent")
        by_id = {item.key_id: item for item in keys}
        if len(by_id) != len(keys) or active_key_id not in by_id:
            raise ValueError("archive keyring key IDs are invalid")
        if legacy_key_id is not None and legacy_key_id not in by_id:
            raise ValueError("archive keyring legacy key is unavailable")
        if sum(item.status == "active" for item in keys) != 1:
            raise ValueError("archive keyring requires exactly one active key")
        if by_id[active_key_id].status != "active":
            raise ValueError("archive keyring active key metadata is inconsistent")
        self.generation = generation
        self.active_key_id = active_key_id
        self.legacy_key_id = legacy_key_id
        self._keys = by_id

    @classmethod
    def configured(cls) -> bool:
        return bool(
            os.getenv("NOYRA_ARCHIVE_KEYRING_PATH", "").strip()
            or os.getenv("NOYRA_ARCHIVE_ENCRYPTION_KEY", "").strip()
        )

    @classmethod
    def from_env(cls) -> ArchiveKeyring:
        keyring_path = os.getenv("NOYRA_ARCHIVE_KEYRING_PATH", "").strip()
        legacy_value = os.getenv("NOYRA_ARCHIVE_ENCRYPTION_KEY", "").strip()
        if keyring_path and legacy_value:
            raise ValueError("configure either the archive keyring or the legacy archive key")
        if keyring_path:
            return cls.from_path(keyring_path)
        if not legacy_value:
            raise ArchiveKeyUnavailableError("archive encryption keyring is unavailable")
        key = cls._decode_key(legacy_value)
        fingerprint = hashlib.sha256(key).hexdigest()
        key_id = os.getenv("NOYRA_ARCHIVE_ENCRYPTION_KEY_ID", "").strip() or fingerprint[:16]
        cls._validate_key_id(key_id)
        material = ArchiveKeyMaterial(key_id, key, fingerprint, "active")
        return cls(generation=1, active_key_id=key_id, legacy_key_id=key_id, keys=(material,))

    @classmethod
    def from_path(cls, path: Path | str) -> ArchiveKeyring:
        try:
            resolved = validate_keyring_path(path)
        except AtRestError as error:
            raise ArchiveKeyUnavailableError("archive keyring path or ACL is unsafe") from error
        with resolved.open("rb") as stream:
            raw = stream.read(MAX_ARCHIVE_KEYRING_BYTES + 1)
        if not raw or len(raw) > MAX_ARCHIVE_KEYRING_BYTES:
            raise ValueError("archive keyring file size is invalid")
        try:
            payload = strict_json_loads(raw.decode("utf-8"))
        except (UnicodeError, TypeError, ValueError) as error:
            raise ValueError("archive keyring JSON is invalid") from error
        if not isinstance(payload, dict) or set(payload) != {
            "format",
            "generation",
            "active_key_id",
            "legacy_key_id",
            "keys",
        }:
            raise ValueError("archive keyring structure is invalid")
        if payload["format"] != ARCHIVE_KEYRING_FORMAT:
            raise ValueError("archive keyring format is unsupported")
        generation = payload["generation"]
        active_key_id = payload["active_key_id"]
        legacy_key_id = payload["legacy_key_id"]
        raw_keys = payload["keys"]
        if (
            type(generation) is not int
            or not isinstance(active_key_id, str)
            or (legacy_key_id is not None and not isinstance(legacy_key_id, str))
            or not isinstance(raw_keys, list)
        ):
            raise ValueError("archive keyring fields are invalid")
        cls._validate_key_id(active_key_id)
        if legacy_key_id is not None:
            cls._validate_key_id(legacy_key_id)
        materials: list[ArchiveKeyMaterial] = []
        for raw_key in raw_keys:
            if not isinstance(raw_key, dict) or set(raw_key) != {"key_id", "status", "key_b64"}:
                raise ValueError("archive keyring key entry is invalid")
            key_id = raw_key["key_id"]
            status = raw_key["status"]
            encoded = raw_key["key_b64"]
            if not isinstance(key_id, str) or status not in {"active", "retired"}:
                raise ValueError("archive keyring key metadata is invalid")
            if not isinstance(encoded, str):
                raise ValueError("archive keyring key material is invalid")
            cls._validate_key_id(key_id)
            key = cls._decode_key(encoded)
            materials.append(
                ArchiveKeyMaterial(key_id, key, hashlib.sha256(key).hexdigest(), status)
            )
        return cls(
            generation=generation,
            active_key_id=active_key_id,
            legacy_key_id=legacy_key_id,
            keys=tuple(materials),
        )

    @property
    def active(self) -> ArchiveKeyMaterial:
        return self._keys[self.active_key_id]

    def material_for_key_id(self, key_id: object) -> ArchiveKeyMaterial:
        if not isinstance(key_id, str):
            raise ArchiveKeyUnavailableError("archive encryption key ID is unavailable")
        material = self._keys.get(key_id)
        if material is None:
            raise ArchiveKeyUnavailableError(f"archive encryption key is unavailable: {key_id}")
        return material

    def resolve(self, key_id: object, fingerprint: object) -> ArchiveKeyMaterial:
        if key_id is None and fingerprint is None:
            if self.legacy_key_id is None:
                raise ArchiveKeyUnavailableError("legacy archive encryption key is unavailable")
            return self._keys[self.legacy_key_id]
        if key_id is None or fingerprint is None:
            raise IntegrityError("archive encryption key metadata is incomplete")
        if not isinstance(key_id, str) or not isinstance(fingerprint, str):
            raise IntegrityError("archive encryption key metadata is invalid")
        material = self._keys.get(key_id)
        if material is None or material.fingerprint != fingerprint:
            raise ArchiveKeyUnavailableError(f"archive encryption key is unavailable: {key_id}")
        return material

    def provider(
        self,
        root: Path | str,
        *,
        key_id: object,
        fingerprint: object,
        create_root: bool,
    ) -> LocalArchiveProvider:
        material = self.resolve(key_id, fingerprint)
        return LocalArchiveProvider(
            root,
            encryption_key=material.key,
            key_id=material.key_id,
            create_root=create_root,
        )

    def metadata(self) -> tuple[dict[str, str], ...]:
        return tuple(
            {
                "key_id": item.key_id,
                "fingerprint": item.fingerprint,
                "status": item.status,
            }
            for item in sorted(self._keys.values(), key=lambda value: value.key_id)
        )

    def record_revision(self, database: Database, subject_id: str) -> bool:
        validate_subject_id(subject_id)
        metadata = self.metadata()
        metadata_json = canonical_json(list(metadata))
        metadata_hash = content_hash(list(metadata))
        with database.transaction() as connection:
            if self._validate_revision_connection(
                connection,
                subject_id,
                metadata=metadata,
                metadata_hash=metadata_hash,
            ):
                return False
            connection.execute(
                "INSERT INTO archive_keyring_revisions(revision_id, subject_id, generation, "
                "format, active_key_id, legacy_key_id, key_metadata_json, metadata_hash, "
                "state_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_id("archive-keyring-rev"),
                    subject_id,
                    self.generation,
                    ARCHIVE_KEYRING_FORMAT,
                    self.active_key_id,
                    self.legacy_key_id,
                    metadata_json,
                    metadata_hash,
                    content_hash(self._revision_state(metadata)),
                    utc_now(),
                ),
            )
        return True

    def validate_revision(
        self,
        database: Database,
        subject_id: str,
        *,
        connection: Any | None = None,
    ) -> None:
        """Reject rollback or key-ID reuse without mutating a read path."""
        validate_subject_id(subject_id)
        metadata = self.metadata()
        if connection is not None:
            self._validate_revision_connection(
                connection,
                subject_id,
                metadata=metadata,
                metadata_hash=content_hash(list(metadata)),
            )
            return
        with database.connection() as connection:
            self._validate_revision_connection(
                connection,
                subject_id,
                metadata=metadata,
                metadata_hash=content_hash(list(metadata)),
            )

    def _validate_revision_connection(
        self,
        connection: Any,
        subject_id: str,
        *,
        metadata: tuple[dict[str, str], ...],
        metadata_hash: str,
    ) -> bool:
        validate_subject_id(subject_id)
        revisions = connection.execute(
            "SELECT * FROM archive_keyring_revisions ORDER BY generation, subject_id"
        )
        historical: dict[str, str] = {}
        generation_states: dict[int, tuple[str, str, str | None]] = {}
        latest_global: tuple[int, Any] | None = None
        latest_subject: tuple[int, Any] | None = None
        for row in revisions:
            generation, entries = self._validated_revision(row)
            state = (
                str(row["metadata_hash"]),
                str(row["active_key_id"]),
                None if row["legacy_key_id"] is None else str(row["legacy_key_id"]),
            )
            previous_state = generation_states.setdefault(generation, state)
            if previous_state != state:
                raise IntegrityError("archive keyring generation has conflicting global metadata")
            latest_global = (generation, row)
            if row["subject_id"] == subject_id:
                latest_subject = (generation, row)
            for entry in entries:
                key_id = entry["key_id"]
                fingerprint = entry["fingerprint"]
                recorded_fingerprint = historical.setdefault(key_id, fingerprint)
                if recorded_fingerprint != fingerprint:
                    raise IntegrityError("archive key ID has conflicting historical fingerprints")

        generations = sorted(generation_states)
        if any(current != previous + 1 for previous, current in pairwise(generations)):
            raise IntegrityError("archive keyring global generation history has a gap")

        current_state = (metadata_hash, self.active_key_id, self.legacy_key_id)
        recorded_generation_state = generation_states.get(self.generation)
        if recorded_generation_state is not None and recorded_generation_state != current_state:
            raise ArchiveKeyUnavailableError(
                "archive keyring generation identifies different global key metadata"
            )
        if latest_global is not None and latest_global[0] > self.generation:
            raise ArchiveKeyUnavailableError("archive keyring generation rolled back")
        if (
            latest_global is not None
            and self.generation > latest_global[0]
            and self.generation != latest_global[0] + 1
        ):
            raise ArchiveKeyUnavailableError("archive keyring global generation is not sequential")

        identical_revision = False
        if latest_subject is not None:
            latest_generation, _latest = latest_subject
            if latest_generation == self.generation:
                identical_revision = True
            elif latest_generation > self.generation:
                raise ArchiveKeyUnavailableError("archive keyring generation rolled back")

        for entry in metadata:
            existing_fingerprint = historical.get(entry["key_id"])
            if existing_fingerprint is not None and existing_fingerprint != entry["fingerprint"]:
                raise ArchiveKeyUnavailableError("archive key ID cannot be reused")

        bindings = dict(historical)
        for entry in metadata:
            bindings.setdefault(entry["key_id"], entry["fingerprint"])

        reference_sql = (
            "SELECT encryption_key_id, encryption_key_fingerprint FROM event_payload_segments "
            "UNION SELECT encryption_key_id, encryption_key_fingerprint "
            "FROM observation_content_segments"
        )
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_export_publications'"
        ).fetchone():
            reference_sql += (
                " UNION SELECT encryption_key_id,encryption_key_fingerprint "
                "FROM workflow_export_publications"
            )
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='workflow_increment_publications'"
        ).fetchone():
            reference_sql += (
                " UNION SELECT encryption_key_id,encryption_key_fingerprint "
                "FROM workflow_increment_publications"
            )
        referenced = connection.execute(reference_sql)
        for row in referenced:
            if row["encryption_key_id"] is None and row["encryption_key_fingerprint"] is None:
                if self.legacy_key_id is None:
                    raise ArchiveKeyUnavailableError("legacy archive segments require a legacy key")
                if (
                    latest_global is not None
                    and latest_global[1]["legacy_key_id"] is not None
                    and latest_global[1]["legacy_key_id"] != self.legacy_key_id
                ):
                    raise ArchiveKeyUnavailableError(
                        "legacy archive key cannot change while legacy segments remain"
                    )
                continue
            key_id = row["encryption_key_id"]
            fingerprint = row["encryption_key_fingerprint"]
            if key_id is None or fingerprint is None:
                raise IntegrityError("archive encryption key metadata is incomplete")
            if not isinstance(key_id, str) or not isinstance(fingerprint, str):
                raise IntegrityError("archive encryption key metadata is invalid")
            referenced_fingerprint = bindings.get(key_id)
            if referenced_fingerprint is None:
                raise IntegrityError("archive segment references an unrecorded key ID")
            if referenced_fingerprint != fingerprint:
                raise IntegrityError("archive segment key fingerprint conflicts with key history")
            self.resolve(key_id, fingerprint)
        return identical_revision

    @classmethod
    def _validated_revision(cls, row: Any) -> tuple[int, tuple[dict[str, str], ...]]:
        """Authenticate one append-only keyring metadata snapshot."""
        try:
            generation = strict_int(row["generation"])
            entries = strict_json_loads(row["key_metadata_json"])
        except (KeyError, OverflowError, TypeError, ValueError) as error:
            raise IntegrityError("archive keyring revision metadata is invalid") from error
        if generation < 1 or row["format"] != ARCHIVE_KEYRING_FORMAT:
            raise IntegrityError("archive keyring revision metadata is invalid")
        if not isinstance(entries, list) or not entries:
            raise IntegrityError("archive keyring revision metadata is invalid")
        metadata: list[dict[str, str]] = []
        key_ids: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"key_id", "fingerprint", "status"}:
                raise IntegrityError("archive keyring revision metadata is invalid")
            key_id = entry["key_id"]
            fingerprint = entry["fingerprint"]
            status = entry["status"]
            if (
                not isinstance(key_id, str)
                or not isinstance(fingerprint, str)
                or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
                or status not in {"active", "retired"}
                or key_id in key_ids
            ):
                raise IntegrityError("archive keyring revision metadata is invalid")
            try:
                cls._validate_key_id(key_id)
            except ValueError as error:
                raise IntegrityError("archive keyring revision metadata is invalid") from error
            key_ids.add(key_id)
            metadata.append({"key_id": key_id, "fingerprint": fingerprint, "status": status})
        if metadata != sorted(metadata, key=lambda entry: entry["key_id"]):
            raise IntegrityError("archive keyring revision metadata is invalid")
        active_key_id = row["active_key_id"]
        legacy_key_id = row["legacy_key_id"]
        active = [entry["key_id"] for entry in metadata if entry["status"] == "active"]
        if (
            not isinstance(active_key_id, str)
            or active != [active_key_id]
            or (
                legacy_key_id is not None
                and (not isinstance(legacy_key_id, str) or legacy_key_id not in key_ids)
            )
        ):
            raise IntegrityError("archive keyring revision metadata is invalid")
        metadata_tuple = tuple(metadata)
        expected_metadata_hash = content_hash(list(metadata_tuple))
        expected_state_hash = content_hash(
            {
                "generation": generation,
                "format": ARCHIVE_KEYRING_FORMAT,
                "active_key_id": active_key_id,
                "legacy_key_id": legacy_key_id,
                "key_metadata": list(metadata_tuple),
            }
        )
        if (
            row["metadata_hash"] != expected_metadata_hash
            or row["state_hash"] != expected_state_hash
        ):
            raise IntegrityError("archive keyring revision hash is invalid")
        return generation, metadata_tuple

    def _revision_state(self, metadata: tuple[dict[str, str], ...]) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "format": ARCHIVE_KEYRING_FORMAT,
            "active_key_id": self.active_key_id,
            "legacy_key_id": self.legacy_key_id,
            "key_metadata": list(metadata),
        }

    @staticmethod
    def _validate_key_id(key_id: str) -> None:
        if _ARCHIVE_KEY_ID.fullmatch(key_id) is None:
            raise ValueError("archive key ID is invalid")

    @staticmethod
    def _decode_key(value: str) -> bytes:
        try:
            key = base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)
        except (UnicodeError, ValueError) as error:
            raise ValueError("archive encryption key is invalid") from error
        if len(key) != 32 or base64.urlsafe_b64encode(key).decode("ascii") != value:
            raise ValueError("archive encryption key must be canonical base64url AES-256 material")
        return key


class LocalArchiveProvider:
    name = "local"

    def __init__(
        self,
        root: Path | str,
        *,
        encryption_key: bytes | None = None,
        key_id: str | None = None,
        allow_unencrypted: bool = False,
        create_root: bool = True,
    ):
        self.root = Path(root).expanduser().resolve()
        if create_root:
            self.root.mkdir(parents=True, exist_ok=True)
        configured = os.getenv("NOYRA_ARCHIVE_ENCRYPTION_KEY", "").strip()
        if encryption_key is None and configured:
            try:
                encryption_key = base64.urlsafe_b64decode(configured)
            except ValueError as error:
                raise ValueError("archive encryption key is invalid") from error
        if encryption_key is None and not allow_unencrypted:
            raise ValueError("local archives require an external AES-256 encryption key")
        if encryption_key is not None and len(encryption_key) != 32:
            raise ValueError("archive encryption key must contain 32 bytes")
        self._encryption_key = encryption_key
        self.key_fingerprint = (
            hashlib.sha256(encryption_key).hexdigest() if encryption_key is not None else None
        )
        configured_key_id = os.getenv("NOYRA_ARCHIVE_ENCRYPTION_KEY_ID", "").strip()
        self.key_id = (
            key_id
            or configured_key_id
            or (self.key_fingerprint[:16] if self.key_fingerprint is not None else None)
        )
        if self.key_id is not None:
            ArchiveKeyring._validate_key_id(self.key_id)

    def _path(self, object_key: str) -> Path:
        if not object_key.strip() or "\\" in object_key:
            raise ValueError("archive object key must be a nonblank POSIX path")
        relative = PurePosixPath(object_key)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or any(":" in part for part in relative.parts)
        ):
            raise ValueError("archive object key escapes provider root")
        target = self.root.joinpath(*relative.parts)
        if target == self.root:
            raise ValueError("archive object key must identify a file")
        return target

    def put(self, object_key: str, payload: bytes) -> str:
        stored = self._encrypt(object_key, payload)
        self.put_stored(object_key, stored)
        return hashlib.sha256(payload).hexdigest()

    def put_stored(self, object_key: str, payload: bytes) -> str:
        target = self._path(object_key)
        self._assert_no_symlink_parents(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        self._assert_no_symlink_parents(target)
        temporary = target.with_name(f".{new_id('awrite')}.tmp")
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
                        raise OSError("archive write made no progress")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(temporary, target)
            self._fsync_parent_directory(target.parent)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _fsync_parent_directory(path: Path) -> None:
        if os.name == "nt":
            return
        flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
        descriptor = os.open(path, flags)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def get(self, object_key: str, *, max_bytes: int | None = None) -> bytes:
        payload = self.get_stored(object_key, max_bytes=self._stored_limit(max_bytes))
        return self._decrypt(object_key, payload)

    def get_stored(self, object_key: str, *, max_bytes: int | None = None) -> bytes:
        path = self._path(object_key)
        self._assert_no_symlink_parents(path)
        if max_bytes is not None:
            if max_bytes < 1:
                raise ValueError("archive read limit must be positive")
            with path.open("rb") as stream:
                payload = stream.read(max_bytes + 1)
            if len(payload) > max_bytes:
                raise PayloadLimitError("archive object exceeds the configured read limit")
        else:
            payload = path.read_bytes()
        return payload

    def decrypt_stored(self, object_key: str, payload: bytes) -> bytes:
        return self._decrypt(object_key, payload)

    def stored_metadata(
        self,
        object_key: str,
        *,
        max_bytes: int | None = None,
    ) -> tuple[int, str]:
        """Hash stored bytes without materializing the entire archive object."""
        path = self._path(object_key)
        self._assert_no_symlink_parents(path)
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("archive metadata read limit must be positive")
        expected_size = path.stat().st_size
        if max_bytes is not None and expected_size > max_bytes:
            raise PayloadLimitError("archive object exceeds the configured read limit")
        digest = hashlib.sha256()
        byte_size = 0
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                byte_size += len(chunk)
                if max_bytes is not None and byte_size > max_bytes:
                    raise PayloadLimitError("archive object exceeds the configured read limit")
                digest.update(chunk)
        if byte_size != expected_size:
            raise IntegrityError("archive object size changed during metadata read")
        return byte_size, digest.hexdigest()

    def delete(self, object_key: str) -> None:
        path = self._path(object_key)
        self._assert_no_symlink_parents(path)
        path.unlink(missing_ok=True)

    def exists(self, object_key: str) -> bool:
        path = self._path(object_key)
        self._assert_no_symlink_parents(path)
        return path.is_file()

    def _stored_limit(self, plaintext_limit: int | None) -> int | None:
        if plaintext_limit is None:
            return None
        return plaintext_limit + (37 if self._encryption_key is not None else 0)

    def _encrypt(self, object_key: str, payload: bytes) -> bytes:
        if self._encryption_key is None:
            return payload
        nonce = os.urandom(12)
        ciphertext = AESGCM(self._encryption_key).encrypt(
            nonce, payload, object_key.encode("utf-8")
        )
        return b"NOYRAENC1" + nonce + ciphertext

    def _decrypt(self, object_key: str, payload: bytes) -> bytes:
        if self._encryption_key is None:
            return payload
        if not payload.startswith(b"NOYRAENC1") or len(payload) < 22:
            raise ArchiveAuthenticationError("local archive is not encrypted")
        nonce = payload[9:21]
        try:
            return AESGCM(self._encryption_key).decrypt(
                nonce, payload[21:], object_key.encode("utf-8")
            )
        except Exception as error:
            raise ArchiveAuthenticationError("local archive authentication failed") from error

    def _assert_no_symlink_parents(self, target: Path) -> None:
        current = target.parent
        while current != self.root:
            if current.is_symlink():
                raise ValueError("archive path contains a symbolic link")
            current = current.parent
        if target.is_symlink():
            raise ValueError("archive target cannot be a symbolic link")
