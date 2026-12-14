from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from noyra.cognition import CognitionSettings, MetacognitiveControl
from noyra.cognition.metacognition import MetacognitiveDecisionRecord
from noyra.cognition.project_control import REVIEW_WAIT_REASONS
from noyra.cognition.result_kinds import QUALITY_SQL, cycle_result_kind
from noyra.core import SubjectKernel
from noyra.core.fair_scheduling import WorkflowOutcome
from noyra.core.types import content_hash


@pytest.mark.parametrize(
    "result",
    [
        "research_waiting_reconciliation",
        "epistemic_review_waiting_reconciliation",
        "research_planner_wait",
        "metacognitive_sleep_wait",
        "research_planner_context_wait",
        "intrinsic_thought_in_progress",
        "intrinsic_thought_target_not_due",
        "relationship_social_context_changed",
        "goal_governance_budget_exhausted",
        "intrinsic_thought_budget_exhausted",
    ],
)
def test_operational_wait_is_not_failed_or_unknown_paid_work(tmp_path: Path, result: str) -> None:
    with SubjectKernel(tmp_path / "subject.sqlite3", "c3-results", content_hash("c3")) as kernel:
        kernel.boot()
        control = MetacognitiveControl(kernel.database, kernel.subject_id, CognitionSettings())
        decision = MetacognitiveDecisionRecord(
            "synthetic-decision",
            kernel.subject_id,
            "research",
            "goal",
            None,
            "synthetic",
            0.5,
            0.5,
            0.0,
            0.0,
            "2026-11-06T00:00:00+00:00",
        )
        classified = control._classify(decision, result)
        if result == "metacognitive_sleep_wait":
            assert control._classify(replace(decision, strategy="sleep"), result)[2] == "stagnant"
        assert classified[2] == "stagnant"
        assert classified[3] == result and classified[4] == 0
        # Neither a result string nor a borrowed success token attests progress.
        for strategy in (
            "think",
            "research",
            "action",
            "epistemic_review",
            "goal_review",
            "social_review",
        ):
            assert (
                control._classify(replace(decision, strategy=strategy), "research_accepted")[2]
                == "unknown"
            )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ("research_waiting_reconciliation", "waiting"),
        ("motivation_development_waiting_previous_context", "waiting"),
        ("cognition_inactive", "waiting"),
        ("cognition_interrupted", "waiting"),
        ("action_deliberation_budget_exhausted", "waiting"),
        ("epistemic_review_no_change", "no_change"),
        ("outcome_no_change", "no_change"),
        ("research_replayed", "no_change"),
        ("research_model_failed", "failed"),
        ("outcome_failure", "failed"),
        ("relationship_social_rejected", "failed"),
        ("research_accepted", "unverified"),
        ("unknown_custom_success", "unverified"),
        ("unfailed_operation", "unverified"),
        ("research_waiting_reconciliation_extra", "unverified"),
    ],
)
def test_result_categories_use_complete_statuses(result: str, expected: str) -> None:
    assert cycle_result_kind(result) == expected


def test_wait_classification_commits_once_without_changing_model_accounting(tmp_path: Path) -> None:
    from noyra.cognition.metacognition import _Candidate
    from noyra.core import EventStore

    with SubjectKernel(
        tmp_path / "subject.sqlite3", "c3-durable", content_hash("durable")
    ) as kernel:
        kernel.boot()
        control = MetacognitiveControl(kernel.database, kernel.subject_id, CognitionSettings())
        decision = control._commit_decision(
            _Candidate("research", "none", None, "synthetic", 0.5, 0.5, 0.0), 0.5, 0.0
        )
        assert (
            control.record_result("research_waiting_reconciliation")
            == "research_waiting_reconciliation"
        )
        profile = control.profiles()[0]
        assert (profile.attempts, profile.stagnant, profile.failed, profile.productive) == (
            1,
            1,
            0,
            0,
        )
        assert profile.last_outcome == "stagnant"
        # Repeating the return cannot update the completed outcome or create
        # call/attempt evidence for a provider that was never contacted.
        control.record_result("research_model_failed")
        assert control.profiles()[0] == profile
        with kernel.database.read_transaction() as c:
            assert c.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0
            assert c.execute("SELECT COUNT(*) FROM model_attempts").fetchone()[0] == 0
            row = c.execute(
                "SELECT * FROM metacognitive_outcomes WHERE decision_id=?", (decision.decision_id,)
            ).fetchone()
            assert row["outcome"] == "stagnant" and row["token_cost"] == 0
            assert row["rationale_code"] == "research_waiting_reconciliation"
        control.verify_integrity()
        EventStore(kernel.database).verify_chain(kernel.subject_id)


@pytest.mark.parametrize(
    ("result", "evidence_gain", "goal_progress"),
    [
        ("outcome_progress", True, True),
        ("outcome_informative", True, False),
        ("outcome_no_change", False, False),
        ("outcome_failure", False, False),
        ("outcome_unknown", False, False),
    ],
)
def test_evaluation_completes_even_without_goal_progress(
    result: str, evidence_gain: bool, goal_progress: bool
) -> None:
    assert WorkflowOutcome.legacy(result) == WorkflowOutcome(
        result,
        did_execute=True,
        state_changed=True,
        made_progress=True,
        evidence_gain=evidence_gain,
        goal_progress=goal_progress,
        learning_eligible=True,
    )


@pytest.mark.parametrize(
    "result",
    [
        "action_deliberation_observed",
        "cognition_committed",
        "epistemic_review_committed",
        "genesis_cycle_committed",
        "world_observation_recorded",
    ],
)
def test_evidence_is_not_a_goal_evaluation(result: str) -> None:
    assert WorkflowOutcome.legacy(result) == WorkflowOutcome(
        result, did_execute=True, state_changed=True, made_progress=True, evidence_gain=True
    )


@pytest.mark.parametrize(
    "result",
    [
        "action_deliberation_failed",
        "action_deliberation_outcome_unavailable",
        "action_deliberation_rejected",
        "action_deliberation_unchanged",
        "assistance_cancelled",
        "assistance_failed",
        "assistance_publication_declined",
        "assistance_published",
        "assistance_reply_considered",
        "assistance_reply_failed",
        "assistance_succeeded",
        "autonomous_project_abandon",
        "autonomous_project_abandoned",
        "autonomous_project_activate",
        "autonomous_project_active",
        "autonomous_project_blocked",
        "autonomous_project_complete_phase",
        "autonomous_project_completed",
        "autonomous_project_continue",
        "autonomous_project_deadline_expired",
        "autonomous_project_pause",
        "autonomous_project_paused",
        "autonomous_project_phase_blocked",
        "autonomous_project_phase_failed",
        "autonomous_project_phase_succeeded",
        "autonomous_project_planned",
        "autonomous_project_request_help",
        "autonomous_project_scale_down",
        "embedding_maintenance_committed",
        "epistemic_review_legacy_result_held",
        "epistemic_review_no_change",
        "epistemic_review_rejected",
        "expression_cancelled",
        "expression_declined",
        "expression_failed",
        "expression_published",
        "expression_queued",
        "expression_recovered",
        "expression_rejected",
        "expression_review_failed",
        "expression_succeeded",
        "expression_withdrawn",
        "genesis_completed",
        "genesis_ready_for_sleep",
        "genesis_sleep_requested",
        "goal_governance_committed",
        "goal_governance_rejected",
        "interaction_accepted",
        "interaction_deferred",
        "interaction_proposal_rejected",
        "interaction_rejected",
        "interaction_silent",
        "intrinsic_thought_abandon",
        "intrinsic_thought_defer",
        "intrinsic_thought_reflect",
        "intrinsic_thought_reframe",
        "intrinsic_thought_rejected",
        "intrinsic_thought_resolve",
        "memory_consolidation_committed",
        "memory_consolidation_no_change",
        "memory_integration_committed",
        "memory_integration_rejected",
        "metacognitive_sleep_requested",
        "migration_committed",
        "motivation_development_committed",
        "motivation_development_no_change",
        "motivation_development_rejected",
        "observation_rejected_after_model_failures",
        "observation_rejected_by_supervisor",
        "relationship_social_contact",
        "relationship_social_request_help",
        "relationship_social_respect_distance",
        "research_accepted",
        "research_failed",
        "research_no_results",
        "research_rejected",
        "self_model_committed",
        "self_model_rejected",
        "self_modification_accepted",
        "self_modification_applied",
        "self_modification_expired",
        "self_modification_rejected",
        "self_modification_rolled_back",
        "self_modification_simulated",
        "sleep_reflection_committed",
    ],
)
def test_business_receipts_advance_only_the_workflow(result: str) -> None:
    assert WorkflowOutcome.legacy(result) == WorkflowOutcome(
        result, did_execute=True, state_changed=True, made_progress=True
    )


def test_previous_context_wait_has_a_distinct_wait_reason() -> None:
    outcome = WorkflowOutcome.legacy("motivation_development_waiting_previous_context")
    assert outcome.wait_reason == "motivation_development_waiting_previous_context"
    assert not outcome.state_changed
    assert not outcome.evidence_gain
    assert not outcome.learning_eligible


@pytest.mark.parametrize(
    "result",
    [
        "research_waited",
        "memory_integration_waited",
        "autonomous_project_wait",
        "relationship_social_wait",
        "action_deliberation_waited",
        "expression_unknown",
        "expression_wait",
        "memory_integration_context_changed",
        "autonomous_project_phase_waited",
        "assistance_reply_untrusted_wait",
    ],
)
def test_committed_wait_is_both_a_wait_and_a_durable_state_change(result: str) -> None:
    outcome = WorkflowOutcome.legacy(result)
    assert outcome.wait_reason == result
    assert outcome.did_execute
    assert outcome.state_changed
    assert outcome.made_progress
    assert not outcome.evidence_gain
    assert not outcome.goal_progress
    assert not outcome.learning_eligible


@pytest.mark.parametrize(
    "result",
    [
        *sorted(REVIEW_WAIT_REASONS - {"review_due", "review_committed"}),
        "cognition_inactive",
        "cognition_interrupted",
        "genesis_sleep_wait",
        "metacognitive_sleep_wait",
        "world_poll_clock_wait",
        "world_sources_waiting",
        "assistance_reply_wait",
        "assistance_publication_wait",
        "assistance_unknown",
        "assistance_executing",
        "expression_executing",
        "expression_waiting_reconciliation",
        "memory_integration_legacy_recovery_required",
        "motivation_development_source_changed",
        "interaction_relationship_review_required",
        "interaction_model_context_changed",
        "relationship_social_context_changed",
    ],
)
def test_wait_without_terminal_receipt_yields(result: str) -> None:
    assert WorkflowOutcome.legacy(result) == WorkflowOutcome(result, wait_reason=result)


@pytest.mark.parametrize(
    "result",
    [
        "interaction_private_input_withdrawn",
        "observation_unchanged",
        "memory_consolidation_replayed",
        "memory_integration_replayed",
        "epistemic_review_replayed",
        "self_model_recovered",
        "unregistered_custom_success",
        "unregistered_custom_committed",
        "outcome_not_registered",
        "assistance_queued",
        "assistance_withdrawn",
        "review_due",
        "review_committed",
        "intrinsic_thought_committed",
        "relationship_social_committed",
        "autonomous_project_formed",
        "autonomous_project_reviewed",
        "autonomous_project_bounded",
    ],
)
def test_replays_events_unknown_results_and_control_snapshots_are_not_new_work(result: str) -> None:
    assert WorkflowOutcome.legacy(result) == WorkflowOutcome(result)


def test_historical_quality_filter_matches_live_waits_exactly() -> None:
    from noyra.core.workflow_results import EXPLICIT_WAIT_RESULTS, WAIT_SUFFIXES

    waits = EXPLICIT_WAIT_RESULTS | {f"sample_{suffix}" for suffix in WAIT_SUFFIXES}
    controls = {"outcome_failure", "research_no_results", "xwaiting_budget", "review_committed"}
    controls.update(f"{code}_extra" for code in waits)
    assert all(cycle_result_kind(code) == "waiting" for code in waits)
    assert all(cycle_result_kind(code) != "waiting" for code in controls)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE samples (rationale_code TEXT, outcome TEXT)")
        connection.executemany(
            "INSERT INTO samples VALUES (?, ?)",
            (
                (code, kind)
                for code in waits | controls
                for kind in ("productive", "failed", "stagnant", "unknown")
            ),
        )
        rows = connection.execute(
            f"SELECT rationale_code, outcome FROM samples WHERE {QUALITY_SQL}"
        )
        assert set(rows) == {
            (code, kind) for code in controls for kind in ("productive", "failed", "stagnant")
        }
