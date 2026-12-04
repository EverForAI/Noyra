from __future__ import annotations

import os as os
import shutil
import sqlite3
import stat
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, cast

from .database import (
    _SCHEMA_DDL_FINGERPRINTS,
    _SCHEMA_STRUCTURE_FINGERPRINTS,
    Database,
)
from .errors import IntegrityError
from .event_archive import EventArchiveVerificationLimits
from .events import EventStore
from .integrity import (
    _durable_int,
    _required_row,
)
from .integrity_contracts import (
    IntegrityCheckOutcome,
    IntegrityContext,
    _IntegrityBudgetExceeded,
)
from .resilience import LongRunResilience
from .snapshots import SnapshotStore
from .types import content_hash, strict_json_loads


def _check_sqlite(context: IntegrityContext) -> IntegrityCheckOutcome:
    result = str(_required_row(context.connection.execute("PRAGMA quick_check(1)"))[0])
    if result != "ok":
        return IntegrityCheckOutcome("corrupt", "p0", "sqlite_quick_check", {"result": result})
    return IntegrityCheckOutcome(details={"result": "ok"})


def _check_schema_contract(context: IntegrityContext) -> IntegrityCheckOutcome:
    """Detect trigger-only DDL drift after the database can be opened safely."""
    row = context.connection.execute(
        "SELECT value FROM schema_meta WHERE key='schema_version'"
    ).fetchone()
    if row is None:
        raise IntegrityError("schema version marker is missing")
    version = int(row[0])
    expected = _SCHEMA_DDL_FINGERPRINTS.get(version)
    structure_expected = _SCHEMA_STRUCTURE_FINGERPRINTS.get(version)
    if expected is None or structure_expected is None:
        if version < max(_SCHEMA_DDL_FINGERPRINTS):
            return IntegrityCheckOutcome(details={"schema_version": version, "historical": True})
        return IntegrityCheckOutcome(
            "corrupt", "p0", "schema_contract_unavailable", {"schema_version": version}
        )
    connection = cast(sqlite3.Connection, context.connection)
    structure_actual = Database.schema_structure_fingerprint(connection)
    if structure_actual != structure_expected:
        return IntegrityCheckOutcome(
            "corrupt",
            "p0",
            "schema_structure_contract_mismatch",
            {
                "schema_version": version,
                "expected": structure_expected,
                "found": structure_actual,
            },
        )
    actual = Database.schema_ddl_fingerprint(connection)
    if actual != expected:
        return IntegrityCheckOutcome(
            "corrupt",
            "p0",
            "schema_trigger_contract_mismatch",
            {"schema_version": version, "expected": expected, "found": actual},
        )
    return IntegrityCheckOutcome(details={"schema_version": version, "status": "ok"})


def _check_evidence_counts(context: IntegrityContext) -> IntegrityCheckOutcome:
    from .evidence_capacity import evidence_counts

    counts = evidence_counts(context.connection, context.subject_id)
    for table, expected in counts.items():
        # Iteration charges the integrity row/time budget; this scan runs only
        # in scheduled deep verification, never ordinary admission or status.
        actual = sum(
            1
            for _ in context.connection.execute(
                "SELECT t.subject_id FROM waiting_cognitive_task_revisions r "
                "JOIN waiting_cognitive_tasks t ON t.task_id=r.task_id WHERE t.subject_id=?"
                if table == "waiting_cognitive_task_revisions"
                else f"SELECT subject_id FROM {table} WHERE subject_id=?",
                (context.subject_id,),
            )
        )
        if actual != expected:
            raise IntegrityError("evidence row counter mismatch: " + table)
    return IntegrityCheckOutcome(details={"tables": len(counts)})


def _check_provider_health(context: IntegrityContext) -> IntegrityCheckOutcome:
    tables = {"provider_health_buckets", "provider_health_state"}
    present = {
        str(row[0])
        for row in context.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?, ?) ",
            tuple(tables),
        ).fetchall()
    }
    if present != tables:
        raise IntegrityError("provider health schema is incomplete")
    from .provider_health import ProviderHealthStore

    bucket_rows = context.connection.execute(
        "SELECT * FROM provider_health_buckets WHERE subject_id=?", (context.subject_id,)
    ).fetchall()
    bucket_providers: set[tuple[str, str]] = set()
    for row in bucket_rows:
        ProviderHealthStore._verify_bucket(row)
        bucket_providers.add((str(row["provider_kind"]), str(row["provider_id"])))
    state_rows = context.connection.execute(
        "SELECT * FROM provider_health_state WHERE subject_id=?", (context.subject_id,)
    ).fetchall()
    state_providers: set[tuple[str, str]] = set()
    for row in state_rows:
        ProviderHealthStore._verify_state(row)
        state_providers.add((str(row["provider_kind"]), str(row["provider_id"])))
    if not bucket_providers <= state_providers:
        missing = sorted(bucket_providers - state_providers)
        raise IntegrityError(f"provider health state is missing: {missing[0]}")
    return IntegrityCheckOutcome(details={"buckets": len(bucket_rows), "states": len(state_rows)})


def _check_retention_runs(context: IntegrityContext) -> IntegrityCheckOutcome:
    from .retention import retention_registry_diagnostics, validate_retention_run_row

    registry = retention_registry_diagnostics(context.connection)
    if registry["unclassified"] or registry.get("missing"):
        raise IntegrityError(
            "retention registry does not match schema inventory: "
            + ", ".join(registry["unclassified"] or registry.get("missing", ()))
        )

    rows = context.connection.execute(
        "SELECT * FROM retention_runs WHERE subject_id=? ORDER BY started_at, rowid",
        (context.subject_id,),
    ).fetchall()
    for row in rows:
        try:
            validate_retention_run_row(row)
        except (TypeError, ValueError) as error:
            raise IntegrityError(f"retention run provenance is invalid: {error}") from error
    publications = 0
    if context.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_export_publications'"
    ).fetchone():
        from .workflow_export_catalog import WorkflowExportCatalog

        catalog = WorkflowExportCatalog(context.source_database, context.subject_id)
        for publication in context.connection.execute(
            "SELECT * FROM workflow_export_publications WHERE subject_id=?", (context.subject_id,)
        ):
            catalog.decode(context.connection, publication)
            publications += 1
    increments = requests = 0
    if context.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_increment_publications'"
    ).fetchone():
        from .workflow_increment_catalog import WorkflowIncrementCatalog

        increment_catalog = WorkflowIncrementCatalog(context.source_database, context.subject_id)
        for row in context.connection.execute(
            "SELECT publication_id FROM workflow_increment_publications WHERE subject_id=?",
            (context.subject_id,),
        ):
            increment_catalog.get(context.connection, row["publication_id"])
            increments += 1
        requests = increment_catalog.verify_requests(context.connection)
    return IntegrityCheckOutcome(
        details={
            "runs": len(rows),
            "retention_registry": registry,
            "workflow_exports": publications,
            "workflow_increments": increments,
            "workflow_increment_requests": requests,
        }
    )


def _check_foreign_keys(context: IntegrityContext) -> IntegrityCheckOutcome:
    failure = context.connection.execute("PRAGMA foreign_key_check").fetchone()
    if failure is not None:
        return IntegrityCheckOutcome(
            "corrupt",
            "p0",
            "foreign_key_violation",
            {"table": str(failure[0]), "rowid": failure[1]},
        )
    return IntegrityCheckOutcome(details={"result": "ok"})


def _check_identity_continuity(context: IntegrityContext) -> Mapping[str, Any]:
    from .identity import validate_subject_storage_key
    from .lifecycle import ALLOWED_TRANSITIONS

    identity = context.connection.execute(
        "SELECT * FROM subject_identity WHERE subject_id = ?", (context.subject_id,)
    ).fetchone()
    runtime = context.connection.execute(
        "SELECT * FROM runtime_state WHERE subject_id = ?", (context.subject_id,)
    ).fetchone()
    if identity is None or runtime is None:
        raise IntegrityError("subject identity or runtime state is missing")
    storage = context.connection.execute(
        "SELECT storage_key FROM subject_storage_keys WHERE subject_id = ?",
        (context.subject_id,),
    ).fetchone()
    if storage is None:
        raise IntegrityError("subject storage key is missing")
    storage_key = validate_subject_storage_key(str(storage["storage_key"]))
    if storage_key.casefold() == context.subject_id.casefold():
        raise IntegrityError("subject storage key is controlled by the logical subject id")
    runtime_version = _durable_int(runtime["version"], "runtime state version is invalid")
    if runtime["state"] not in ALLOWED_TRANSITIONS or runtime_version < 0:
        raise IntegrityError("runtime state is invalid")
    state_version = _durable_int(identity["state_version"], "identity state version is invalid")
    snapshots = context.connection.execute(
        "SELECT * FROM state_snapshots WHERE subject_id = ? "
        "ORDER BY state_version DESC, created_at DESC, snapshot_id DESC LIMIT 2",
        (context.subject_id,),
    ).fetchmany(2)
    if state_version == 0:
        if identity["last_checkpoint"] is not None or snapshots:
            raise IntegrityError("version-zero identity has checkpoint evidence")
        return {
            "state_version": 0,
            "snapshot_count": 0,
            "lifecycle": runtime["state"],
            "storage_key_format": "subject-random-v1",
        }
    if identity["last_checkpoint"] is None or not snapshots:
        raise IntegrityError("versioned identity has no current checkpoint")
    latest = SnapshotStore._from_row(snapshots[0])
    if latest.snapshot_id != identity["last_checkpoint"] or latest.state_version != state_version:
        raise IntegrityError("identity and latest checkpoint disagree")
    if (
        len(snapshots) == 2
        and _durable_int(snapshots[1]["state_version"], "snapshot state version is invalid")
        >= state_version
    ):
        raise IntegrityError("snapshot ordering is invalid")
    return {
        "state_version": state_version,
        "snapshot_id": latest.snapshot_id,
        "lifecycle": runtime["state"],
        "storage_key_format": "subject-random-v1",
    }


def _check_event_chain_tail(context: IntegrityContext) -> Mapping[str, Any]:
    event_count = int(
        _required_row(
            context.connection.execute(
                "SELECT COUNT(*) FROM events WHERE subject_id = ?", (context.subject_id,)
            )
        )[0]
    )
    chain_count = int(
        _required_row(
            context.connection.execute(
                "SELECT COUNT(*) FROM event_chain_roots WHERE subject_id = ?",
                (context.subject_id,),
            )
        )[0]
    )
    if event_count != chain_count:
        raise IntegrityError("event chain coverage mismatch")
    if event_count == 0:
        return {"event_count": 0, "root_hash": None}
    rows = context.connection.execute(
        "SELECT r.sequence_number, r.event_id AS root_event_id, r.previous_root_hash, "
        "r.root_hash, e.* FROM event_chain_roots r JOIN events e "
        "ON e.event_id = r.event_id AND e.subject_id = r.subject_id "
        "WHERE r.subject_id = ? ORDER BY r.sequence_number DESC LIMIT 2",
        (context.subject_id,),
    ).fetchmany(2)
    tail_sequence = (
        _durable_int(rows[0]["sequence_number"], "event chain tail sequence is invalid")
        if rows
        else None
    )
    if tail_sequence != event_count:
        raise IntegrityError("event chain tail sequence is invalid")
    previous = None if event_count == 1 else str(rows[1]["root_hash"])
    latest = rows[0]
    expected = EventStore._chain_hash(latest, event_count, previous)
    if (
        latest["root_event_id"] != latest["event_id"]
        or latest["previous_root_hash"] != previous
        or latest["root_hash"] != expected
    ):
        raise IntegrityError("event chain tail hash is invalid")
    return {"event_count": event_count, "root_hash": expected}


def _check_event_payloads(context: IntegrityContext) -> IntegrityCheckOutcome:
    watchdog = object.__new__(LongRunResilience)
    watchdog.database = context.database
    watchdog.subject_id = context.subject_id
    watchdog.layout = context.layout
    watchdog.events = EventStore(context.database)
    watchdog.snapshots = SnapshotStore(context.database)
    max_bytes = context.limits.max_bytes_per_check
    segment_bytes = min(64_000_000, max_bytes)
    watchdog.archive_verification_limits = EventArchiveVerificationLimits(
        max_segment_decompressed_bytes=segment_bytes,
        max_total_decompressed_bytes=2**63 - 1,
        max_segments=2**31 - 1,
        max_events=2**63 - 1,
        max_events_per_segment=5_000,
        max_hot_event_payload_bytes=min(2_000_000, context.limits.max_value_bytes),
        max_hot_event_bytes=2**63 - 1,
    )
    watchdog.archive_verification_checkpoint = context.checkpoint
    checks: dict[str, str] = {}
    p0: list[str] = []
    p1: list[str] = []
    event_count = int(
        _required_row(
            context.connection.execute(
                "SELECT COUNT(*) FROM events WHERE subject_id = ?", (context.subject_id,)
            )
        )[0]
    )
    watchdog._audit_event_integrity(context.connection, checks, p0, p1, event_count)
    details = {
        "event_count": event_count,
        "event_hashes": checks.get("event_hashes"),
        "archive": checks.get("event_archive_integrity"),
        "p0_count": len(p0),
        "p1_count": len(p1),
        "sample": (p0 + p1)[:32],
    }
    if p0:
        findings: tuple[tuple[Literal["p0", "p1"], str], ...] = tuple(
            ("p0", reason) for reason in p0[:128]
        )
        return IntegrityCheckOutcome("corrupt", "p0", "event_corruption", details, findings)
    if p1:
        findings = tuple(("p1", reason) for reason in p1[:128])
        return IntegrityCheckOutcome(
            "degraded", "p1", "event_verification_degraded", details, findings
        )
    return IntegrityCheckOutcome(details=details)


def _check_event_chain(context: IntegrityContext) -> object:
    return EventStore(context.database).verify_chain(context.subject_id)


def _check_snapshot_archives(context: IntegrityContext) -> Mapping[str, Any]:
    rows = context.connection.execute(
        "SELECT * FROM snapshot_archives WHERE subject_id = ?", (context.subject_id,)
    )
    archive_count = 0
    verified_entries = 0
    for row in rows:
        context.checkpoint()
        archive_count += 1
        try:
            compressed = bytes(row["compressed_payload"])
        except (TypeError, ValueError) as error:
            raise IntegrityError("snapshot archive compressed payload is invalid") from error
        snapshot_count = _durable_int(row["snapshot_count"], "snapshot archive count is invalid")
        if snapshot_count < 1:
            raise IntegrityError("snapshot archive count is invalid")
        if content_hash({"compressed_hex": compressed.hex()}) != row["compressed_hash"]:
            raise IntegrityError("snapshot archive compressed hash mismatch")
        remaining = context.limits.max_bytes_per_check - context.budget.external_bytes
        if remaining <= 0:
            raise _IntegrityBudgetExceeded("byte_limit")
        decompressor = zlib.decompressobj()
        try:
            decoded = decompressor.decompress(compressed, remaining + 1)
        except zlib.error as error:
            raise IntegrityError("snapshot archive compression stream is invalid") from error
        if decompressor.unconsumed_tail or len(decoded) > remaining:
            raise _IntegrityBudgetExceeded("byte_limit")
        if not decompressor.eof or decompressor.unused_data:
            raise IntegrityError("snapshot archive compression stream is incomplete")
        try:
            decoded += decompressor.flush(max(1, remaining + 1 - len(decoded)))
        except zlib.error as error:
            raise IntegrityError("snapshot archive compression stream is invalid") from error
        if len(decoded) > remaining:
            raise _IntegrityBudgetExceeded("byte_limit")
        context.budget.consume_bytes(len(decoded))
        try:
            payload = strict_json_loads(decoded)
        except (UnicodeError, ValueError, TypeError) as error:
            raise IntegrityError("snapshot archive payload is invalid") from error
        entries = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(entries, list) or (
            content_hash(payload) != row["payload_hash"] or len(entries) != snapshot_count
        ):
            raise IntegrityError("snapshot archive payload mismatch")
        if len(entries) > context.limits.max_rows_per_check:
            raise _IntegrityBudgetExceeded("row_limit")
        state: dict[str, Any] | None = None
        for index, entry in enumerate(entries):
            context.checkpoint()
            if not isinstance(entry, dict):
                raise IntegrityError("snapshot archive entry is invalid")
            if index == 0:
                base = entry.get("base_state")
                if not isinstance(base, dict):
                    raise IntegrityError("snapshot archive base state is invalid")
                state = base
            else:
                assert state is not None
                try:
                    state = SnapshotStore._apply_delta(state, entry.get("delta"))
                except (KeyError, TypeError, ValueError) as error:
                    raise IntegrityError("snapshot archive delta is invalid") from error
            if content_hash(state) != entry.get("state_hash"):
                raise IntegrityError("snapshot archive state hash mismatch")
            verified_entries += 1
        del compressed, decoded, payload, entries, state
    return {"snapshot_archives": archive_count, "snapshot_entries": verified_entries}


def _check_causal_order(context: IntegrityContext) -> IntegrityCheckOutcome:
    anomalies = EventStore(context.database).causal_anomalies(context.subject_id, limit=32)
    if anomalies:
        return IntegrityCheckOutcome(
            "degraded",
            "p1",
            "causal_order_anomaly",
            {"count": len(anomalies), "sample": anomalies[:8]},
        )
    return IntegrityCheckOutcome(details={"count": 0})


def _check_storage_boundary(context: IntegrityContext) -> Mapping[str, Any]:
    subject_bytes = 0
    roots = (
        context.layout.subject,
        context.layout.exports,
        context.layout.root / "secrets",
    )
    for root in roots:
        subject_bytes += _bounded_tree_size(root, context)
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{context.source_database.path}{suffix}")
        try:
            metadata = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(metadata.st_mode):
            context.budget.consume_file_entry()
            subject_bytes += metadata.st_size
    return {
        "subject_bytes": subject_bytes,
        "free_bytes": shutil.disk_usage(context.layout.root).free,
        "files_examined": context.budget.files,
    }


def _bounded_tree_size(root: Path, context: IntegrityContext) -> int:
    try:
        root_metadata = root.stat(follow_symlinks=False)
    except FileNotFoundError:
        return 0
    if stat.S_ISLNK(root_metadata.st_mode):
        return 0
    total = 0
    stack = [root]
    context.budget.consume_file_entry()
    while stack:
        context.checkpoint()
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                context.checkpoint()
                context.budget.consume_file_entry()
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                    continue
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    return total
