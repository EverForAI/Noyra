from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from .archive import (
    ARCHIVE_KEYRING_FORMAT,
    MAX_ARCHIVE_KEYS,
    ArchiveKeyring,
    ArchiveReplicaLedger,
)
from .errors import IntegrityError
from .integrity_provenance import (
    _provenance_hash,
    _provenance_text,
    _provenance_time,
)
from .storage import storage_usage_sample_state_hash
from .types import canonical_json, content_hash, strict_json_loads

if TYPE_CHECKING:
    from .integrity import IntegrityCheckOutcome, IntegrityContext


def _durable_int(value: object, message: str) -> int:
    # Resolve through the compatibility facade at call time to preserve its
    # existing validation contract and any instrumentation installed there.
    from .integrity import _durable_int as durable_int

    return durable_int(value, message)


def _budget_exceeded(reason_code: str) -> BaseException:
    # The runner catches this exact sentinel type; resolve it lazily to avoid
    # importing the composition module while it imports this checker module.
    from .integrity import _IntegrityBudgetExceeded

    return _IntegrityBudgetExceeded(reason_code)


def _required_row(cursor: Any) -> Any:
    from .integrity import _required_row as required_row

    return required_row(cursor)


def _archive_optional_time(value: object, context: str) -> str | None:
    if value is None:
        return None
    return _provenance_time(value, context)


def _archive_budget_checkpoint(context: IntegrityContext) -> None:
    context.checkpoint()
    if context.budget.rows > context.limits.max_rows_per_check:
        raise _budget_exceeded("row_limit")
    if context.budget.bytes > context.limits.max_bytes_per_check:
        raise _budget_exceeded("byte_limit")


def _archive_key_metadata(value: object) -> list[dict[str, str]]:
    if not isinstance(value, str):
        raise IntegrityError("archive keyring metadata JSON is invalid")
    try:
        parsed = strict_json_loads(value)
    except (TypeError, ValueError) as error:
        raise IntegrityError("archive keyring metadata JSON is invalid") from error
    if (
        not isinstance(parsed, list)
        or not parsed
        or len(parsed) > MAX_ARCHIVE_KEYS
        or canonical_json(parsed) != value
    ):
        raise IntegrityError("archive keyring metadata JSON is invalid")

    metadata: list[dict[str, str]] = []
    key_ids: set[str] = set()
    active_count = 0
    for entry in parsed:
        if not isinstance(entry, dict) or set(entry) != {"key_id", "fingerprint", "status"}:
            raise IntegrityError("archive keyring metadata entry is invalid")
        key_id = entry["key_id"]
        fingerprint = entry["fingerprint"]
        status = entry["status"]
        if not isinstance(key_id, str) or not key_id.strip() or key_id in key_ids:
            raise IntegrityError("archive keyring key ID is invalid")
        try:
            ArchiveKeyring._validate_key_id(key_id)
        except ValueError as error:
            raise IntegrityError("archive keyring key ID is invalid") from error
        if status not in {"active", "retired"}:
            raise IntegrityError("archive keyring key status is invalid")
        _provenance_hash(fingerprint, "archive keyring fingerprint")
        key_ids.add(key_id)
        active_count += int(status == "active")
        metadata.append({"key_id": key_id, "fingerprint": fingerprint, "status": status})
    if active_count != 1:
        raise IntegrityError("archive keyring active key count is invalid")
    if metadata != sorted(metadata, key=lambda entry: entry["key_id"]):
        raise IntegrityError("archive keyring key metadata ordering is invalid")
    return metadata


def _verify_archive_keyring_revisions(context: IntegrityContext) -> tuple[int, int]:
    """Verify the global keyring history and per-subject catch-up state.

    Keyring generations are global, while a subject may be asleep when one or
    more rotations occur.  Consequently a subject's rows are *not* required to
    start at generation one or to contain every intermediate generation.  The
    global set of generations must still be contiguous, and every subject row
    must agree with the single metadata snapshot recorded for that generation.
    """

    subject_revision_count = 0
    subject_key_count = 0
    historical_fingerprints: dict[str, str] = {}
    generation_states: dict[int, tuple[str, str, str | None]] = {}
    subject_generations: dict[str, list[int]] = {}
    subject_created_at: dict[str, datetime] = {}
    rows = context.connection.execute(
        "SELECT r.*, owner.subject_id AS owner_subject_id "
        "FROM archive_keyring_revisions r "
        "LEFT JOIN subject_identity owner ON owner.subject_id = r.subject_id "
        "ORDER BY r.generation, r.subject_id, r.revision_id"
    )
    for row in rows:
        _archive_budget_checkpoint(context)
        revision_id = _provenance_text(row["revision_id"], "archive keyring revision ID")
        subject_id = _provenance_text(row["subject_id"], "archive keyring revision subject ID")
        if row["owner_subject_id"] != subject_id:
            raise IntegrityError(f"archive keyring revision owner is invalid: {revision_id}")
        generation = _durable_int(row["generation"], "archive keyring generation is invalid")
        if generation < 1:
            raise IntegrityError("archive keyring generation is invalid")
        # Keep the integrity checker and the runtime archive reader on the same
        # authenticated revision contract.  The canonical helper additionally
        # enforces canonical JSON, the key-count bound, and exactly one active key.
        validated_generation, validated_metadata = ArchiveKeyring._validated_revision(row)
        if validated_generation != generation:
            raise IntegrityError("archive keyring generation is invalid")
        metadata = list(validated_metadata)
        canonical_metadata = _archive_key_metadata(row["key_metadata_json"])
        if canonical_metadata != metadata:
            raise IntegrityError("archive keyring metadata JSON is invalid")
        if row["format"] != ARCHIVE_KEYRING_FORMAT:
            raise IntegrityError("archive keyring revision format is invalid")
        active_key_id = _provenance_text(row["active_key_id"], "archive keyring active key ID")
        legacy_key_id = row["legacy_key_id"]
        if legacy_key_id is not None:
            legacy_key_id = _provenance_text(legacy_key_id, "archive keyring legacy key ID")
        by_id = {entry["key_id"]: entry for entry in metadata}
        if active_key_id not in by_id or by_id[active_key_id]["status"] != "active":
            raise IntegrityError("archive keyring active key metadata is inconsistent")
        if legacy_key_id is not None and legacy_key_id not in by_id:
            raise IntegrityError("archive keyring legacy key metadata is inconsistent")

        metadata_hash = _provenance_hash(row["metadata_hash"], "archive keyring metadata hash")
        if metadata_hash != content_hash(metadata):
            raise IntegrityError("archive keyring metadata hash mismatch")
        state = (metadata_hash, active_key_id, legacy_key_id)
        previous_state = generation_states.setdefault(generation, state)
        if previous_state != state:
            raise IntegrityError("archive keyring generation has conflicting global metadata")

        for entry in metadata:
            previous = historical_fingerprints.setdefault(entry["key_id"], entry["fingerprint"])
            if previous != entry["fingerprint"]:
                raise IntegrityError("archive key ID has conflicting historical fingerprints")
        expected_state_hash = content_hash(
            {
                "generation": generation,
                "format": ARCHIVE_KEYRING_FORMAT,
                "active_key_id": active_key_id,
                "legacy_key_id": legacy_key_id,
                "key_metadata": metadata,
            }
        )
        if _provenance_hash(row["state_hash"], "archive keyring state hash") != expected_state_hash:
            raise IntegrityError("archive keyring state hash mismatch")

        created_at = datetime.fromisoformat(
            _provenance_time(row["created_at"], "archive keyring revision created at")
        )
        previous_created_at = subject_created_at.get(subject_id)
        if previous_created_at is not None and created_at < previous_created_at:
            raise IntegrityError("archive keyring revision chronology is invalid")
        subject_created_at[subject_id] = created_at
        subject_generations.setdefault(subject_id, []).append(generation)
        if subject_id == context.subject_id:
            subject_revision_count += 1
            subject_key_count += len(metadata)

    generations = sorted(generation_states)
    for previous_generation, current_generation in pairwise(generations):
        if current_generation != previous_generation + 1:
            raise IntegrityError("archive keyring global generation history has a gap")
    for subject_generations_for_subject in subject_generations.values():
        for previous_generation, current_generation in pairwise(subject_generations_for_subject):
            if current_generation <= previous_generation:
                raise IntegrityError("archive keyring subject generation history is invalid")
    return subject_revision_count, subject_key_count


def _archive_replica_state_hash(row: Any) -> str:
    byte_size = _durable_int(row["byte_size"], "archive replica byte size is invalid")
    if byte_size < 1:
        raise IntegrityError("archive replica byte size is invalid")
    object_kind = row["object_kind"]
    replica_type = row["replica_type"]
    state = row["state"]
    if object_kind not in {"event_segment", "observation_segment"}:
        raise IntegrityError("archive replica object kind is invalid")
    if replica_type not in {"local", "cloud"}:
        raise IntegrityError("archive replica type is invalid")
    if state not in ArchiveReplicaLedger._TRANSITIONS:
        raise IntegrityError("archive replica state is invalid")
    return ArchiveReplicaLedger._state_hash(
        _provenance_text(row["subject_id"], "archive replica subject ID"),
        _provenance_text(row["object_key"], "archive replica object key"),
        object_kind,
        replica_type,
        _provenance_text(row["provider_id"], "archive replica provider ID"),
        _provenance_hash(row["ciphertext_hash"], "archive replica ciphertext hash"),
        byte_size,
        state,
        verified_at=_archive_optional_time(row["verified_at"], "archive replica verified at"),
        last_accessed_at=_archive_optional_time(
            row["last_accessed_at"], "archive replica last accessed at"
        ),
        removed_at=_archive_optional_time(row["removed_at"], "archive replica removed at"),
        restored_at=_archive_optional_time(row["restored_at"], "archive replica restored at"),
        last_error_code=(
            None
            if row["last_error_code"] is None
            else _provenance_text(row["last_error_code"], "archive replica error code")
        ),
    )


def _verify_archive_replicas(context: IntegrityContext) -> tuple[int, int]:
    replica_fields = (
        "subject_id",
        "object_key",
        "object_kind",
        "replica_type",
        "provider_id",
        "ciphertext_hash",
        "byte_size",
    )
    mirrored_fields = (
        *replica_fields,
        "state",
        "verified_at",
        "last_accessed_at",
        "removed_at",
        "restored_at",
        "last_error_code",
        "state_hash",
    )
    replicas: dict[str, dict[str, Any]] = {}
    rows = context.connection.execute(
        "SELECT * FROM archive_object_replicas WHERE subject_id = ? ORDER BY replica_id",
        (context.subject_id,),
    )
    for row in rows:
        _archive_budget_checkpoint(context)
        replica_id = _provenance_text(row["replica_id"], "archive replica ID")
        current_revision = _durable_int(
            row["current_revision"], "archive replica current revision is invalid"
        )
        if current_revision < 1 or replica_id in replicas:
            raise IntegrityError("archive replica current revision is invalid")
        if _provenance_hash(row["state_hash"], "archive replica state hash") != (
            _archive_replica_state_hash(row)
        ):
            raise IntegrityError("archive replica state hash mismatch")
        created_at = _provenance_time(row["created_at"], "archive replica created at")
        updated_at = _provenance_time(row["updated_at"], "archive replica updated at")
        if datetime.fromisoformat(updated_at) < datetime.fromisoformat(created_at):
            raise IntegrityError("archive replica chronology is invalid")
        for timestamp_field in (
            "verified_at",
            "last_accessed_at",
            "removed_at",
            "restored_at",
        ):
            timestamp = row[timestamp_field]
            if timestamp is not None and datetime.fromisoformat(
                str(timestamp)
            ) > datetime.fromisoformat(updated_at):
                raise IntegrityError("archive replica state chronology is invalid")
        replicas[replica_id] = {
            **{field: row[field] for field in mirrored_fields},
            "current_revision": current_revision,
            "revision_count": 0,
            "previous_state": None,
            "created_at": created_at,
            "updated_at": updated_at,
            "previous_revision_created_at": None,
        }

    revision_count = 0
    revisions = context.connection.execute(
        "SELECT * FROM archive_object_replica_revisions WHERE subject_id = ? "
        "ORDER BY replica_id, revision_number",
        (context.subject_id,),
    )
    for row in revisions:
        _archive_budget_checkpoint(context)
        _provenance_text(row["revision_id"], "archive replica revision ID")
        replica_id = _provenance_text(row["replica_id"], "archive replica revision parent ID")
        parent = replicas.get(replica_id)
        if parent is None:
            raise IntegrityError("archive replica revision parent is missing")
        revision_number = _durable_int(
            row["revision_number"], "archive replica revision number is invalid"
        )
        expected_revision = int(parent["revision_count"]) + 1
        if revision_number != expected_revision:
            raise IntegrityError("archive replica revision sequence is invalid")
        for column in replica_fields:
            if row[column] != parent[column]:
                raise IntegrityError("archive replica revision immutable metadata mismatch")
        state_hash = _provenance_hash(row["state_hash"], "archive replica revision state hash")
        if state_hash != _archive_replica_state_hash(row):
            raise IntegrityError("archive replica revision state hash mismatch")
        previous_state = parent["previous_state"]
        if (
            previous_state is not None
            and row["state"] not in ArchiveReplicaLedger._TRANSITIONS[previous_state]
        ):
            raise IntegrityError("archive replica revision transition is invalid")
        _provenance_text(row["reason"], "archive replica revision reason")
        created_at = _provenance_time(row["created_at"], "archive replica revision created at")
        previous_created_at = parent["previous_revision_created_at"]
        if previous_created_at is not None and datetime.fromisoformat(
            created_at
        ) < datetime.fromisoformat(previous_created_at):
            raise IntegrityError("archive replica revision chronology is invalid")
        if revision_number == 1 and created_at != parent["created_at"]:
            raise IntegrityError("archive replica initial revision chronology mismatch")
        parent["revision_count"] = revision_number
        parent["previous_state"] = row["state"]
        parent["previous_revision_created_at"] = created_at
        if revision_number == parent["current_revision"]:
            for column in mirrored_fields:
                if row[column] != parent[column]:
                    raise IntegrityError("archive replica current revision mirror mismatch")
            if created_at != parent["updated_at"]:
                raise IntegrityError("archive replica current revision chronology mismatch")
        revision_count += 1

    for parent in replicas.values():
        if parent["revision_count"] != parent["current_revision"]:
            raise IntegrityError("archive replica revision coverage mismatch")
    return len(replicas), revision_count


def _verify_storage_usage_samples(context: IntegrityContext) -> int:
    count = 0
    nonnegative_fields = (
        "subject_bytes",
        "effective_subject_bytes",
        "database_bytes",
        "database_reclaimable_bytes",
        "wal_bytes",
        "local_archive_bytes",
        "cloud_staging_bytes",
        "exports_bytes",
        "training_bytes",
        "workspace_bytes",
        "free_bytes",
    )
    rows = context.connection.execute(
        "SELECT * FROM storage_usage_samples WHERE subject_id = ? ORDER BY created_at, sample_id",
        (context.subject_id,),
    )
    for row in rows:
        _archive_budget_checkpoint(context)
        _provenance_text(row["sample_id"], "storage usage sample ID")
        for column in nonnegative_fields:
            if _durable_int(row[column], f"storage usage sample {column} is invalid") < 0:
                raise IntegrityError(f"storage usage sample {column} is invalid")
        for column in ("subject_quota_bytes", "minimum_free_bytes"):
            if _durable_int(row[column], f"storage usage sample {column} is invalid") < 1:
                raise IntegrityError(f"storage usage sample {column} is invalid")
        subject_bytes = _durable_int(
            row["subject_bytes"], "storage usage sample subject bytes is invalid"
        )
        database_bytes = _durable_int(
            row["database_bytes"], "storage usage sample database bytes is invalid"
        )
        reclaimable_bytes = _durable_int(
            row["database_reclaimable_bytes"],
            "storage usage sample database reclaimable bytes is invalid",
        )
        effective_subject_bytes = _durable_int(
            row["effective_subject_bytes"],
            "storage usage sample effective subject bytes is invalid",
        )
        accounted_subject_bytes = (
            database_bytes
            + _durable_int(row["wal_bytes"], "storage usage sample WAL bytes is invalid")
            + _durable_int(
                row["local_archive_bytes"],
                "storage usage sample local archive bytes is invalid",
            )
            + _durable_int(row["exports_bytes"], "storage usage sample export bytes is invalid")
        )
        if (
            reclaimable_bytes > database_bytes
            or effective_subject_bytes != max(0, subject_bytes - reclaimable_bytes)
            or accounted_subject_bytes > subject_bytes
        ):
            raise IntegrityError("storage usage sample byte accounting is invalid")
        _provenance_time(row["created_at"], "storage usage sample created at")
        if _provenance_hash(row["state_hash"], "storage usage sample state hash") != (
            storage_usage_sample_state_hash(row)
        ):
            raise IntegrityError("storage usage sample state hash mismatch")
        count += 1
    return count


_ARCHIVE_STAGING_KINDS: Mapping[str, str] = {
    "event_payload": "noyra-event-payload-segment-v1",
    "observation_content": "noyra-observation-content-segment-v1",
}


def _archive_staging_source_state(
    context: IntegrityContext,
    row: Any,
    *,
    archive_kind: str,
    manifest_id: str,
    item_count: int,
) -> tuple[list[dict[str, str]], dict[str, dict[str, str]]]:
    """Validate the immutable source selection without reading provider bytes.

    The staging manifest is the durable boundary between a provider write and
    the short SQLite finalize transaction.  Its source selection must remain a
    canonical, bounded ledger even when the provider object is unavailable.
    """
    raw_source = row["source_state_json"]
    if not isinstance(raw_source, str) or not raw_source:
        raise IntegrityError(f"archive staging source state is invalid: {manifest_id}")
    try:
        parsed = strict_json_loads(raw_source)
    except (TypeError, ValueError) as error:
        raise IntegrityError(f"archive staging source state is invalid: {manifest_id}") from error
    if canonical_json(parsed) != raw_source or not isinstance(parsed, list):
        raise IntegrityError(f"archive staging source state is not canonical: {manifest_id}")
    if len(parsed) != item_count:
        raise IntegrityError(f"archive staging source count mismatch: {manifest_id}")
    if item_count > context.limits.max_rows_per_check:
        raise _budget_exceeded("row_limit")
    source_hash = _provenance_hash(
        row["source_state_hash"], f"archive staging source hash: {manifest_id}"
    )
    if source_hash != content_hash(parsed):
        raise IntegrityError(f"archive staging source hash mismatch: {manifest_id}")

    if archive_kind == "event_payload":
        expected_keys = {"event_id", "occurred_at", "payload_hash"}
        id_field = "event_id"
        time_field = "occurred_at"
        hash_field = "payload_hash"
    else:
        expected_keys = {"observation_id", "fetched_at", "content_hash"}
        id_field = "observation_id"
        time_field = "fetched_at"
        hash_field = "content_hash"

    normalized: list[dict[str, str]] = []
    by_id: dict[str, dict[str, str]] = {}
    times: list[str] = []
    parsed_times: list[datetime] = []
    for item in parsed:
        context.checkpoint()
        if (
            not isinstance(item, dict)
            or set(item) != expected_keys
            or not all(isinstance(item.get(field), str) for field in expected_keys)
        ):
            raise IntegrityError(f"archive staging source item is invalid: {manifest_id}")
        identifier = str(item[id_field])
        if not identifier.strip() or identifier in by_id:
            raise IntegrityError(f"archive staging source IDs are invalid: {manifest_id}")
        timestamp = _provenance_time(
            item[time_field], f"archive staging source time: {manifest_id}"
        )
        digest = _provenance_hash(item[hash_field], f"archive staging source hash: {manifest_id}")
        normalized_item = {
            id_field: identifier,
            time_field: timestamp,
            hash_field: digest,
        }
        normalized.append(normalized_item)
        by_id[identifier] = normalized_item
        times.append(timestamp)
        parsed_times.append(datetime.fromisoformat(timestamp))

    if not times or times != sorted(times) or parsed_times != sorted(parsed_times):
        raise IntegrityError(f"archive staging source chronology is invalid: {manifest_id}")
    first_item_at = _provenance_time(
        row["first_item_at"], f"archive staging first item time: {manifest_id}"
    )
    last_item_at = _provenance_time(
        row["last_item_at"], f"archive staging last item time: {manifest_id}"
    )
    if first_item_at != times[0] or last_item_at != times[-1]:
        raise IntegrityError(f"archive staging source time bounds mismatch: {manifest_id}")
    return normalized, by_id


def _verify_archive_staging_pointers(
    context: IntegrityContext,
    row: Any,
    *,
    archive_kind: str,
    manifest_id: str,
    subject_id: str,
    segment_id: str,
    object_key: str,
    source_by_id: dict[str, dict[str, str]],
    item_count: int,
    archive_format: str,
    encryption_key_id: str,
    encryption_key_fingerprint: str,
    finalized_at: str,
) -> None:
    """Reconcile a committed manifest with its DB segment and source pointers."""
    if archive_kind == "event_payload":
        segment_rows = context.connection.execute(
            "SELECT * FROM event_payload_segments WHERE segment_id = ? OR object_key = ?",
            (segment_id, object_key),
        )
        segments = segment_rows.fetchmany(2)
        if len(segments) != 1:
            raise IntegrityError(
                f"archive staging committed segment ownership mismatch: {manifest_id}"
            )
        segment = segments[0]
        if (
            segment["subject_id"] != subject_id
            or segment["segment_id"] != segment_id
            or segment["object_key"] != object_key
            or segment["first_occurred_at"] != row["first_item_at"]
            or segment["last_occurred_at"] != row["last_item_at"]
            or segment["event_count"] != item_count
            or segment["compressed_hash"] != row["plaintext_hash"]
            or segment["archive_format"] != archive_format
            or segment["encryption_key_id"] != encryption_key_id
            or segment["encryption_key_fingerprint"] != encryption_key_fingerprint
            or segment["created_at"] != finalized_at
        ):
            raise IntegrityError(
                f"archive staging committed segment metadata mismatch: {manifest_id}"
            )
        pointers = context.connection.execute(
            "SELECT event_id, occurred_at, payload_hash, payload_archive_key, "
            "payload_archived_at, payload_json FROM events "
            "WHERE subject_id = ? AND payload_archive_key = ? "
            "ORDER BY occurred_at, event_id",
            (subject_id, object_key),
        )
        seen: set[str] = set()
        for pointer in pointers:
            context.checkpoint()
            event_id = _provenance_text(pointer["event_id"], "archive staging event pointer ID")
            if event_id in seen:
                raise IntegrityError(f"archive staging event pointer is duplicated: {manifest_id}")
            seen.add(event_id)
            expected = source_by_id.get(event_id)
            if (
                expected is None
                or pointer["occurred_at"] != expected["occurred_at"]
                or pointer["payload_hash"] != expected["payload_hash"]
                or pointer["payload_archive_key"] != object_key
                or pointer["payload_json"] != "{}"
                or pointer["payload_archived_at"] != finalized_at
            ):
                raise IntegrityError(f"archive staging event pointer mismatch: {manifest_id}")
        if seen != set(source_by_id) or len(seen) != item_count:
            raise IntegrityError(f"archive staging event pointer count mismatch: {manifest_id}")
        return

    segment_rows = context.connection.execute(
        "SELECT * FROM observation_content_segments WHERE segment_id = ? OR object_key = ?",
        (segment_id, object_key),
    )
    segments = segment_rows.fetchmany(2)
    if len(segments) != 1:
        raise IntegrityError(f"archive staging committed segment ownership mismatch: {manifest_id}")
    segment = segments[0]
    if (
        segment["subject_id"] != subject_id
        or segment["segment_id"] != segment_id
        or segment["object_key"] != object_key
        or segment["first_fetched_at"] != row["first_item_at"]
        or segment["last_fetched_at"] != row["last_item_at"]
        or segment["observation_count"] != item_count
        or segment["compressed_hash"] != row["plaintext_hash"]
        or segment["archive_format"] != archive_format
        or segment["encryption_key_id"] != encryption_key_id
        or segment["encryption_key_fingerprint"] != encryption_key_fingerprint
        or segment["created_at"] != finalized_at
    ):
        raise IntegrityError(f"archive staging committed segment metadata mismatch: {manifest_id}")
    pointers = context.connection.execute(
        "SELECT observation_id, fetched_at, content_hash, content_archive_key, "
        "content_archived_at, content FROM observations "
        "WHERE subject_id = ? AND content_archive_key = ? ORDER BY fetched_at, observation_id",
        (subject_id, object_key),
    )
    seen = set()
    for pointer in pointers:
        context.checkpoint()
        observation_id = _provenance_text(
            pointer["observation_id"], "archive staging observation pointer ID"
        )
        if observation_id in seen:
            raise IntegrityError(
                f"archive staging observation pointer is duplicated: {manifest_id}"
            )
        seen.add(observation_id)
        expected = source_by_id.get(observation_id)
        if (
            expected is None
            or pointer["fetched_at"] != expected["fetched_at"]
            or pointer["content_hash"] != expected["content_hash"]
            or pointer["content_archive_key"] != object_key
            or pointer["content"] != ""
            or pointer["content_archived_at"] != finalized_at
        ):
            raise IntegrityError(f"archive staging observation pointer mismatch: {manifest_id}")
    if seen != set(source_by_id) or len(seen) != item_count:
        raise IntegrityError(f"archive staging observation pointer count mismatch: {manifest_id}")


def _verify_archive_staging_manifests(context: IntegrityContext) -> Mapping[str, int]:
    """Verify the DB-side two-phase archive staging ledger.

    This deliberately does not read provider objects.  Provider bytes are
    verified by the archive-specific deep checks; this registry check protects
    the SQLite half of the publication protocol and remains bounded by the
    common integrity row/value budgets.
    """
    manifests = 0
    committed = 0
    live = 0
    rows = context.connection.execute(
        "SELECT m.*, owner.subject_id AS owner_subject_id "
        "FROM archive_staging_manifests m "
        "LEFT JOIN subject_identity owner ON owner.subject_id = m.subject_id "
        "WHERE m.subject_id = ? ORDER BY m.rowid",
        (context.subject_id,),
    )
    for row in rows:
        _archive_budget_checkpoint(context)
        manifests += 1
        manifest_id = _provenance_text(row["manifest_id"], "archive staging manifest ID")
        subject_id = _provenance_text(row["subject_id"], "archive staging subject ID")
        if subject_id != context.subject_id or row["owner_subject_id"] != subject_id:
            raise IntegrityError(f"archive staging subject ownership mismatch: {manifest_id}")
        archive_kind = row["archive_kind"]
        if archive_kind not in _ARCHIVE_STAGING_KINDS:
            raise IntegrityError(f"archive staging kind is invalid: {manifest_id}")
        expected_format = _ARCHIVE_STAGING_KINDS[str(archive_kind)]
        archive_format = _provenance_text(row["archive_format"], "archive staging format")
        if archive_format != expected_format:
            raise IntegrityError(f"archive staging format is invalid: {manifest_id}")
        segment_id = _provenance_text(row["segment_id"], "archive staging segment ID")
        if (
            not segment_id.strip()
            or segment_id != segment_id.strip()
            or segment_id in {".", ".."}
            or any(character in segment_id for character in "/\\:")
        ):
            raise IntegrityError(f"archive staging segment ID is invalid: {manifest_id}")
        object_key = _provenance_text(row["object_key"], "archive staging object key")
        prefix = "events" if archive_kind == "event_payload" else "observations"
        if object_key != f"{prefix}/{segment_id}.json.zlib.enc":
            raise IntegrityError(f"archive staging object key is invalid: {manifest_id}")
        encryption_key_id = _provenance_text(
            row["encryption_key_id"], "archive staging encryption key ID"
        )
        try:
            ArchiveKeyring._validate_key_id(encryption_key_id)
        except ValueError as error:
            raise IntegrityError(
                f"archive staging encryption key ID is invalid: {manifest_id}"
            ) from error
        encryption_key_fingerprint = _provenance_hash(
            row["encryption_key_fingerprint"],
            f"archive staging encryption key fingerprint: {manifest_id}",
        )
        item_count = _durable_int(row["item_count"], "archive staging item count")
        if item_count < 1:
            raise IntegrityError(f"archive staging item count is invalid: {manifest_id}")
        _provenance_hash(row["plaintext_hash"], f"archive staging plaintext hash: {manifest_id}")
        _source_state, source_by_id = _archive_staging_source_state(
            context,
            row,
            archive_kind=str(archive_kind),
            manifest_id=manifest_id,
            item_count=item_count,
        )
        created_at = _provenance_time(row["created_at"], "archive staging created at")
        updated_at = _provenance_time(row["updated_at"], "archive staging updated at")
        created_dt = datetime.fromisoformat(created_at)
        updated_dt = datetime.fromisoformat(updated_at)
        if updated_dt < created_dt:
            raise IntegrityError(f"archive staging chronology is invalid: {manifest_id}")
        source_last_dt = datetime.fromisoformat(str(row["last_item_at"]))
        if source_last_dt > created_dt:
            raise IntegrityError(f"archive staging source chronology is invalid: {manifest_id}")
        status = row["status"]
        if status not in {"prepared", "stored", "committed", "abandoned", "removed"}:
            raise IntegrityError(f"archive staging status is invalid: {manifest_id}")
        finalized = row["finalized_at"]
        finalized_at = (
            None
            if finalized is None
            else _provenance_time(finalized, "archive staging finalized at")
        )
        if finalized_at is not None and datetime.fromisoformat(finalized_at) < created_dt:
            raise IntegrityError(f"archive staging finalized chronology is invalid: {manifest_id}")
        stored_size = row["stored_byte_size"]
        stored_hash = row["stored_hash"]
        if (stored_size is None) != (stored_hash is None):
            raise IntegrityError(f"archive staging storage metadata is incomplete: {manifest_id}")
        if stored_size is not None:
            stored_size = _durable_int(stored_size, "archive staging stored byte size")
            if stored_size < 0:
                raise IntegrityError(f"archive staging stored byte size is invalid: {manifest_id}")
            _provenance_hash(stored_hash, f"archive staging stored hash: {manifest_id}")
        if status in {"prepared", "stored", "abandoned"} and finalized_at is not None:
            raise IntegrityError(f"archive staging status chronology is invalid: {manifest_id}")
        if status in {"committed", "removed"} and finalized_at is None:
            raise IntegrityError(f"archive staging finalization metadata is missing: {manifest_id}")
        if status in {"stored", "committed"} and stored_size is None:
            raise IntegrityError(f"archive staging storage metadata is missing: {manifest_id}")
        if status == "prepared" and stored_size is not None:
            raise IntegrityError(
                f"archive staging prepared storage metadata is invalid: {manifest_id}"
            )
        if status in {"prepared", "stored", "committed"} and row["last_error"] is not None:
            raise IntegrityError(f"archive staging error metadata is invalid: {manifest_id}")
        if status in {"abandoned", "removed"} and (
            not isinstance(row["last_error"], str) or not row["last_error"].strip()
        ):
            raise IntegrityError(f"archive staging error metadata is missing: {manifest_id}")
        if status in {"committed", "removed"}:
            assert finalized_at is not None
            if finalized_at != updated_at:
                raise IntegrityError(
                    f"archive staging finalization chronology is invalid: {manifest_id}"
                )
        if status == "committed":
            committed += 1
            assert finalized_at is not None
            _verify_archive_staging_pointers(
                context,
                row,
                archive_kind=str(archive_kind),
                manifest_id=manifest_id,
                subject_id=subject_id,
                segment_id=segment_id,
                object_key=object_key,
                source_by_id=source_by_id,
                item_count=item_count,
                archive_format=archive_format,
                encryption_key_id=encryption_key_id,
                encryption_key_fingerprint=encryption_key_fingerprint,
                finalized_at=finalized_at,
            )
        else:
            live += int(status in {"prepared", "stored"})
            # A segment/pointer published before the manifest CAS is a split
            # commit and must not be silently replayed.
            table = (
                "event_payload_segments"
                if archive_kind == "event_payload"
                else "observation_content_segments"
            )
            if (
                context.connection.execute(
                    f"SELECT 1 FROM {table} WHERE segment_id = ? OR object_key = ? LIMIT 1",
                    (segment_id, object_key),
                ).fetchone()
                is not None
            ):
                raise IntegrityError(f"archive staging unpublished segment pointer: {manifest_id}")
    return {"staging_manifests": manifests, "staging_committed": committed, "staging_live": live}


def _check_archive_dead_letter(context: IntegrityContext) -> IntegrityCheckOutcome:
    from .integrity import IntegrityCheckOutcome

    keyring_revisions, key_metadata_entries = _verify_archive_keyring_revisions(context)
    archive_replicas, replica_revisions = _verify_archive_replicas(context)
    usage_samples = _verify_storage_usage_samples(context)
    staging = _verify_archive_staging_manifests(context)
    count = int(
        _required_row(
            context.connection.execute(
                "SELECT COUNT(*) FROM archive_transfer_queue "
                "WHERE subject_id = ? AND status = 'dead'",
                (context.subject_id,),
            )
        )[0]
    )
    _archive_budget_checkpoint(context)
    details = {
        "dead_transfers": count,
        "keyring_revisions": keyring_revisions,
        "key_metadata_entries": key_metadata_entries,
        "archive_replicas": archive_replicas,
        "replica_revisions": replica_revisions,
        "storage_usage_samples": usage_samples,
        **staging,
    }
    if count:
        return IntegrityCheckOutcome("degraded", "p1", "archive_dead_letter", details)
    return IntegrityCheckOutcome(details=details)
