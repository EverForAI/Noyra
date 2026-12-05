from __future__ import annotations

import base64
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from typing import Self
from unittest.mock import patch

from noyra.core import (
    ArchiveRecovery,
    ArchiveReplicaResolver,
    ArchiveTransferQueue,
    CloudArchiveCoordinator,
    Database,
    EventStore,
    IdentityStore,
    StorageLayout,
    StorageLifecycleManager,
    StorageQuota,
)
from noyra.core.archive import (
    ArchiveProvider,
    ArchiveReplicaLedger,
    ArchiveStagingLedger,
    S3ArchiveProvider,
    archive_object_kind,
    archive_provider_id,
    get_archive_payload,
)


class FakeS3:
    def __init__(self: Self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, dict[str, str]]] = {}

    def put_object(self: Self, **kwargs: object) -> None:
        self.objects[(str(kwargs["Bucket"]), str(kwargs["Key"]))] = (
            kwargs["Body"] if isinstance(kwargs["Body"], bytes) else b"",
            kwargs["Metadata"] if isinstance(kwargs["Metadata"], dict) else {},
        )

    def get_object(self: Self, **kwargs: object) -> dict[str, object]:
        payload, metadata = self.objects[(str(kwargs["Bucket"]), str(kwargs["Key"]))]
        return {"Body": io.BytesIO(payload), "Metadata": metadata}

    def head_object(self: Self, **kwargs: object) -> dict[str, object]:
        self.objects[(str(kwargs["Bucket"]), str(kwargs["Key"]))]
        return {}


class MemoryArchiveProvider:
    name = "memory"

    def __init__(self: Self) -> None:
        self.objects: dict[str, bytes] = {}

    def put(self: Self, object_key: str, payload: bytes) -> str:
        self.objects[object_key] = payload
        return hashlib.sha256(payload).hexdigest()

    def get(self: Self, object_key: str, *, max_bytes: int | None = None) -> bytes:
        del max_bytes
        return self.objects[object_key]

    def exists(self: Self, object_key: str) -> bool:
        return object_key in self.objects


class S3ArchiveProviderTestCase(unittest.TestCase):
    def test_archive_facades_preserve_class_identity(self: Self) -> None:
        from noyra.core.archive_coordinator import (
            CloudArchiveCoordinator as ExtractedCoordinator,
        )
        from noyra.core.archive_provider import (
            ArchiveProvider as ExtractedProvider,
        )
        from noyra.core.archive_provider import (
            S3ArchiveProvider as ExtractedS3Provider,
        )
        from noyra.core.archive_provider import (
            archive_provider_id as extracted_provider_id,
        )
        from noyra.core.archive_provider import (
            get_archive_payload as extracted_get_payload,
        )
        from noyra.core.archive_replica_ledger import (
            ArchiveReplicaLedger as ExtractedReplicaLedger,
        )
        from noyra.core.archive_replica_ledger import (
            archive_object_kind as extracted_object_kind,
        )
        from noyra.core.archive_replica_resolver import ArchiveReplicaResolver as ExtractedResolver
        from noyra.core.archive_staging import ArchiveStagingLedger as ExtractedStagingLedger
        from noyra.core.archive_transfer_queue import ArchiveTransferQueue as ExtractedQueue

        self.assertIs(ArchiveTransferQueue, ExtractedQueue)
        self.assertIs(CloudArchiveCoordinator, ExtractedCoordinator)
        self.assertIs(ArchiveReplicaResolver, ExtractedResolver)
        self.assertIs(ArchiveStagingLedger, ExtractedStagingLedger)
        self.assertIs(ArchiveReplicaLedger, ExtractedReplicaLedger)
        self.assertIs(archive_object_kind, extracted_object_kind)
        self.assertIs(ArchiveProvider, ExtractedProvider)
        self.assertIs(S3ArchiveProvider, ExtractedS3Provider)
        self.assertIs(archive_provider_id, extracted_provider_id)
        self.assertIs(get_archive_payload, extracted_get_payload)

    def test_put_get_exists_and_prefix_boundary(self: Self) -> None:
        provider = S3ArchiveProvider(FakeS3(), bucket="noyra", prefix="subject-a")
        digest = provider.put("cold/state.bin", b"state")
        self.assertEqual(len(digest), 64)
        self.assertTrue(provider.exists("cold/state.bin"))
        self.assertEqual(provider.get("cold/state.bin"), b"state")
        with self.assertRaises(ValueError):
            provider.put("../escape", b"bad")

    def test_queue_retries_and_uploads_checksum_verified_payload(self: Self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Path(directory) / "noyra.sqlite3")
            from noyra.core import IdentityStore

            IdentityStore(database).ensure("Noyra-archive-test", "a" * 64)
            queue = ArchiveTransferQueue(database, "Noyra-archive-test", directory)
            queue.enqueue("cold/state.bin", b"state")
            provider = S3ArchiveProvider(FakeS3(), bucket="noyra")
            self.assertEqual(queue.drain(provider), {"uploaded": 1, "failed": 0, "dead": 0})

    def test_restore_is_checksum_verified_and_confined(self: Self) -> None:
        client = FakeS3()
        provider = S3ArchiveProvider(client, bucket="noyra")
        digest = provider.put("cold/state.bin", b"state")
        with tempfile.TemporaryDirectory() as directory:
            restored = ArchiveRecovery.restore(
                provider,
                "cold/state.bin",
                directory,
                "restored/state.bin",
                expected_hash=digest,
            )
            self.assertEqual(restored.read_bytes(), b"state")
            with self.assertRaises(ValueError):
                ArchiveRecovery.restore(
                    provider, "cold/state.bin", directory, "../escape", expected_hash=digest
                )

    def test_cloud_coordinator_queues_encrypted_event_segments(self: Self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = StorageLayout.create(root)
            database = Database(root / "noyra.sqlite3")
            subject_id = "Noyra-cloud-event-test"
            IdentityStore(database).ensure(subject_id, "b" * 64)
            old = EventStore(database).append(
                subject_id,
                "old_experience",
                "test",
                {"secret": "payload"},
                occurred_at="2020-01-01T00:00:00+00:00",
            )
            key = base64.urlsafe_b64encode(b"k" * 32).decode()
            with patch.dict(os.environ, {"NOYRA_ARCHIVE_ENCRYPTION_KEY": key}):
                StorageLifecycleManager(
                    database,
                    subject_id,
                    layout,
                    StorageQuota(),
                    event_payload_retention_days=30,
                    minimum_free_bytes=10_000_000,
                ).maintain()
                provider = MemoryArchiveProvider()
                coordinator = CloudArchiveCoordinator(
                    database,
                    subject_id,
                    layout.training_raw,
                    provider,
                    local_archive_root=layout.subject / "cold",
                )
                result = coordinator.tick()
            self.assertEqual(result["uploaded"], 1)
            self.assertEqual(len(provider.objects), 1)
            self.assertNotIn(b'"secret"', next(iter(provider.objects.values())))
            with database.connection() as connection:
                status = connection.execute(
                    "SELECT status FROM storage_archives WHERE subject_id = ? "
                    "AND object_key LIKE 'events/%'",
                    (subject_id,),
                ).fetchone()[0]
            self.assertEqual(status, "verified")
            self.assertIsNotNone(old.event_id)


if __name__ == "__main__":
    unittest.main()
