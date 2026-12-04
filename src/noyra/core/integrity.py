from __future__ import annotations

import importlib
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import integrity_archive as _integrity_archive
from . import integrity_knowledge as _integrity_knowledge
from . import integrity_provenance as _integrity_provenance
from . import integrity_secrets as _integrity_secrets
from .errors import (
    IntegrityError,
)
from .integrity_contracts import (
    INTEGRITY_PROCESS_POLL_SECONDS as INTEGRITY_PROCESS_POLL_SECONDS,
)
from .integrity_contracts import (
    INTEGRITY_REGISTRY_VERSION as INTEGRITY_REGISTRY_VERSION,
)
from .integrity_contracts import (
    INTEGRITY_REPORT_FORMAT_VERSION as INTEGRITY_REPORT_FORMAT_VERSION,
)
from .integrity_contracts import (
    INTEGRITY_REPORT_RETENTION as INTEGRITY_REPORT_RETENTION,
)
from .integrity_contracts import (
    INTEGRITY_SHARD_RETRY_LIMIT as INTEGRITY_SHARD_RETRY_LIMIT,
)
from .integrity_contracts import (
    INTEGRITY_WATCHDOG_STATE_VERSION as INTEGRITY_WATCHDOG_STATE_VERSION,
)
from .integrity_contracts import (
    IntegrityAuditLimits as IntegrityAuditLimits,
)
from .integrity_contracts import (
    IntegrityAuditShutdown as IntegrityAuditShutdown,
)
from .integrity_contracts import (
    IntegrityCheckOutcome as IntegrityCheckOutcome,
)
from .integrity_contracts import (
    IntegrityCheckResult as IntegrityCheckResult,
)
from .integrity_contracts import (
    IntegrityCheckSpec as IntegrityCheckSpec,
)
from .integrity_contracts import (
    IntegrityContext as IntegrityContext,
)
from .integrity_contracts import (
    IntegrityFinding as IntegrityFinding,
)
from .integrity_contracts import (
    IntegrityPolicyMode as IntegrityPolicyMode,
)
from .integrity_contracts import (
    IntegrityProfile as IntegrityProfile,
)
from .integrity_contracts import (
    IntegrityReport as IntegrityReport,
)
from .integrity_contracts import (
    IntegrityRunner as IntegrityRunner,
)
from .integrity_contracts import (
    IntegritySeverity as IntegritySeverity,
)
from .integrity_contracts import (
    IntegrityStatus as IntegrityStatus,
)
from .integrity_contracts import (
    _BudgetedConnection as _BudgetedConnection,
)
from .integrity_contracts import (
    _BudgetedCursor as _BudgetedCursor,
)
from .integrity_contracts import (
    _IntegrityBudget as _IntegrityBudget,
)
from .integrity_contracts import (
    _IntegrityBudgetExceeded as _IntegrityBudgetExceeded,
)
from .integrity_contracts import (
    _is_sqlite_corruption as _is_sqlite_corruption,
)
from .integrity_contracts import (
    _ReadOnlyDatabase as _ReadOnlyDatabase,
)
from .integrity_contracts import (
    _SnapshotDatabase as _SnapshotDatabase,
)
from .integrity_evidence import atomic_json
from .integrity_evidence import read_evidence as read_evidence
from .storage import StorageLayout
from .types import (
    canonical_json,
    content_hash,
    strict_int,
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
_integrity_model_checks = importlib.import_module(".integrity_model_checks", __package__)
_check_model_ledger = _integrity_model_checks._check_model_ledger
_check_model_resources = _integrity_model_checks._check_model_resources
_check_embedding_resources = _integrity_model_checks._check_embedding_resources
_check_transport = _integrity_secrets._check_transport
if TYPE_CHECKING:
    from .integrity_registry import IntegrityRegistry as IntegrityRegistry
    from .integrity_runtime import IntegrityRuntimeController as IntegrityRuntimeController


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
