from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from noyra.cognition.motivation import MotivationDevelopment
from noyra.cognition.types import MotivationDevelopmentProposal
from noyra.core import SubjectKernel
from noyra.core.types import canonical_json, content_hash, new_id
from noyra.interaction import PublicProjection


def test_cognitive_activity_summary_is_evidence_backed_and_subject_scoped(tmp_path: Path) -> None:
    kernel = SubjectKernel(tmp_path / "noyra.sqlite3", "activity-subject", content_hash("activity"))
    try:
        now = datetime(2026, 12, 20, tzinfo=UTC)
        call_id = new_id("model-call")
        proposal = MotivationDevelopmentProposal.model_validate(
            {
                "summary": "fixture interpretation",
                "values": (),
                "mission": {
                    "disposition": "none",
                    "horizon": "open",
                    "commitment": 0.0,
                    "confidence": 0.0,
                },
                "interest_trajectories": (
                    {
                        "topic_id": "topic-a",
                        "disposition": "sustain",
                        "interpretation": "The question remains unresolved.",
                        "what_would_change": "Independent evidence contradicts it.",
                        "confidence": 0.8,
                    },
                ),
            }
        )
        proposal_payload = proposal.model_dump(mode="json")
        proposal_json = canonical_json(proposal_payload)
        proposal_hash = content_hash(proposal_payload)
        review_created_at = "2026-12-19T00:00:00+00:00"
        review_state_hash = MotivationDevelopment._review_hash(
            call_id,
            "committed",
            proposal.summary,
            "source",
            proposal_hash,
            (),
            (),
            review_created_at,
        )
        with kernel.database.transaction() as connection:
            connection.execute(
                "INSERT INTO model_calls("
                "call_id, subject_id, provider, model, purpose, request_hash, "
                "idempotency_key, status, usage_estimated, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    call_id,
                    kernel.subject_id,
                    "test",
                    "test",
                    "research",
                    "hash",
                    call_id,
                    "succeeded",
                    1,
                    review_created_at,
                ),
            )
            connection.execute(
                "INSERT INTO research_topics("
                "topic_id, subject_id, fingerprint, question, normalized_question, "
                "status, maturity, novelty, testability, information_gain, resource_cost, "
                "conflict_score, source_count, hypothesis_count, current_revision, "
                "state_hash, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "topic-a",
                    kernel.subject_id,
                    "fingerprint-a",
                    "Why does it work?",
                    "why does it work?",
                    "active",
                    0.7,
                    0.4,
                    0.8,
                    0.6,
                    0.2,
                    0.1,
                    2,
                    1,
                    1,
                    "state",
                    "2026-12-18T00:00:00+00:00",
                    review_created_at,
                ),
            )
            connection.execute(
                "INSERT INTO research_search_runs("
                "research_id, subject_id, planner_call_id, goal_id, idempotency_key, status, "
                "initial_method, final_method, provider_config_id, query_hash, result_count, "
                "accepted_source_ids_json, rounds_json, plan_json, plan_hash, state_hash, "
                "created_at, completed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "research-a",
                    kernel.subject_id,
                    call_id,
                    None,
                    "research-a",
                    "accepted",
                    "api",
                    "browser",
                    None,
                    "query",
                    4,
                    canonical_json(["source-1", "source-2"]),
                    "[]",
                    "{}",
                    "plan",
                    "state",
                    review_created_at,
                    "2026-12-19T00:01:00+00:00",
                ),
            )
            connection.execute(
                "INSERT INTO motivation_reviews("
                "review_id, subject_id, model_call_id, idempotency_key, status, summary, "
                "source_state_hash, proposal_json, proposal_hash, changed_value_ids_json, "
                "changed_mission_ids_json, state_hash, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "review-a",
                    kernel.subject_id,
                    call_id,
                    "review-a",
                    "committed",
                    proposal.summary,
                    "source",
                    proposal_json,
                    proposal_hash,
                    "[]",
                    "[]",
                    review_state_hash,
                    review_created_at,
                ),
            )
        response = {"content": proposal_json}
        with kernel.database.transaction() as connection:
            connection.execute(
                "UPDATE model_calls SET response_json=?, response_hash=? WHERE call_id=?",
                (canonical_json(response), content_hash(response), call_id),
            )
        summary = PublicProjection(kernel.database).cognitive_activity_summary(
            kernel.subject_id, window_days=30, now=now
        )
        assert summary["schema"] == "CognitiveActivitySummaryV1"
        assert [row["topic_id"] for row in summary["current_research_topics"]] == ["topic-a"]
        assert summary["research_activity"]["accepted_source_count"] == 2
        assert summary["research_activity"]["analyzed_observations"] == 0
        assert summary["recent_interest_changes"][0]["disposition"] == "sustain"
        assert summary["recent_interest_changes"][0]["evidence_assessment"] == (
            "insufficient_evidence"
        )
        assert summary["recent_interest_changes"][0]["review_of_review_id"] is None
        assert summary["interest_behavior_feedback"][0]["behavior_state"] == (
            "insufficient_linked_goal_evidence"
        )
        assert summary["topic_lifecycle"]["evidence_state"] == "sufficient"
        assert summary["interpretation_policy"]["non_action_is_not_disinterest"] is True
        assert "proposal_json" not in json.dumps(summary)
        with kernel.database.transaction() as connection:
            connection.execute(
                "UPDATE model_calls SET response_hash=? WHERE call_id=?",
                ("tampered-response-hash", call_id),
            )
        tampered = PublicProjection(kernel.database).cognitive_activity_summary(
            kernel.subject_id, window_days=30, now=now
        )
        assert tampered["recent_interest_changes"] == []
        assert tampered["interest_behavior_feedback"] == []
    finally:
        kernel.close()


def test_cognitive_activity_summary_reports_missing_evidence_and_bounds_window(
    tmp_path: Path,
) -> None:
    kernel = SubjectKernel(tmp_path / "noyra.sqlite3", "activity-window", content_hash("window"))
    try:
        summary = PublicProjection(kernel.database).cognitive_activity_summary(
            kernel.subject_id, window_days=999, now=datetime(2026, 12, 20, tzinfo=UTC)
        )
        assert summary["window_days"] == 365
        assert summary["research_activity"]["search_runs"] == 0
        assert summary["topic_lifecycle"]["evidence_state"] == "insufficient_evidence"
        assert summary["knowledge_revision"]["mean_resolved_brier_score"] is None
    finally:
        kernel.close()
