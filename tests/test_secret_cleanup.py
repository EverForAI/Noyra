from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, cast

import pytest

from noyra.core import Database, IdentityStore, SecretCleanupQueue
from noyra.core.secret_cleanup import _RESOURCE_SPECS
from noyra.core.types import content_hash


def test_secret_resource_spec_registry_is_immutable_and_rejects_unknown_selectors() -> None:
    with pytest.raises(TypeError):
        cast(Any, _RESOURCE_SPECS)["transport"] = (
            "transport'legacy",
            "transport_id",
            "secret_reference",
            "revoked",
        )

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = Database(root / "noyra.sqlite3")
        subject_id = "Noyra-secret-selector"
        IdentityStore(database).ensure(subject_id, content_hash(subject_id))
        queue = SecretCleanupQueue(database)
        for operation in (queue.repair, queue.reconcile):
            with pytest.raises(ValueError, match="unknown secret resource type"):
                operation(subject_id, "transport'legacy", root)


def test_secret_cleanup_queue_retries_revoked_reference_without_secret_content() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = Database(root / "noyra.sqlite3")
        subject_id = "Noyra-secret-cleanup"
        IdentityStore(database).ensure(subject_id, content_hash({"seed": "cleanup"}))
        secret_dir = root / "secrets"
        secret_dir.mkdir()
        reference = "revoked.key"
        (secret_dir / reference).write_text("secret-value", encoding="utf-8")
        queue = SecretCleanupQueue(database)
        queue.enqueue(
            subject_id,
            "search",
            "resource-1",
            reference,
            OSError("temporary delete failure"),
        )
        assert queue.pending(subject_id) == 1
        assert queue.repair(subject_id, "search", secret_dir) == 1
        assert not (secret_dir / reference).exists()
        assert queue.pending(subject_id) == 0
