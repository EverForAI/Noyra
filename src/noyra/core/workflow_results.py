"""Shared, conservative classification for durable workflow results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ResultKind = Literal["waiting", "no_change", "failed", "unverified"]

# Match complete suffixes, never arbitrary substrings. These are operational
# results, not provider outcomes or authorization to create another request.
WAIT_SUFFIXES = (
    "waiting_reconciliation",
    "waiting_previous_context",
    "waiting",
    "waited",
    "wait",
    "in_progress",
    "target_not_due",
    "context_changed",
    "context_unavailable",
    "budget_exhausted",
    "daily_retry_limit",
    "cooldown",
)
NO_CHANGE_SUFFIXES = ("no_change", "unchanged", "no_results", "replayed", "target_expired")
FAILURE_SUFFIXES = ("model_failed", "failed", "rejected", "target_missing", "target_invalid")
# Unlike the suffixes, these are whole codes. A project control snapshot
# describes why no work ran, not a fresh review or delivery receipt.
EXPLICIT_WAIT_RESULTS = frozenset(
    {
        "cognition_inactive",
        "cognition_interrupted",
        "waiting_daily_quota",
        "waiting_budget",
        "review_backoff",
        "review_retry_limit",
        "awaiting_reconciliation",
        "waiting_dependencies",
        "help_pending_route",
        "help_waiting_reply",
        "help_delivery_pending",
        "help_delivery_unknown",
        "help_public_summary_requires_review",
        "interaction_relationship_review_required",
        "memory_integration_legacy_recovery_required",
        "motivation_development_source_changed",
        "expression_unknown",
        "assistance_unknown",
        "expression_executing",
        "assistance_executing",
    }
)


@dataclass(frozen=True)
class ResultSemantics:
    """Separate workflow completion, evidence gain, waiting and learning eligibility."""

    kind: ResultKind
    state_changed: bool = False
    evidence_gain: bool = False
    wait_reason: str | None = None
    learning_eligible: bool = False
    goal_progress: bool = False
    did_execute: bool = False


def cycle_result_kind(result: str) -> ResultKind:
    if result in EXPLICIT_WAIT_RESULTS:
        return "waiting"
    if result in {"outcome_failure", "world_observation_too_large"}:
        return "failed"
    if result in {"self_model_recovered", "interaction_private_input_withdrawn"}:
        return "no_change"
    if any(result.endswith("_" + suffix) for suffix in WAIT_SUFFIXES):
        return "waiting"
    if any(result.endswith("_" + suffix) for suffix in NO_CHANGE_SUFFIXES):
        return "no_change"
    if any(result.endswith("_" + suffix) for suffix in FAILURE_SUFFIXES):
        return "failed"
    return "unverified"


_STATE_CHANGE_RESULTS = {
    "cognition_committed",
    "world_observation_recorded",
    "interaction_accepted",
    "interaction_rejected",
    "interaction_silent",
    "interaction_deferred",
    "interaction_proposal_rejected",
    "autonomous_project_phase_succeeded",
    "autonomous_project_phase_blocked",
    "autonomous_project_phase_failed",
    "autonomous_project_deadline_expired",
    "autonomous_project_activate",
    "autonomous_project_continue",
    "autonomous_project_complete_phase",
    "autonomous_project_scale_down",
    "autonomous_project_pause",
    "autonomous_project_abandon",
    "autonomous_project_request_help",
    "autonomous_project_planned",
    "autonomous_project_active",
    "autonomous_project_paused",
    "autonomous_project_blocked",
    "autonomous_project_completed",
    "autonomous_project_abandoned",
    "assistance_succeeded",
    "assistance_failed",
    "assistance_cancelled",
    "assistance_reply_failed",
    "assistance_publication_declined",
    "assistance_reply_considered",
    "assistance_published",
    "genesis_cycle_committed",
    "genesis_completed",
    "genesis_ready_for_sleep",
    "genesis_sleep_requested",
    "metacognitive_sleep_requested",
    "goal_governance_committed",
    "goal_governance_rejected",
    "epistemic_review_legacy_result_held",
    "epistemic_review_rejected",
    "action_deliberation_observed",
    "action_deliberation_unchanged",
    "action_deliberation_failed",
    "action_deliberation_outcome_unavailable",
    "epistemic_review_no_change",
    "action_deliberation_rejected",
    "relationship_social_rejected",
    "relationship_social_contact",
    "relationship_social_request_help",
    "relationship_social_respect_distance",
    "intrinsic_thought_rejected",
    "intrinsic_thought_reflect",
    "intrinsic_thought_reframe",
    "intrinsic_thought_defer",
    "intrinsic_thought_resolve",
    "intrinsic_thought_abandon",
    "research_rejected",
    "motivation_development_no_change",
    "motivation_development_rejected",
    "self_model_rejected",
    "memory_consolidation_committed",
    "memory_consolidation_no_change",
    "memory_integration_rejected",
    "memory_integration_committed",
    "motivation_development_committed",
    "epistemic_review_committed",
    "self_modification_applied",
    "self_modification_simulated",
    "self_modification_accepted",
    "self_modification_rolled_back",
    "self_modification_expired",
    "self_modification_rejected",
    "embedding_maintenance_committed",
    "self_model_committed",
    "expression_published",
    "expression_queued",
    "expression_withdrawn",
    "expression_review_failed",
    "expression_succeeded",
    "expression_failed",
    "expression_cancelled",
    "expression_rejected",
    "expression_declined",
    "expression_recovered",
    "sleep_reflection_committed",
    "migration_committed",
    "observation_rejected_by_supervisor",
    "observation_rejected_after_model_failures",
}
# A closed round or a recorded decision can coexist with a wait. Do not
# include context fences that may only re-read an existing quarantine, or
# cached assistance action statuses (unlike expression's terminal receipt).
_COMMITTED_WAIT_RESULTS = {
    "research_waited",
    "memory_integration_waited",
    "expression_wait",
    "expression_unknown",
    "memory_integration_context_changed",
    "autonomous_project_wait",
    "autonomous_project_phase_waited",
    "assistance_reply_untrusted_wait",
    "action_deliberation_waited",
    "relationship_social_wait",
}
_EVIDENCE_GAIN_RESULTS = {
    "world_observation_recorded",
    "cognition_committed",
    "genesis_cycle_committed",
    "epistemic_review_committed",
    "action_deliberation_observed",
}


_EVALUATION_RESULTS: dict[str, tuple[bool, bool, bool]] = {
    # The last flag reports the existing goal metric, not independent acceptance.
    "progress": (True, True, True),
    "informative": (True, True, False),
    "no_change": (False, True, False),
    "failure": (False, True, False),
    # Unknown evaluations may update the learner's inconclusive counter, but
    # never count as evidence gain or goal progress.
    "unknown": (False, True, False),
}


def result_semantics(result: str) -> ResultSemantics:
    """Classify known terminal outcomes without treating arbitrary strings as success."""
    kind = cycle_result_kind(result)
    if kind == "waiting":
        committed = result in _COMMITTED_WAIT_RESULTS
        return ResultSemantics(
            kind=kind,
            state_changed=committed,
            wait_reason=result,
            did_execute=committed,
        )

    if result.startswith("outcome_"):
        outcome = _EVALUATION_RESULTS.get(result.removeprefix("outcome_"))
        if outcome is not None:
            evidence_gain, learning_eligible, goal_progress = outcome
            return ResultSemantics(
                kind=kind,
                state_changed=True,
                evidence_gain=evidence_gain,
                learning_eligible=learning_eligible,
                goal_progress=goal_progress,
                did_execute=True,
            )

    if result in {"research_accepted", "research_no_results", "research_failed"}:
        # The research run is durably recorded, but only a separately committed
        # goal evaluation can establish evidence gain or learning eligibility.
        return ResultSemantics(kind=kind, state_changed=True, did_execute=True)

    if result in {"world_fetch_failed", "world_observation_too_large"}:
        # The attempt consumed a turn. Poll/fatigue bookkeeping is not a new
        # observation or a completed cognition step; preserve failure backoff.
        return ResultSemantics(kind=kind, did_execute=True)

    if result in _STATE_CHANGE_RESULTS:
        return ResultSemantics(
            kind=kind,
            state_changed=True,
            evidence_gain=result in _EVIDENCE_GAIN_RESULTS,
            did_execute=True,
        )

    return ResultSemantics(kind=kind)
