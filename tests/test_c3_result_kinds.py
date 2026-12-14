from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from noyra.cognition import CognitionSettings, MetacognitiveControl
from noyra.cognition.metacognition import MetacognitiveDecisionRecord
from noyra.core import SubjectKernel
from noyra.core.fair_scheduling import WorkflowOutcome
from noyra.core.types import content_hash


@pytest.mark.parametrize(
    "result",
    [
        "research_waiting_reconciliation",
        "epistemic_review_waiting_reconciliation",
        "research_planner_wait",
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
    from noyra.cognition.result_kinds import cycle_result_kind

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
    (
        "result",
        "state_changed",
        "evidence_gain",
        "learning_eligible",
        "workflow_progress",
        "goal_progress",
    ),
    [
        ("outcome_progress", True, True, True, True, True),
        ("outcome_informative", True, True, True, True, False),
        ("outcome_no_change", True, False, True, True, False),
        ("outcome_failure", True, False, True, True, False),
        ("outcome_unknown", True, False, True, True, False),
        ("research_accepted", True, False, False, True, False),
        ("research_no_results", True, False, False, True, False),
        ("research_failed", True, False, False, True, False),
        ("world_observation_recorded", True, True, False, True, False),
        ("memory_integration_committed", True, False, False, True, False),
        ("goal_governance_committed", True, False, False, True, False),
        ("autonomous_project_complete_phase", True, False, False, True, False),
        ("expression_succeeded", True, False, False, True, False),
        ("epistemic_review_rejected", True, False, False, True, False),
        ("self_modification_rolled_back", True, False, False, True, False),
        ("unregistered_custom_success", False, False, False, False, False),
        ("unregistered_custom_committed", False, False, False, False, False),
    ],
)
def test_workflow_result_semantics_separate_completion_from_goal_progress(
    result: str,
    state_changed: bool,
    evidence_gain: bool,
    learning_eligible: bool,
    workflow_progress: bool,
    goal_progress: bool,
) -> None:
    outcome = WorkflowOutcome.legacy(result)
    assert outcome.state_changed is state_changed
    assert outcome.evidence_gain is evidence_gain
    assert outcome.learning_eligible is learning_eligible
    assert outcome.made_progress is workflow_progress
    assert outcome.goal_progress is goal_progress
    assert outcome.did_execute is state_changed


def test_previous_context_wait_has_a_distinct_wait_reason() -> None:
    outcome = WorkflowOutcome.legacy("motivation_development_waiting_previous_context")
    assert outcome.wait_reason == "motivation_development_waiting_previous_context"
    assert not outcome.state_changed
    assert not outcome.evidence_gain
    assert not outcome.learning_eligible


@pytest.mark.parametrize(
    "result", ["research_waited", "memory_integration_waited", "autonomous_project_wait"]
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


def test_expression_unknown_delivery_is_a_terminal_change_not_verified_progress() -> None:
    outcome = WorkflowOutcome.legacy("expression_succeeded")
    assert outcome.state_changed
    assert outcome.did_execute
    assert not outcome.evidence_gain
    assert not outcome.goal_progress
    assert not outcome.learning_eligible
    assert outcome.made_progress
