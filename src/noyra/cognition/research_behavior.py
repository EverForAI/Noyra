from __future__ import annotations

from collections.abc import Callable
from typing import Any

from noyra.core.errors import IntegrityError


def interest_behavior_since_review(
    db: Any,
    subject_id: str,
    topic_id: str,
    reviewed_at: str,
    verify_readings: Callable[[Any, str, Any], list[dict[str, Any]] | None],
    *,
    observed_until: str | None = None,
) -> dict[str, Any]:
    """Summarize integrity-verified topic research in a strict review-time interval.

    Equal-time rows are excluded because storage order does not establish causality.
    A bounded interval supports retrospective comparison without counting the same run
    as evidence for multiple consecutive motivation reviews.
    """
    if observed_until is not None and observed_until <= reviewed_at:
        return _feedback(topic_id, reviewed_at, "ambiguous_review_time_order", observed_until)
    owned = db.execute(
        "SELECT 1 FROM research_topics WHERE subject_id=? AND topic_id=?",
        (subject_id, topic_id),
    ).fetchone()
    if owned is None:
        return _feedback(topic_id, reviewed_at, "insufficient_topic_evidence", observed_until)

    linked_goal_count = int(
        db.execute(
            """SELECT COUNT(DISTINCT g.goal_id)
               FROM research_topic_links l
               JOIN goals g ON g.subject_id=l.subject_id AND g.goal_id=l.target_id
               WHERE l.subject_id=? AND l.topic_id=? AND l.link_type='goal'
                 AND l.relation='candidate_goal'
                 AND g.status IN ('active','paused','reconsidering','completed')""",
            (subject_id, topic_id),
        ).fetchone()[0]
    )
    if not linked_goal_count:
        return _feedback(topic_id, reviewed_at, "insufficient_linked_goal_evidence", observed_until)
    if linked_goal_count > 12:
        result = _feedback(topic_id, reviewed_at, "excessive_linked_goal_evidence", observed_until)
        result["linked_goal_count"] = linked_goal_count
        return result

    goals = db.execute(
        """SELECT DISTINCT g.goal_id,
                  (SELECT COUNT(DISTINCT other.topic_id)
                   FROM research_topic_links other
                   WHERE other.subject_id=l.subject_id AND other.target_id=l.target_id
                     AND other.link_type='goal' AND other.relation='candidate_goal')
                     AS linked_topic_count
           FROM research_topic_links l
           JOIN goals g ON g.subject_id=l.subject_id AND g.goal_id=l.target_id
           WHERE l.subject_id=? AND l.topic_id=? AND l.link_type='goal'
             AND l.relation='candidate_goal'
             AND g.status IN ('active','paused','reconsidering','completed')
           ORDER BY g.goal_id""",
        (subject_id, topic_id),
    ).fetchall()
    uniquely_linked = [row for row in goals if int(row["linked_topic_count"]) == 1]
    if not uniquely_linked:
        result = _feedback(
            topic_id, reviewed_at, "insufficient_topic_specific_run_evidence", observed_until
        )
        result["linked_goal_count"] = len(goals)
        return result

    goal_ids = [str(row["goal_id"]) for row in uniquely_linked]
    marks = ",".join("?" for _ in goal_ids)
    upper_clause = "" if observed_until is None else " AND created_at<?"
    parameters: tuple[Any, ...] = (
        (subject_id, *goal_ids, reviewed_at)
        if observed_until is None
        else (subject_id, *goal_ids, reviewed_at, observed_until)
    )
    sampled_runs = db.execute(
        f"""SELECT * FROM research_search_runs
            WHERE subject_id=? AND goal_id IN ({marks}) AND created_at>?{upper_clause}
            ORDER BY created_at DESC, research_id DESC LIMIT 25""",
        parameters,
    ).fetchall()
    runs_truncated = len(sampled_runs) > 24
    runs = sampled_runs[:24]

    verified_ids: list[str] = []
    unverified = 0
    receipt_runs = 0
    reading_count = 0
    for run in runs:
        try:
            readings = verify_readings(db, subject_id, run)
        except (IntegrityError, KeyError, TypeError, ValueError):
            unverified += 1
            continue
        verified_ids.append(str(run["research_id"]))
        if readings is not None:
            receipt_runs += 1
            reading_count += len(readings)

    evaluated = 0
    if verified_ids:
        run_marks = ",".join("?" for _ in verified_ids)
        evaluated = int(
            db.execute(
                """SELECT COUNT(DISTINCT source_id) FROM outcome_evaluations
                   WHERE subject_id=? AND source_type='research' AND source_id IN ("""
                + run_marks
                + ")",
                (subject_id, *verified_ids),
            ).fetchone()[0]
        )
    if evaluated:
        state = "research_outcome_evaluated"
    elif reading_count:
        state = "verified_reading_observed"
    elif verified_ids:
        state = "integrity_verified_without_reading_evidence"
    elif runs:
        state = "research_records_unverified"
    else:
        state = "no_post_review_research_observed"

    result = _feedback(topic_id, reviewed_at, state, observed_until)
    result.update(
        research_run_count=len(runs),
        research_run_sample_truncated=runs_truncated,
        integrity_verified_run_count=len(verified_ids),
        unverified_run_count=unverified,
        reading_receipt_run_count=receipt_runs,
        verified_reading_count=reading_count,
        evaluated_run_count=evaluated,
        no_action_is_not_disinterest=state == "no_post_review_research_observed",
    )
    return result


def _feedback(
    topic_id: str, reviewed_at: str, state: str, observed_until: str | None = None
) -> dict[str, Any]:
    return {
        "topic_id": topic_id,
        "reviewed_at": reviewed_at,
        "observed_until": observed_until,
        "behavior_state": state,
        "research_run_count": 0,
        "research_run_sample_truncated": False,
        "verified_reading_count": 0,
        "evaluated_run_count": 0,
        "no_action_is_not_disinterest": state == "no_post_review_research_observed",
    }
