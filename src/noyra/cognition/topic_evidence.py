"""Private topic evidence. No actions, permission grants or writes to beliefs."""

from __future__ import annotations

from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash, strict_json_loads

from . import inquiry, topic_policy
from .research_topics import LocalReadings
from .settings import CognitionSettings


def latest_agenda(db: Any, subject: str, topic: str) -> Any:
    return db.execute(
        "SELECT a.agenda_id,a.status,a.updated_at,a.source_id FROM research_topic_links l "
        "JOIN thought_agenda_items a ON a.agenda_id=l.target_id AND a.subject_id=l.subject_id "
        "WHERE l.subject_id=? AND l.topic_id=? AND l.link_type='agenda' "
        "AND l.relation='topic_agenda' ORDER BY a.rowid DESC LIMIT 1",
        (subject, topic),
    ).fetchone()


def current_review(
    db: Any, subject: str, agenda: str, cold: LocalReadings | None = None
) -> dict[str, Any] | None:
    history = inquiry.history(db, subject, agenda)
    if not history:
        return None
    # State transitions inherit earlier judgments. A superseded premise can
    # invalidate the last comparison even if its own two anchors have not changed.
    for prior in history[:-1]:
        for event, revision in prior["revisions"].items():
            if not db.execute(
                """SELECT 1 FROM world_claim_revisions r
                JOIN world_claims c ON c.claim_id=r.claim_id AND c.subject_id=?
                 AND c.current_revision=r.revision_number AND c.status='active'
                JOIN observations o ON o.subject_id=c.subject_id AND o.event_id=?
                 AND o.observation_id=json_extract(r.evidence_observation_ids_json,'$[0]')
                JOIN world_sources s ON s.subject_id=c.subject_id AND s.source_id=o.source_id
                WHERE r.revision_id=? AND r.status='active' AND o.status='analyzed'
                 AND o.injection_signals_json='[]' AND s.status IN ('candidate','active')""",
                (subject, event, revision),
            ).fetchone():
                return None
    material = inquiry.materials(db, subject, agenda, cold)
    related_revisions = sorted(
        {
            claim["revision_id"]
            for topic in inquiry.related_materials(db, subject, agenda, cold)
            for claim in topic["claims"]
        }
    )
    if (
        history[-1]["revisions"] != {e: v["revision_id"] for e, v in material.items()}
        or history[-1].get("related_revisions", []) != related_revisions
        or history[-1].get("related_context_hash", content_hash([]))
        != inquiry.related_context_hash(db, subject, agenda, cold)
    ):
        return None
    return history[-1]


def planner_brief(
    db: Any, subject: str, goal: str, cold: LocalReadings | None = None
) -> dict[str, Any] | None:
    """A link alone cannot import a notebook into an unrelated planner."""
    if not topic_policy.available(db):
        return None
    rows = db.execute(
        """SELECT t.*,e.agenda_id,e.model_call_id FROM research_topics t
        JOIN research_topic_links l ON l.subject_id=t.subject_id AND l.topic_id=t.topic_id
        AND l.link_type='goal' AND l.relation='candidate_goal'
        JOIN goals g ON g.subject_id=l.subject_id AND g.goal_id=l.target_id AND g.origin='self'
        JOIN thought_episodes e ON e.subject_id=g.subject_id AND e.created_goal_id=g.goal_id
        JOIN research_topic_links b ON b.topic_id=t.topic_id AND b.subject_id=t.subject_id
        AND b.link_type='thought' AND b.relation='episode' AND b.target_id=e.thought_id
        WHERE t.subject_id=? AND g.goal_id=? AND g.status='active'
        AND t.status IN ('proposed','active')
        ORDER BY e.created_at DESC,e.thought_id DESC LIMIT 2""",
        (subject, goal),
    ).fetchall()
    if len(rows) != 1:
        return None
    from .topic_system import _state_hash

    row = rows[0]
    agenda = latest_agenda(db, subject, row["topic_id"])
    if not agenda or agenda[0] != row["agenda_id"] or row["state_hash"] != _state_hash(dict(row)):
        return None
    review = current_review(db, subject, agenda[0], cold)
    if not review or review["call"] != row["model_call_id"]:
        return None
    return dict(
        goal_id=goal,
        open_gap=review["next_question"],
        alternatives=[
            dict(
                statement=h["statement"],
                test_against=h["falsifier"],
                state=review["states"][h["slot"]],
            )
            for h in review["hypotheses"]
        ],
    )


class PlanBindingError(IntegrityError):
    """An otherwise verified run does not describe the linked topic goal/query."""


def recent_plans(db: Any, subject: str, goal: str) -> list[dict[str, Any]]:
    return _plan_window(db, subject, goal)[0]


def _plan_window(db: Any, subject: str, goal: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Choose the window before applying byte limits. Never backfill hidden runs."""
    from .research import AutonomousResearch

    metadata = db.execute(
        """SELECT rowid, length(CAST(rounds_json AS BLOB))<=262144
        AND length(CAST(plan_json AS BLOB))<=65536
        AND length(CAST(accepted_source_ids_json AS BLOB))<=16384 AS readable
        FROM research_search_runs WHERE subject_id=? AND goal_id=?
        AND project_id IS NULL AND phase_id IS NULL ORDER BY rowid DESC LIMIT 9""",
        (subject, goal),
    ).fetchall()
    result = []
    omitted = 0
    for position, readable in metadata[:8]:
        if not readable:
            omitted += 1
            continue
        row = db.execute(
            """SELECT * FROM research_search_runs WHERE rowid=? AND subject_id=?
            AND goal_id=? AND project_id IS NULL AND phase_id IS NULL
            AND length(CAST(rounds_json AS BLOB))<=262144
            AND length(CAST(plan_json AS BLOB))<=65536
            AND length(CAST(accepted_source_ids_json AS BLOB))<=16384""",
            (position, subject, goal),
        ).fetchone()
        if row is None:
            raise PlanBindingError("topic plan changed during selection")
        readings = AutonomousResearch.verified_readings(db, subject, row)
        plan = strict_json_loads(row["plan_json"])
        if (
            plan.get("goal_id") != goal
            or content_hash(plan.get("query") or "") != row["query_hash"]
        ):
            raise PlanBindingError("topic plan binding mismatch")
        observations = []
        for receipt in readings or []:
            oid = receipt["observation_id"]
            state = db.execute(
                "SELECT status FROM observations WHERE subject_id=? AND observation_id=?",
                (subject, oid),
            ).fetchone()
            observations.append(dict(observation_id=oid, status=state[0]))
        result.append(
            dict(
                run=row["research_id"],
                status=row["status"],
                query=plan.get("query"),
                expected_information=plan.get("expected_information"),
                readings_verified=readings is not None,
                observations=observations,
            )
        )
    return result, dict(older=len(metadata) > 8, omitted=omitted)


def dossier(
    db: Any,
    subject: str,
    topic: Any,
    settings: CognitionSettings,
    cold: LocalReadings | None = None,
) -> dict[str, Any]:
    tid = topic["topic_id"]
    agenda = latest_agenda(db, subject, tid)
    review = current_review(db, subject, agenda[0], cold) if agenda else None
    links = db.execute(
        """SELECT link_type,target_id FROM research_topic_links WHERE subject_id=?
        AND topic_id=? AND relation IN ('question_origin','candidate_goal','episode')
        ORDER BY rowid DESC LIMIT 16""",
        (subject, tid),
    ).fetchall()
    goals = [target for kind, target in links if kind == "goal"]
    origins = list(dict.fromkeys(target for kind, target in links if kind == "thought"))
    origin_notes = []
    for thought in origins[-3:]:
        row = db.execute(
            "SELECT disposition,summary,insight,next_question FROM thought_episodes "
            "WHERE subject_id=? AND thought_id=?",
            (subject, thought),
        ).fetchone()
        if row:
            origin_notes.append(
                dict(
                    thought_id=thought,
                    disposition=row[0],
                    reflection=row[1][:600],
                    insight=row[2][:600],
                    next_question=None if row[3] is None else row[3][:320],
                    epistemic_status="model-reflected context; not external evidence",
                )
            )
    plans: list[dict[str, Any]] = []
    coverage = None
    if goals and not agenda:
        raise IntegrityError("missing topic agenda")
    if goals and agenda:
        if (
            len(goals) != 1
            or not db.execute(
                """SELECT 1 FROM thought_episodes e
            JOIN research_topic_links l ON l.subject_id=e.subject_id AND l.target_id=e.thought_id
            AND l.topic_id=? AND l.link_type='thought' AND l.relation='episode'
            WHERE e.subject_id=? AND e.created_goal_id=? AND e.agenda_id=?""",
                (tid, subject, goals[0], agenda[0]),
            ).fetchone()
        ):
            raise IntegrityError("topic goal binding mismatch")
        plans, coverage = _plan_window(db, subject, goals[0])
    return dict(
        question=topic["question"],
        status=topic["status"],
        origin_thoughts=origins,
        origin_notes=origin_notes,
        agenda_id=agenda[0] if agenda else None,
        goals=goals,
        current_review=review,
        current_claims=[
            dict(event_id=e, revision_id=v["revision_id"], proposition=v["proposition"])
            for e, v in inquiry.materials(db, subject, agenda[0], cold).items()
        ]
        if agenda
        else [],
        follow_on_topics=[
            r[0]
            for r in db.execute(
                "SELECT target_id FROM research_topic_edges "
                "WHERE subject_id=? AND source_id=? AND kind='related' "
                "AND reason='review follow-up' LIMIT 1",
                (subject, tid),
            )
        ],
        recent_plans=plans,
        search_coverage=coverage,
        evidence_needed=review["next_question"]
        if review and review["next_question"]
        else "Independent evidence discriminating alternatives"
        if review
        else "Two eligible current claims",
        review_signals={
            k: topic[k] for k in ("novelty", "information_gain", "resource_cost", "testability")
        },
        limits=dict(
            epochs_per_agenda=3,
            reads_per_search=settings.max_research_reads_per_run,
            shared_research_calls_per_day=settings.max_research_model_calls_per_day,
        ),
        new_cycle_quiet_days=30,
        pause_after_idle_days=7,
        deferred_minimum_hours=48,
        milestone="A replayable comparison with current claims; not a verified conclusion.",
    )
