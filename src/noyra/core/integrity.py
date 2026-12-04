from __future__ import annotations

import importlib
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from . import integrity_archive as _integrity_archive
from . import integrity_knowledge as _integrity_knowledge
from . import integrity_provenance as _integrity_provenance
from . import integrity_secrets as _integrity_secrets
from .database import (
    Database,
)
from .errors import (
    IntegrityError,
    PayloadLimitError,
)
from .integrity_evidence import atomic_json
from .integrity_evidence import read_evidence as read_evidence
from .storage import StorageLayout
from .types import (
    canonical_json,
    content_hash,
    strict_int,
    strict_json_loads,
    utc_now,
)

_ADMIN_AUDIT_ACTIONS = _integrity_provenance._ADMIN_AUDIT_ACTIONS
_CORE_AUDIT_ACTIONS = _integrity_provenance._CORE_AUDIT_ACTIONS
_INITIAL_TRAINING_POLICY = _integrity_provenance._INITIAL_TRAINING_POLICY
_MODEL_RESOURCE_AUDIT_FIELDS = _integrity_provenance._MODEL_RESOURCE_AUDIT_FIELDS
_OPERATION_MANAGEMENT_AUDIT_FIELDS = _integrity_provenance._OPERATION_MANAGEMENT_AUDIT_FIELDS
_OPERATOR_AUDIT_ACTIONS = _integrity_provenance._OPERATOR_AUDIT_ACTIONS
_PARTICIPANT_LEGACY_JSON_ACTIONS = _integrity_provenance._PARTICIPANT_LEGACY_JSON_ACTIONS
_SEARCH_MANAGEMENT_AUDIT_FIELDS = _integrity_provenance._SEARCH_MANAGEMENT_AUDIT_FIELDS
_TRAINING_POLICY_FIELDS = _integrity_provenance._TRAINING_POLICY_FIELDS
_WALLET_AUDIT_REFERENCES = _integrity_provenance._WALLET_AUDIT_REFERENCES
_audit_reference = _integrity_provenance._audit_reference
_provenance_bool = _integrity_provenance._provenance_bool
_provenance_hash = _integrity_provenance._provenance_hash
_provenance_int = _integrity_provenance._provenance_int
_provenance_json_bool = _integrity_provenance._provenance_json_bool
_provenance_keys = _integrity_provenance._provenance_keys
_provenance_object = _integrity_provenance._provenance_object
_provenance_text = _integrity_provenance._provenance_text
_provenance_time = _integrity_provenance._provenance_time
_verify_core_provenance_impl = _integrity_provenance._verify_core_provenance
_verify_management_audit_provenance = _integrity_provenance._verify_management_audit_provenance
_verify_operation_management_audit = _integrity_provenance._verify_operation_management_audit
_verify_wallet_audit_provenance = _integrity_provenance._verify_wallet_audit_provenance
_ARCHIVE_STAGING_KINDS = _integrity_archive._ARCHIVE_STAGING_KINDS
_archive_optional_time = _integrity_archive._archive_optional_time
_archive_budget_checkpoint = _integrity_archive._archive_budget_checkpoint
_archive_key_metadata = _integrity_archive._archive_key_metadata
_verify_archive_keyring_revisions = _integrity_archive._verify_archive_keyring_revisions
_archive_replica_state_hash = _integrity_archive._archive_replica_state_hash
_verify_archive_replicas = _integrity_archive._verify_archive_replicas
_verify_storage_usage_samples = _integrity_archive._verify_storage_usage_samples
_archive_staging_source_state = _integrity_archive._archive_staging_source_state
_verify_archive_staging_pointers = _integrity_archive._verify_archive_staging_pointers
_verify_archive_staging_manifests = _integrity_archive._verify_archive_staging_manifests
_check_archive_dead_letter = _integrity_archive._check_archive_dead_letter
_check_common_knowledge = _integrity_knowledge._check_common_knowledge
_check_secret_file_intents = _integrity_secrets._check_secret_file_intents
_check_transport = _integrity_secrets._check_transport
if TYPE_CHECKING:
    from .integrity_registry import IntegrityRegistry as IntegrityRegistry
    from .integrity_runtime import IntegrityRuntimeController as IntegrityRuntimeController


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


_STARTUP_PROFILES: frozenset[IntegrityProfile] = frozenset(
    {"startup_light", "periodic_deep", "manual"}
)
_DEEP_PROFILES: frozenset[IntegrityProfile] = frozenset({"periodic_deep", "manual"})


def _default_checks() -> tuple[IntegrityCheckSpec, ...]:
    return (
        IntegrityCheckSpec(
            "core.schema_contract",
            1,
            "core",
            _STARTUP_PROFILES,
            _check_schema_contract,
            "light",
        ),
        IntegrityCheckSpec(
            "core.sqlite_quick_check", 1, "core", _STARTUP_PROFILES, _check_sqlite, "light"
        ),
        IntegrityCheckSpec(
            "core.foreign_keys", 1, "core", _STARTUP_PROFILES, _check_foreign_keys, "light"
        ),
        IntegrityCheckSpec(
            "core.identity_continuity",
            2,
            "core",
            _STARTUP_PROFILES,
            _check_identity_continuity,
            "light",
        ),
        IntegrityCheckSpec(
            "core.event_chain_tail",
            1,
            "core",
            _STARTUP_PROFILES,
            _check_event_chain_tail,
            "light",
        ),
        IntegrityCheckSpec("core.event_payloads", 1, "core", _DEEP_PROFILES, _check_event_payloads),
        IntegrityCheckSpec("core.event_chain", 1, "core", _DEEP_PROFILES, _check_event_chain),
        IntegrityCheckSpec(
            "core.snapshot_archives", 1, "core", _DEEP_PROFILES, _check_snapshot_archives
        ),
        IntegrityCheckSpec(
            "core.archive_dead_letter", 2, "core", _DEEP_PROFILES, _check_archive_dead_letter
        ),
        IntegrityCheckSpec(
            "core.event_causal_order", 1, "core", _DEEP_PROFILES, _check_causal_order
        ),
        IntegrityCheckSpec(
            "core.storage_boundary", 1, "core", _DEEP_PROFILES, _check_storage_boundary
        ),
        IntegrityCheckSpec(
            "core.evidence_counts", 1, "core", _DEEP_PROFILES, _check_evidence_counts
        ),
        IntegrityCheckSpec("core.actions", 1, "core", _DEEP_PROFILES, _check_actions),
        IntegrityCheckSpec(
            "operations.provider_health",
            1,
            "operations",
            _DEEP_PROFILES,
            _check_provider_health,
        ),
        IntegrityCheckSpec(
            "operations.retention",
            3,
            "operations",
            _DEEP_PROFILES,
            _check_retention_runs,
        ),
        IntegrityCheckSpec("mind.state", 2, "mind", _DEEP_PROFILES, _check_mind),
        IntegrityCheckSpec("mind.memory_blocks", 1, "mind", _DEEP_PROFILES, _check_memory_blocks),
        IntegrityCheckSpec("mind.entities", 1, "mind", _DEEP_PROFILES, _check_entities),
        IntegrityCheckSpec(
            "mind.memory_lifecycle", 1, "mind", _DEEP_PROFILES, _check_memory_lifecycle
        ),
        IntegrityCheckSpec(
            "mind.memory_embeddings", 1, "mind", _DEEP_PROFILES, _check_memory_embeddings
        ),
        IntegrityCheckSpec("sleep.state", 1, "sleep", _DEEP_PROFILES, _check_sleep),
        IntegrityCheckSpec(
            "interaction.state", 2, "interaction", _DEEP_PROFILES, _check_interaction
        ),
        IntegrityCheckSpec(
            "interaction.transport", 1, "interaction", _DEEP_PROFILES, _check_transport
        ),
        IntegrityCheckSpec("capability.state", 1, "capability", _DEEP_PROFILES, _check_capability),
        IntegrityCheckSpec("wallet.state", 1, "wallet", _DEEP_PROFILES, _check_wallet),
        IntegrityCheckSpec("world.state", 2, "world", _DEEP_PROFILES, _check_world),
        IntegrityCheckSpec("learning.outcomes", 1, "learning", _DEEP_PROFILES, _check_outcomes),
        IntegrityCheckSpec(
            "cognition.consciousness",
            1,
            "cognition",
            _DEEP_PROFILES,
            _check_consciousness,
        ),
        IntegrityCheckSpec(
            "cognition.action_deliberation",
            1,
            "cognition",
            _DEEP_PROFILES,
            _check_action_deliberation,
        ),
        IntegrityCheckSpec(
            "cognition.project_executions",
            1,
            "cognition",
            _DEEP_PROFILES,
            _check_project_executions,
        ),
        IntegrityCheckSpec(
            "cognition.goal_governance",
            1,
            "cognition",
            _DEEP_PROFILES,
            _check_goal_governance,
        ),
        IntegrityCheckSpec(
            "cognition.metacognition",
            1,
            "cognition",
            _DEEP_PROFILES,
            _check_metacognition,
        ),
        IntegrityCheckSpec(
            "cognition.motivation", 1, "cognition", _DEEP_PROFILES, _check_motivation
        ),
        IntegrityCheckSpec(
            "cognition.autonomous_projects",
            1,
            "cognition",
            _DEEP_PROFILES,
            _check_autonomous_projects,
        ),
        IntegrityCheckSpec("cognition.research", 1, "cognition", _DEEP_PROFILES, _check_research),
        IntegrityCheckSpec(
            "cognition.self_model", 1, "cognition", _DEEP_PROFILES, _check_self_model
        ),
        IntegrityCheckSpec(
            "cognition.self_modification",
            1,
            "cognition",
            _DEEP_PROFILES,
            _check_self_modification,
        ),
        IntegrityCheckSpec("cognition.thought", 2, "cognition", _DEEP_PROFILES, _check_thought),
        IntegrityCheckSpec("model.ledger", 1, "model", _DEEP_PROFILES, _check_model_ledger),
        IntegrityCheckSpec("model.resources", 1, "model", _DEEP_PROFILES, _check_model_resources),
        IntegrityCheckSpec(
            "model.embedding_resources",
            1,
            "model",
            _DEEP_PROFILES,
            _check_embedding_resources,
        ),
        IntegrityCheckSpec(
            "knowledge.common", 2, "knowledge", _DEEP_PROFILES, _check_common_knowledge
        ),
    )


def _required_row(cursor: _BudgetedCursor) -> Any:
    row = cursor.fetchone()
    if row is None:
        raise IntegrityError("integrity query returned no row")
    return row


def _durable_int(value: object, message: str) -> int:
    try:
        return strict_int(value)
    except (TypeError, ValueError) as error:
        raise IntegrityError(message) from error


def _verify_core_provenance(context: IntegrityContext) -> Mapping[str, int]:
    # Keep this facade lookup dynamic: existing audit tests and integrations may
    # replace the action allowlist to prove unexpected records fail closed.
    return _verify_core_provenance_impl(context, core_audit_actions=_CORE_AUDIT_ACTIONS)


def _check_actions(context: IntegrityContext) -> object:
    from .actions import ActionLedger

    details = ActionLedger(context.database).verify_integrity(context.subject_id)
    return {**details, **_verify_core_provenance(context)}


def _check_mind(context: IntegrityContext) -> object:
    from noyra.mind.engine import MindEngine

    return MindEngine(context.database).verify_integrity(context.subject_id)


def _check_memory_blocks(context: IntegrityContext) -> object:
    from noyra.mind.blocks import MemoryBlockStore

    return MemoryBlockStore(context.database).verify_integrity(context.subject_id)


def _check_entities(context: IntegrityContext) -> object:
    from noyra.mind.entities import EntityStore

    return EntityStore(context.database).verify_integrity(context.subject_id)


def _check_memory_lifecycle(context: IntegrityContext) -> object:
    from noyra.cognition.memory_rounds import MemoryIntegrationRounds
    from noyra.mind.memory import MemoryStore

    rounds = MemoryIntegrationRounds(context.database, context.subject_id)
    with context.database.read_transaction() as connection:
        rounds.verify_connection(connection)
    return MemoryStore(context.database).verify_lifecycle_integrity(context.subject_id)


def _check_memory_embeddings(context: IntegrityContext) -> object:
    from noyra.mind.retrieval import MemoryEmbeddingIndex

    index = object.__new__(MemoryEmbeddingIndex)
    index.database = context.database
    index.provider = cast(Any, None)
    index.clock = utc_now
    return index.verify_integrity(context.subject_id)


def _check_sleep(context: IntegrityContext) -> object:
    from noyra.sleep.integrity import SleepIntegrity

    return SleepIntegrity(context.database).verify(context.subject_id)


def _check_interaction(context: IntegrityContext) -> object:
    from noyra.interaction.integrity import InteractionIntegrity

    return InteractionIntegrity(context.database).verify(context.subject_id)


def _read_bounded_file(
    path: Path,
    context: IntegrityContext,
    *,
    maximum: int | None = None,
    oversize_is_corruption: bool = False,
) -> bytes:
    context.checkpoint()
    value_limit = context.limits.max_value_bytes
    if maximum is not None:
        value_limit = min(value_limit, max(1, maximum))
    remaining = context.limits.max_bytes_per_check - context.budget.external_bytes
    if remaining <= 0:
        raise _IntegrityBudgetExceeded("byte_limit")
    read_limit = min(value_limit, remaining)
    context.budget.consume_file_entry()
    with path.open("rb") as stream:
        raw = stream.read(read_limit + 1)
    if len(raw) > read_limit:
        if read_limit < value_limit:
            raise _IntegrityBudgetExceeded("byte_limit")
        if oversize_is_corruption:
            raise IntegrityError("integrity secret file has an invalid size")
        raise _IntegrityBudgetExceeded("value_byte_limit")
    context.budget.consume_bytes(len(raw))
    return raw


def _check_capability(context: IntegrityContext) -> object:
    from noyra.capability.integrity import CapabilityIntegrity

    return CapabilityIntegrity(context.database).verify(context.subject_id)


def _check_wallet(context: IntegrityContext) -> object:
    from noyra.wallet import (
        WalletEconomyStore,
        WalletPaymentExecutionEngine,
        WalletRewardWorkflow,
        WalletStore,
    )

    details = WalletStore(context.database).verify_integrity(context.subject_id)
    details.update(WalletEconomyStore(context.database).verify_integrity(context.subject_id))
    details.update(
        WalletPaymentExecutionEngine.verify_database_integrity(context.database, context.subject_id)
    )
    details.update(WalletRewardWorkflow(context.database).verify_integrity(context.subject_id))
    return details


def _check_world(context: IntegrityContext) -> object:
    from noyra.world.integrity import WorldIntegrity

    return WorldIntegrity(
        context.database,
        observation_archive_root=context.layout.subject / "cold",
        archive_max_object_bytes=context.limits.max_value_bytes,
        archive_max_total_bytes=context.limits.max_bytes_per_check,
        archive_checkpoint=context.checkpoint,
        archive_consume_bytes=context.budget.consume_bytes,
    ).verify(context.subject_id)


def _check_outcomes(context: IntegrityContext) -> object:
    from noyra.learning.outcomes import OutcomeEvaluator

    return OutcomeEvaluator(context.database, context.subject_id).verify_integrity()


def _blank_subject_instance(cls: type[Any], context: IntegrityContext) -> Any:
    instance = object.__new__(cls)
    instance.database = context.database
    instance.subject_id = context.subject_id
    return instance


def _check_consciousness(context: IntegrityContext) -> object:
    from noyra.cognition.consciousness import ConsciousnessFrameStore

    return ConsciousnessFrameStore(context.database, context.subject_id).verify_integrity()


def _check_action_deliberation(context: IntegrityContext) -> object:
    from noyra.cognition.deliberation import ActionDeliberation

    return _blank_subject_instance(ActionDeliberation, context).verify_integrity()


def _check_project_executions(context: IntegrityContext) -> object:
    from noyra.cognition.execution import ProjectExecutionLedger

    return ProjectExecutionLedger(context.database, context.subject_id).verify_integrity()


def _check_goal_governance(context: IntegrityContext) -> object:
    from noyra.cognition.governance import GoalGovernance

    return _blank_subject_instance(GoalGovernance, context).verify_integrity()


def _check_metacognition(context: IntegrityContext) -> object:
    from noyra.cognition.metacognition import MetacognitiveControl

    return _blank_subject_instance(MetacognitiveControl, context).verify_integrity()


def _check_motivation(context: IntegrityContext) -> object:
    from noyra.cognition.motivation import MotivationDevelopment

    return _blank_subject_instance(MotivationDevelopment, context).verify_integrity()


def _check_autonomous_projects(context: IntegrityContext) -> object:
    from noyra.cognition.projects import AutonomousProjectManager

    return _blank_subject_instance(AutonomousProjectManager, context).verify_integrity()


def _check_research(context: IntegrityContext) -> object:
    from noyra.cognition.research import AutonomousResearch

    return _blank_subject_instance(AutonomousResearch, context).verify_integrity()


def _check_self_model(context: IntegrityContext) -> object:
    from noyra.cognition.self_model import OperationalSelfModel

    return _blank_subject_instance(OperationalSelfModel, context).verify_integrity()


def _check_self_modification(context: IntegrityContext) -> object:
    from noyra.cognition.self_modification import ControlledSelfModification

    return _blank_subject_instance(ControlledSelfModification, context).verify_integrity()


def _check_thought(context: IntegrityContext) -> object:
    from noyra.cognition.thought import IntrinsicThought

    return _blank_subject_instance(IntrinsicThought, context).verify_integrity()


def _check_model_ledger(context: IntegrityContext) -> Mapping[str, Any]:
    from noyra.core.payload_codec import decompress_text
    from noyra.model.ledger import ATTEMPT_STATES, ModelLedger

    calls = context.connection.execute(
        "SELECT * FROM model_calls WHERE subject_id = ?", (context.subject_id,)
    )
    attempts = context.connection.execute(
        "SELECT a.* FROM model_attempts a WHERE a.subject_id = ?", (context.subject_id,)
    )
    call_records: dict[str, Any] = {}
    for row in calls:
        call_id = str(row["call_id"])
        raw_request = row["request_json"]
        if raw_request is not None and not isinstance(raw_request, str):
            raise IntegrityError(f"model request payload is invalid: {call_id}")
        raw_response = row["response_json"]
        if raw_response is not None and not isinstance(raw_response, str):
            raise IntegrityError(f"model response payload is invalid: {call_id}")
        try:
            request_json = decompress_text(raw_request)
            request = strict_json_loads(request_json) if request_json else None
        except (IntegrityError, PayloadLimitError):
            raise
        except (UnicodeError, ValueError, TypeError) as error:
            raise IntegrityError(f"model request payload is invalid: {call_id}") from error
        if request is not None and (
            not isinstance(request, dict) or content_hash(request) != row["request_hash"]
        ):
            raise IntegrityError(f"model request integrity failure: {call_id}")
        try:
            call_record = ModelLedger._call_from_row(row)
        except IntegrityError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise IntegrityError(f"model call durable state is invalid: {call_id}") from error
        call_records[call_id] = call_record
    attempts_by_call: dict[str, list[Any]] = {}
    for row in attempts:
        attempt_id = str(row["attempt_id"])
        if row["status"] not in ATTEMPT_STATES:
            raise IntegrityError("model attempt ownership or status is invalid")
        try:
            attempt_record = ModelLedger._attempt_from_row(row)
        except IntegrityError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise IntegrityError(f"model attempt durable state is invalid: {attempt_id}") from error
        if attempt_record.call_id not in call_records:
            raise IntegrityError("model attempt ownership or status is invalid")
        attempts_by_call.setdefault(attempt_record.call_id, []).append(attempt_record)

    for call_id, call_record in call_records.items():
        call_attempts = sorted(
            attempts_by_call.get(call_id, ()), key=lambda item: item.attempt_number
        )
        numbers = [attempt.attempt_number for attempt in call_attempts]
        if numbers != list(range(1, len(call_attempts) + 1)):
            raise IntegrityError(f"model attempt sequence is invalid: {call_id}")
        active = [
            attempt for attempt in call_attempts if attempt.status in {"authorized", "executing"}
        ]
        if len(active) > 1 or (active and active[0] is not call_attempts[-1]):
            raise IntegrityError(f"model attempt lifecycle is invalid: {call_id}")
        if active and call_record.status != "executing":
            raise IntegrityError(f"model call-attempt state is invalid: {call_id}")
        if call_record.status == "executing" and not call_attempts:
            raise IntegrityError(f"executing model call has no attempt: {call_id}")

    return {
        "model_calls": len(call_records),
        "model_attempts": sum(len(items) for items in attempts_by_call.values()),
    }


def _check_model_resources(context: IntegrityContext) -> object:
    from noyra.model.resource_store import CognitiveResourceStore

    store = object.__new__(CognitiveResourceStore)
    store.database = context.database
    store.secret_dir = (context.layout.root / "secrets" / "models").resolve()
    details = store.verify_integrity(context.subject_id)
    routing_details = store.verify_routing_integrity(context.subject_id)
    rows = context.connection.execute(
        "SELECT * FROM cognitive_resource_keys WHERE subject_id = ? AND status != 'revoked'",
        (context.subject_id,),
    )
    verified_secrets = 0
    for row in rows:
        context.checkpoint()
        try:
            path = store._secret_path(str(row["key_reference"]))
        except ValueError as error:
            raise IntegrityError("model resource secret reference is invalid") from error
        raw = _read_bounded_file(path, context)
        try:
            value = raw.decode("utf-8")
        except UnicodeError as error:
            raise IntegrityError("model resource secret is invalid") from error
        if content_hash({"api_key": value}) != row["key_fingerprint"]:
            raise IntegrityError("model resource secret fingerprint mismatch")
        verified_secrets += 1
    return {**details, **routing_details, "verified_secrets": verified_secrets}


def _check_embedding_resources(context: IntegrityContext) -> Mapping[str, Any]:
    from pydantic import SecretStr

    from noyra.model.embedding import EmbeddingSettings
    from noyra.model.embedding_ledger import EmbeddingLedger
    from noyra.model.embedding_resources import EmbeddingResourceStore

    store = object.__new__(EmbeddingResourceStore)
    store.database = context.database
    store.secret_dir = (context.layout.root / "secrets" / "embedding").resolve()
    rows = context.connection.execute(
        "SELECT * FROM embedding_resources WHERE subject_id = ? "
        "ORDER BY created_at DESC, config_id DESC",
        (context.subject_id,),
    )
    verified_secrets = 0
    resource_count = 0
    for row in rows:
        context.checkpoint()
        record = store._from_row(row)
        resource_count += 1
        if record.status == "revoked":
            continue
        path = store._secret_path(record.config_id)
        raw = _read_bounded_file(path, context)
        try:
            value = raw.decode("utf-8")
        except UnicodeError as error:
            raise IntegrityError("embedding resource secret is invalid") from error
        if content_hash({"api_key": value}) != record.key_fingerprint:
            raise IntegrityError("embedding resource secret fingerprint mismatch")
        settings = EmbeddingSettings(
            base_url=record.base_url,
            model=record.model,
            api_key=SecretStr(value),
            dimensions=record.dimensions,
            observed_dimensions=record.observed_dimensions,
            timeout_seconds=record.timeout_seconds,
            resource_id=record.config_id,
            daily_call_limit=record.daily_call_limit,
            daily_token_limit=record.daily_token_limit,
            daily_cost_limit_microusd=record.daily_cost_limit_microusd,
            input_cost_microusd_per_million=record.input_cost_microusd_per_million,
            circuit_failure_threshold=record.circuit_failure_threshold,
            circuit_cooldown_seconds=record.circuit_cooldown_seconds,
        )
        if record.config_hash != settings.configuration_fingerprint:
            raise IntegrityError("embedding resource configuration fingerprint mismatch")
        verified_secrets += 1
    ledger_details = EmbeddingLedger(context.database).verify_integrity(
        context.subject_id,
        connection=context.connection,
    )
    return {
        "embedding_resources": resource_count,
        "verified_secrets": verified_secrets,
        **ledger_details,
    }


_integrity_core_checks = importlib.import_module(".integrity_core_checks", __package__)

_check_sqlite = _integrity_core_checks._check_sqlite
_check_schema_contract = _integrity_core_checks._check_schema_contract
_check_evidence_counts = _integrity_core_checks._check_evidence_counts
_check_provider_health = _integrity_core_checks._check_provider_health
_check_retention_runs = _integrity_core_checks._check_retention_runs
_check_foreign_keys = _integrity_core_checks._check_foreign_keys
_check_identity_continuity = _integrity_core_checks._check_identity_continuity
_check_event_chain_tail = _integrity_core_checks._check_event_chain_tail
_check_event_payloads = _integrity_core_checks._check_event_payloads
_check_event_chain = _integrity_core_checks._check_event_chain
_check_snapshot_archives = _integrity_core_checks._check_snapshot_archives
_check_causal_order = _integrity_core_checks._check_causal_order
_check_storage_boundary = _integrity_core_checks._check_storage_boundary
_bounded_tree_size = _integrity_core_checks._bounded_tree_size
os = _integrity_core_checks.os


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    atomic_json(path, payload)


def _read_hashed_json(path: Path) -> object | None:
    return read_evidence(path).payload


def __getattr__(name: str) -> Any:
    if name == "IntegrityRegistry":
        from .integrity_registry import IntegrityRegistry

        return IntegrityRegistry
    if name == "IntegrityRuntimeController":
        from .integrity_runtime import IntegrityRuntimeController

        return IntegrityRuntimeController
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), "IntegrityRegistry", "IntegrityRuntimeController"})
