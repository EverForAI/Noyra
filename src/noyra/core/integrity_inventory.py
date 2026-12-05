"""Default integrity check registrations and profile memberships."""

from __future__ import annotations

from .integrity_contracts import IntegrityCheckSpec, IntegrityProfile

_STARTUP_PROFILES: frozenset[IntegrityProfile] = frozenset(
    {"startup_light", "periodic_deep", "manual"}
)
_DEEP_PROFILES: frozenset[IntegrityProfile] = frozenset({"periodic_deep", "manual"})


def _default_checks() -> tuple[IntegrityCheckSpec, ...]:
    # Resolve runners at construction time through the established compatibility bindings.
    from . import integrity as checks

    return (
        IntegrityCheckSpec(
            "core.schema_contract",
            1,
            "core",
            checks._STARTUP_PROFILES,
            checks._check_schema_contract,
            "light",
        ),
        IntegrityCheckSpec(
            "core.sqlite_quick_check",
            1,
            "core",
            checks._STARTUP_PROFILES,
            checks._check_sqlite,
            "light",
        ),
        IntegrityCheckSpec(
            "core.foreign_keys",
            1,
            "core",
            checks._STARTUP_PROFILES,
            checks._check_foreign_keys,
            "light",
        ),
        IntegrityCheckSpec(
            "core.identity_continuity",
            2,
            "core",
            checks._STARTUP_PROFILES,
            checks._check_identity_continuity,
            "light",
        ),
        IntegrityCheckSpec(
            "core.event_chain_tail",
            1,
            "core",
            checks._STARTUP_PROFILES,
            checks._check_event_chain_tail,
            "light",
        ),
        IntegrityCheckSpec(
            "core.event_payloads", 1, "core", checks._DEEP_PROFILES, checks._check_event_payloads
        ),
        IntegrityCheckSpec(
            "core.event_chain", 1, "core", checks._DEEP_PROFILES, checks._check_event_chain
        ),
        IntegrityCheckSpec(
            "core.snapshot_archives",
            1,
            "core",
            checks._DEEP_PROFILES,
            checks._check_snapshot_archives,
        ),
        IntegrityCheckSpec(
            "core.archive_dead_letter",
            2,
            "core",
            checks._DEEP_PROFILES,
            checks._check_archive_dead_letter,
        ),
        IntegrityCheckSpec(
            "core.event_causal_order", 1, "core", checks._DEEP_PROFILES, checks._check_causal_order
        ),
        IntegrityCheckSpec(
            "core.storage_boundary",
            1,
            "core",
            checks._DEEP_PROFILES,
            checks._check_storage_boundary,
        ),
        IntegrityCheckSpec(
            "core.evidence_counts", 1, "core", checks._DEEP_PROFILES, checks._check_evidence_counts
        ),
        IntegrityCheckSpec("core.actions", 1, "core", checks._DEEP_PROFILES, checks._check_actions),
        IntegrityCheckSpec(
            "operations.provider_health",
            1,
            "operations",
            checks._DEEP_PROFILES,
            checks._check_provider_health,
        ),
        IntegrityCheckSpec(
            "operations.retention",
            3,
            "operations",
            checks._DEEP_PROFILES,
            checks._check_retention_runs,
        ),
        IntegrityCheckSpec("mind.state", 2, "mind", checks._DEEP_PROFILES, checks._check_mind),
        IntegrityCheckSpec(
            "mind.memory_blocks", 1, "mind", checks._DEEP_PROFILES, checks._check_memory_blocks
        ),
        IntegrityCheckSpec(
            "mind.entities", 1, "mind", checks._DEEP_PROFILES, checks._check_entities
        ),
        IntegrityCheckSpec(
            "mind.memory_lifecycle",
            1,
            "mind",
            checks._DEEP_PROFILES,
            checks._check_memory_lifecycle,
        ),
        IntegrityCheckSpec(
            "mind.memory_embeddings",
            1,
            "mind",
            checks._DEEP_PROFILES,
            checks._check_memory_embeddings,
        ),
        IntegrityCheckSpec("sleep.state", 1, "sleep", checks._DEEP_PROFILES, checks._check_sleep),
        IntegrityCheckSpec(
            "interaction.state", 2, "interaction", checks._DEEP_PROFILES, checks._check_interaction
        ),
        IntegrityCheckSpec(
            "interaction.transport",
            1,
            "interaction",
            checks._DEEP_PROFILES,
            checks._check_transport,
        ),
        IntegrityCheckSpec(
            "capability.state", 1, "capability", checks._DEEP_PROFILES, checks._check_capability
        ),
        IntegrityCheckSpec(
            "wallet.state", 1, "wallet", checks._DEEP_PROFILES, checks._check_wallet
        ),
        IntegrityCheckSpec("world.state", 2, "world", checks._DEEP_PROFILES, checks._check_world),
        IntegrityCheckSpec(
            "learning.outcomes", 1, "learning", checks._DEEP_PROFILES, checks._check_outcomes
        ),
        IntegrityCheckSpec(
            "cognition.consciousness",
            1,
            "cognition",
            checks._DEEP_PROFILES,
            checks._check_consciousness,
        ),
        IntegrityCheckSpec(
            "cognition.action_deliberation",
            1,
            "cognition",
            checks._DEEP_PROFILES,
            checks._check_action_deliberation,
        ),
        IntegrityCheckSpec(
            "cognition.project_executions",
            1,
            "cognition",
            checks._DEEP_PROFILES,
            checks._check_project_executions,
        ),
        IntegrityCheckSpec(
            "cognition.goal_governance",
            1,
            "cognition",
            checks._DEEP_PROFILES,
            checks._check_goal_governance,
        ),
        IntegrityCheckSpec(
            "cognition.metacognition",
            1,
            "cognition",
            checks._DEEP_PROFILES,
            checks._check_metacognition,
        ),
        IntegrityCheckSpec(
            "cognition.motivation", 1, "cognition", checks._DEEP_PROFILES, checks._check_motivation
        ),
        IntegrityCheckSpec(
            "cognition.autonomous_projects",
            1,
            "cognition",
            checks._DEEP_PROFILES,
            checks._check_autonomous_projects,
        ),
        IntegrityCheckSpec(
            "cognition.research", 1, "cognition", checks._DEEP_PROFILES, checks._check_research
        ),
        IntegrityCheckSpec(
            "cognition.self_model", 1, "cognition", checks._DEEP_PROFILES, checks._check_self_model
        ),
        IntegrityCheckSpec(
            "cognition.self_modification",
            1,
            "cognition",
            checks._DEEP_PROFILES,
            checks._check_self_modification,
        ),
        IntegrityCheckSpec(
            "cognition.thought", 2, "cognition", checks._DEEP_PROFILES, checks._check_thought
        ),
        IntegrityCheckSpec(
            "model.ledger", 1, "model", checks._DEEP_PROFILES, checks._check_model_ledger
        ),
        IntegrityCheckSpec(
            "model.resources", 1, "model", checks._DEEP_PROFILES, checks._check_model_resources
        ),
        IntegrityCheckSpec(
            "model.embedding_resources",
            1,
            "model",
            checks._DEEP_PROFILES,
            checks._check_embedding_resources,
        ),
        IntegrityCheckSpec(
            "knowledge.common",
            2,
            "knowledge",
            checks._DEEP_PROFILES,
            checks._check_common_knowledge,
        ),
    )
