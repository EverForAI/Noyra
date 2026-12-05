"""Adapters that run domain-owned verifiers against the audit snapshot."""

from __future__ import annotations

from typing import Any, cast

from .integrity_contracts import IntegrityContext
from .types import utc_now


def _check_actions(context: IntegrityContext) -> object:
    from .actions import ActionLedger

    # Keep the facade's runtime provenance binding for the action allowlist.
    from .integrity import _verify_core_provenance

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
