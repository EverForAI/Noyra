"""Resolve MindEngine's typed first-revision evidence without rewriting historical goals."""

from __future__ import annotations

from typing import Any

# Correlated with goals g and its first revision r. Do not treat arbitrary pairs
# as event aliases: both native causal links must belong to this exact goal.
WORLD_TRIGGER = """(
 SELECT e.event_id FROM appraisals a
 JOIN affect_transitions t ON t.appraisal_id=a.appraisal_id AND t.subject_id=a.subject_id
 JOIN events e ON e.event_id=a.event_id AND e.subject_id=a.subject_id
 JOIN observations o ON o.event_id=e.event_id AND o.subject_id=e.subject_id
 JOIN world_sources w ON w.source_id=o.source_id AND w.subject_id=o.subject_id
 WHERE a.subject_id=g.subject_id AND a.appraisal_id=json_extract(r.causal_source_ids_json,'$[0]')
 AND t.transition_id=json_extract(r.causal_source_ids_json,'$[1]')
 AND json_array_length(r.causal_source_ids_json)=2
 AND e.event_type='world_observation' AND e.source='safe_web_reader'
 AND o.status='analyzed' AND o.injection_signals_json='[]' AND w.status IN ('active','candidate')
 AND t.impulse>0 AND t.new_intensity>0 AND a.created_at=t.created_at
 AND julianday(e.observed_at)<=julianday(a.created_at)
 AND julianday(a.created_at)<=julianday(g.created_at)
 AND EXISTS (SELECT 1 FROM causal_links l WHERE l.subject_id=g.subject_id
 AND l.target_type='goal' AND l.target_id=g.goal_id AND l.source_type='appraisal'
 AND l.source_id=a.appraisal_id AND l.relation='generated_candidate')
 AND EXISTS (SELECT 1 FROM causal_links l WHERE l.subject_id=g.subject_id
 AND l.target_type='goal' AND l.target_id=g.goal_id AND l.source_type='affect_transition'
 AND l.source_id=t.transition_id AND l.relation='motivated')
)"""


def world_trigger(connection: Any, subject: str, goal_id: str) -> Any:
    """Only expose event metadata, never raw page text or the appraisal narrative."""
    return connection.execute(
        f"""SELECT e.event_id,e.event_type,e.source,e.occurred_at,e.payload_hash,e.observed_at
        FROM goals g JOIN goal_revisions r ON r.goal_id=g.goal_id AND r.revision_number=1
        JOIN events e ON e.subject_id=g.subject_id AND e.event_id={WORLD_TRIGGER}
        WHERE g.subject_id=? AND g.goal_id=? AND g.origin='self' AND g.origin_evidence='created'
        AND r.created_at=g.created_at AND r.title=g.title AND r.description=g.description
        AND r.status='candidate'""",
        (subject, goal_id),
    ).fetchone()


def pin_trigger(events: list[Any], trigger: Any) -> None:
    if trigger is not None:
        events[:] = [trigger, *(row for row in events if row["event_id"] != trigger["event_id"])][
            : max(len(events), 1)
        ]


def candidate_sources(connection: Any, subject: str) -> dict[str, int]:
    """Classify retained first revisions, not eligibility or strength of intent."""
    from collections import Counter

    from noyra.core.types import strict_json_loads

    counts: Counter[str] = Counter()
    rows = connection.execute(
        """SELECT g.goal_id,g.created_at,CASE WHEN r.created_at=g.created_at
        AND r.status='candidate' AND g.origin_evidence='created' AND r.title=g.title
        AND r.description=g.description AND length(CAST(r.causal_source_ids_json AS BLOB))<=16384
        THEN r.causal_source_ids_json END FROM goals g LEFT JOIN goal_revisions r
        ON r.goal_id=g.goal_id AND r.revision_number=1 WHERE g.subject_id=? AND g.origin='self'
        AND g.status='candidate' ORDER BY g.created_at DESC,g.goal_id LIMIT 101""",
        (subject,),
    ).fetchall()
    for goal, stamp, raw in rows[:100]:
        if not raw:
            counts["missing_or_changed_revision"] += 1
            continue
        try:
            ids = strict_json_loads(raw)
        except (ValueError, TypeError, RecursionError):
            ids = None
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 64
            or not all(isinstance(v, str) and v for v in ids)
            or len(set(ids)) != len(ids)
        ):
            counts["invalid_references"] += 1
            continue
        if any(v.startswith(("apr_", "afx_")) for v in ids):
            counts[
                "world_appraisal_affect"
                if world_trigger(connection, subject, goal)
                else "unresolved_typed_chain"
            ] += 1
            continue
        marks = ",".join("?" for _ in ids)
        events = connection.execute(
            f"""SELECT event_type,source FROM events WHERE subject_id=?
            AND julianday(observed_at)<=julianday(?) AND event_id IN ({marks})""",
            (subject, stamp, *ids),
        ).fetchall()
        if len(events) != len(ids):
            counts["unresolved_or_late_events"] += 1
        elif len(events) == 1 and tuple(events[0]) == ("intrinsic_thought_committed", "subject"):
            counts["thought_event"] += 1
        else:
            counts["direct_events"] += 1
    return dict(counts, sampled=min(100, len(rows)), more=int(len(rows) > 100))
