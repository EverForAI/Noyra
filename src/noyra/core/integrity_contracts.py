from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from .database import Database
from .storage import StorageLayout

IntegrityProfile = Literal["startup_light", "periodic_deep", "manual"]
IntegrityPolicyMode = Literal["off", "alert", "pause"]
IntegrityStatus = Literal["ok", "degraded", "corrupt", "incomplete"]
IntegritySeverity = Literal["none", "p1", "p0"]

INTEGRITY_REGISTRY_VERSION = "noyra-integrity-registry/v2"
INTEGRITY_REPORT_FORMAT_VERSION = "noyra-integrity-report/v1"
INTEGRITY_WATCHDOG_STATE_VERSION = "noyra-integrity-watchdog-state/v2"
INTEGRITY_REPORT_RETENTION = 2_016
INTEGRITY_SHARD_RETRY_LIMIT = 2
INTEGRITY_PROCESS_POLL_SECONDS = 0.05

_INTEGRITY_PROFILES = frozenset({"startup_light", "periodic_deep", "manual"})
_INTEGRITY_POLICY_MODES = frozenset({"off", "alert", "pause"})
_INTEGRITY_STATUSES = frozenset({"ok", "degraded", "corrupt", "incomplete"})
_INTEGRITY_SEVERITIES = frozenset({"none", "p1", "p0"})
_INTEGRITY_META_CHECK_IDS = frozenset({"registry.snapshot", "registry.execution"})


class _IntegrityBudgetExceeded(RuntimeError):
    def __init__(self, reason_code: str):
        super().__init__(reason_code)
        self.reason_code = reason_code


class IntegrityAuditShutdown(RuntimeError):
    """Cooperative service shutdown, not an integrity finding."""


def _is_sqlite_corruption(error: BaseException) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    corruption_codes = {
        getattr(sqlite3, "SQLITE_CORRUPT", 11),
        getattr(sqlite3, "SQLITE_NOTADB", 26),
    }
    if code in corruption_codes:
        return True
    message = str(error).casefold()
    return any(
        marker in message
        for marker in (
            "database disk image is malformed",
            "file is not a database",
            "database corruption",
            "malformed database schema",
        )
    )


@dataclass(frozen=True)
class IntegrityAuditLimits:
    max_rows_per_check: int = 20_000
    max_bytes_per_check: int = 64_000_000
    max_value_bytes: int = 16_000_000
    max_files_per_check: int = 50_000
    max_detail_bytes: int = 32_000
    sqlite_progress_ops: int = 1_000

    def __post_init__(self) -> None:
        if any(
            value < 1
            for value in (
                self.max_rows_per_check,
                self.max_bytes_per_check,
                self.max_value_bytes,
                self.max_files_per_check,
                self.max_detail_bytes,
                self.sqlite_progress_ops,
            )
        ):
            raise ValueError("integrity audit limits must be positive")
        if self.max_value_bytes > self.max_bytes_per_check:
            raise ValueError("integrity value limit cannot exceed the per-check byte limit")


@dataclass
class _IntegrityBudget:
    limits: IntegrityAuditLimits
    checkpoint: Callable[[], None]
    rows: int = 0
    bytes: int = 0
    files: int = 0
    external_bytes: int = 0

    def consume_row(self, row: Any) -> int:
        self.checkpoint()
        self.rows += 1
        size = self._row_bytes(row)
        if size > self.limits.max_value_bytes:
            raise _IntegrityBudgetExceeded("value_byte_limit")
        self.bytes += size
        return size

    def consume_file(self, size: int) -> None:
        self.consume_file_entry()
        self.consume_bytes(size)

    def consume_file_entry(self) -> None:
        self.checkpoint()
        self.files += 1
        if self.files > self.limits.max_files_per_check:
            raise _IntegrityBudgetExceeded("file_limit")

    def consume_bytes(self, size: int) -> None:
        self.checkpoint()
        consumed = max(0, size)
        self.bytes += consumed
        self.external_bytes += consumed
        if self.external_bytes > self.limits.max_bytes_per_check:
            raise _IntegrityBudgetExceeded("byte_limit")

    @staticmethod
    def _row_bytes(row: Any) -> int:
        if isinstance(row, sqlite3.Row):
            values = tuple(row)
        elif isinstance(row, Mapping):
            values = tuple(row.values())
        elif isinstance(row, (tuple, list)):
            values = tuple(row)
        else:
            values = (row,)
        total = 0
        for value in values:
            if value is None:
                continue
            if isinstance(value, bytes):
                total += len(value)
            elif isinstance(value, str):
                total += len(value.encode("utf-8"))
            elif isinstance(value, (int, float, bool)):
                total += 8
            else:
                total += len(repr(value).encode("utf-8"))
        return total


class _BudgetedCursor:
    def __init__(self, cursor: sqlite3.Cursor, budget: _IntegrityBudget):
        self._cursor = cursor
        self._budget = budget

    def fetchone(self) -> Any | None:
        row = self._cursor.fetchone()
        if row is not None:
            self._budget.consume_row(row)
        return row

    def fetchmany(self, size: int | None = None) -> list[Any]:
        requested = self._cursor.arraysize if size is None else max(0, size)
        rows: list[Any] = []
        materialized_bytes = 0
        while len(rows) < requested:
            row = self._cursor.fetchone()
            if row is None:
                break
            materialized_bytes += self._budget.consume_row(row)
            rows.append(row)
            self._check_materialized(len(rows), materialized_bytes)
        return rows

    def fetchall(self) -> list[Any]:
        rows: list[Any] = []
        materialized_bytes = 0
        while True:
            row = self._cursor.fetchone()
            if row is None:
                return rows
            materialized_bytes += self._budget.consume_row(row)
            rows.append(row)
            self._check_materialized(len(rows), materialized_bytes)

    def __iter__(self) -> Iterator[Any]:
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    def _check_materialized(self, rows: int, size: int) -> None:
        if rows > self._budget.limits.max_rows_per_check:
            raise _IntegrityBudgetExceeded("row_limit")
        if size > self._budget.limits.max_bytes_per_check:
            raise _IntegrityBudgetExceeded("byte_limit")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _BudgetedConnection:
    def __init__(
        self,
        connection: sqlite3.Connection,
        budget: _IntegrityBudget,
        checkpoint: Callable[[], None],
    ):
        self._connection = connection
        self._budget = budget
        self._checkpoint = checkpoint

    def execute(self, sql: str, parameters: Any = ()) -> _BudgetedCursor:
        self._checkpoint()
        return _BudgetedCursor(self._connection.execute(sql, parameters), self._budget)

    def cursor(self) -> _BudgetedCursor:
        self._checkpoint()
        return _BudgetedCursor(self._connection.cursor(), self._budget)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


class _ReadOnlyDatabase(Database):
    """Existing-database facade backed by an OS-enforced read-only SQLite URI."""

    def __init__(self, path: Path | str):
        self.path = Path(path).resolve()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode=ro",
            timeout=30,
            check_same_thread=False,
            uri=True,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection


class _SnapshotDatabase:
    """Database-compatible facade that never escapes the orchestrator snapshot."""

    def __init__(self, source: Database, connection: _BudgetedConnection):
        self.path = source.path
        self._connection = connection

    @contextmanager
    def connection(self) -> Iterator[_BudgetedConnection]:
        yield self._connection

    @contextmanager
    def read_transaction(self) -> Iterator[_BudgetedConnection]:
        yield self._connection

    @contextmanager
    def read_snapshot(self, **_: Any) -> Iterator[_BudgetedConnection]:
        yield self._connection

    @contextmanager
    def transaction(self) -> Iterator[_BudgetedConnection]:
        raise sqlite3.OperationalError("integrity snapshots are query-only")
        yield self._connection


@dataclass(frozen=True)
class IntegrityFinding:
    check_id: str
    check_version: int
    severity: Literal["p0", "p1"]
    reason_code: str


@dataclass(frozen=True)
class IntegrityCheckOutcome:
    status: IntegrityStatus = "ok"
    severity: IntegritySeverity = "none"
    reason_code: str = "ok"
    details: Mapping[str, Any] = field(default_factory=dict)
    findings: tuple[tuple[Literal["p0", "p1"], str], ...] = ()

    def __post_init__(self) -> None:
        if self.status == "ok" and self.severity != "none":
            raise ValueError("an ok integrity outcome cannot have a finding severity")
        if self.status != "ok" and self.severity == "none":
            raise ValueError("a non-ok integrity outcome requires a finding severity")


IntegrityRunner = Callable[["IntegrityContext"], object]


@dataclass(frozen=True)
class IntegrityCheckSpec:
    check_id: str
    version: int
    domain: str
    profiles: frozenset[IntegrityProfile]
    runner: IntegrityRunner
    tier: Literal["light", "deep"] = "deep"

    def __post_init__(self) -> None:
        if not self.check_id.strip() or not self.domain.strip() or self.version < 1:
            raise ValueError("integrity check identity is invalid")
        if not self.profiles:
            raise ValueError("integrity checks require at least one execution profile")


@dataclass(frozen=True)
class IntegrityCheckResult:
    id: str
    version: int
    domain: str
    tier: str
    status: IntegrityStatus
    severity: IntegritySeverity
    reason_code: str
    duration_ms: int
    rows_examined: int
    bytes_examined: int
    details: Mapping[str, Any]


@dataclass(frozen=True)
class IntegrityContext:
    database: Database
    connection: _BudgetedConnection
    source_database: Database
    subject_id: str
    layout: StorageLayout
    limits: IntegrityAuditLimits
    budget: _IntegrityBudget
    checkpoint: Callable[[], None]


@dataclass(frozen=True)
class IntegrityReport:
    format_version: str
    registry_version: str
    run_id: str
    subject_id: str
    profile: IntegrityProfile
    policy_mode: IntegrityPolicyMode
    started_at: str
    completed_at: str
    status: IntegrityStatus
    snapshot: Mapping[str, Any]
    selection: Mapping[str, Any]
    checks: tuple[IntegrityCheckResult, ...]
    findings: tuple[IntegrityFinding, ...]
    summary: Mapping[str, Any]
    action: Mapping[str, Any]
    deferred_coverage: tuple[Mapping[str, str], ...]

    @property
    def p0(self) -> tuple[str, ...]:
        return tuple(
            f"{finding.check_id}:{finding.reason_code}"
            for finding in self.findings
            if finding.severity == "p0"
        )

    @property
    def p1(self) -> tuple[str, ...]:
        return tuple(
            f"{finding.check_id}:{finding.reason_code}"
            for finding in self.findings
            if finding.severity == "p1"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "registry_version": self.registry_version,
            "run_id": self.run_id,
            "subject_id": self.subject_id,
            "profile": self.profile,
            "policy_mode": self.policy_mode,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "status": self.status,
            "snapshot": dict(self.snapshot),
            "selection": dict(self.selection),
            "checks": [asdict(check) for check in self.checks],
            "findings": [asdict(finding) for finding in self.findings],
            "summary": dict(self.summary),
            "action": dict(self.action),
            "deferred_coverage": [dict(item) for item in self.deferred_coverage],
        }
