"""Worker entry point and execution helpers for integrity audits."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from .integrity_contracts import (
    IntegrityAuditLimits,
    IntegrityCheckResult,
    IntegrityPolicyMode,
    IntegrityProfile,
    IntegrityStatus,
    _ReadOnlyDatabase,
)
from .storage import StorageLayout
from .types import canonical_json, content_hash


def _run_isolated_registry_worker(
    sender: Any,
    database_path: str,
    subject_id: str,
    data_root: str,
    profile: IntegrityProfile,
    policy_mode: IntegrityPolicyMode,
    deadline_seconds: float,
    limits: IntegrityAuditLimits,
    check_ids: tuple[str, ...] | None,
    selection: Mapping[str, Any],
) -> None:
    try:
        database = _ReadOnlyDatabase(database_path)
        root = Path(data_root).resolve()
        layout = StorageLayout(
            root=root,
            subject=root / "subject",
            training_raw=root / "training_raw",
            workspace=root / "workspace",
            cache=root / "cache",
            exports=root / "exports",
        )

        from .integrity_registry import IntegrityRegistry

        def progress(kind: str, payload: object) -> None:
            sender.send((kind, payload))

        report = IntegrityRegistry().run(
            database,
            subject_id,
            layout,
            profile=profile,
            policy_mode=policy_mode,
            deadline_seconds=deadline_seconds,
            limits=limits,
            check_ids=check_ids,
            selection=selection,
            _progress=progress,
        )
        sender.send(("report", report))
    except BaseException as error:
        with suppress(OSError):
            sender.send(("error", type(error).__name__))
    finally:
        sender.close()


@contextmanager
def _sqlite_length_limit(connection: sqlite3.Connection, maximum: int) -> Iterator[None]:
    setlimit = getattr(connection, "setlimit", None)
    if setlimit is None:
        yield
        return
    previous = setlimit(sqlite3.SQLITE_LIMIT_LENGTH, maximum)
    try:
        yield
    finally:
        setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous)


def _mapping_detail(value: object) -> Mapping[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    if isinstance(value, (str, int, float, bool)):
        return {"value": value}
    if isinstance(value, (tuple, list)):
        return {"items": list(value)}
    return {"value_type": type(value).__name__}


def _bounded_details(details: Mapping[str, Any], maximum: int) -> Mapping[str, Any]:
    try:
        payload = canonical_json(dict(details)).encode("utf-8")
    except (TypeError, ValueError):
        return {"detail_status": "unserializable"}
    if len(payload) <= maximum:
        return dict(details)
    return {
        "detail_status": "truncated",
        "original_bytes": len(payload),
        "detail_hash": content_hash(dict(details)),
    }


def _report_status(results: Sequence[IntegrityCheckResult]) -> IntegrityStatus:
    if any(result.severity == "p0" for result in results):
        return "corrupt"
    if any(result.status == "incomplete" for result in results):
        return "incomplete"
    if any(result.severity == "p1" for result in results):
        return "degraded"
    return "ok"
