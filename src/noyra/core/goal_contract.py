"""Versioned evidence requirements, not an automated decision about goal fulfilment."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .goal_evidence import Receipt, ReviewHistory, instant
from .types import content_hash, strict_json_loads

RULE = "independent-evidence/v1"
LIMIT = 128


@dataclass
class Definition:
    revision: int
    since: datetime
    reference: str
    # Earlier versions stay in the append-only goal ledger. Never send text.
    previous: str | None
    pairs: set[tuple[str, str]]
    terms: str
    cursor: int
    anchor: str
    evaluation_cursor: int = 0
    evaluations: list[int] = field(default_factory=list)
    excluded: int = 0
    incomplete: bool = False


def _definition(
    c: sqlite3.Connection, subject: str, goal: str, deadline: float, history: ReviewHistory
) -> Definition | None:
    # A->B->A is a new version even though the text is identical to version 1.
    # Changes to numeric progress, pressure or priority alone are not new terms.
    previous_page = history.definitions.get(goal)
    cursor = previous_page.cursor if previous_page else 0
    rows = c.execute(
        """SELECT g.current_revision,g.state_hash AS live_hash,r.revision_number,
        (r.title=g.title AND r.description=g.description AND r.status=g.status
          AND r.progress=g.progress) AS matches_live,
        r.state_hash,r.status,r.priority,r.commitment,r.progress,r.emotional_pressure,
        r.created_at,CASE WHEN length(CAST(r.title AS BLOB))<=4096 THEN r.title END AS title,
        CASE WHEN length(CAST(r.description AS BLOB))<=65536 THEN r.description END AS description,
        CASE WHEN length(CAST(r.causal_source_ids_json AS BLOB))<=16384
             THEN r.causal_source_ids_json END AS sources
        FROM goals g JOIN goal_revisions r ON r.goal_id=g.goal_id
        WHERE g.subject_id=? AND g.goal_id=? AND g.status='active' AND r.revision_number>=?
        ORDER BY r.revision_number LIMIT ?""",
        (subject, goal, max(1, cursor), LIMIT + 1),
    ).fetchall()
    if not rows:
        history.definitions.pop(goal, None)
        return None
    latest = rows[0]["current_revision"]
    if previous_page and (
        rows[0]["revision_number"] != cursor or rows[0]["state_hash"] != previous_page.anchor
    ):
        history.definitions.pop(goal, None)
        return None
    definition = previous_page
    for row in rows:
        n = row["revision_number"]
        if time.monotonic() >= deadline:
            raise TimeoutError
        state = {
            key: row[key]
            for key in (
                "title",
                "description",
                "status",
                "priority",
                "commitment",
                "progress",
                "emotional_pressure",
            )
        }
        if (
            n > latest
            or not row["title"]
            or not row["description"]
            or content_hash(state) != row["state_hash"]
        ):
            raise ValueError("unverified goal revision")
        if n == latest and (not row["matches_live"] or row["live_hash"] != row["state_hash"]):
            raise ValueError("inconsistent goal version")
        if n == cursor:
            continue
        if n != (definition.cursor if definition else 0) + 1:
            raise ValueError("missing goal revision")
        terms = content_hash([row["title"], row["description"]])
        if definition is None or terms != definition.terms:
            definition = Definition(
                n,
                instant(row["created_at"]),
                content_hash([RULE, subject, goal, n, terms])[:16],
                definition.reference if definition else None,
                set(),
                terms,
                n,
                row["state_hash"],
            )
        else:
            sources = strict_json_loads(row["sources"])
            if not isinstance(sources, list) or not all(
                isinstance(i, str) and len(i) <= 256 for i in sources
            ):
                raise ValueError("invalid revision references")
            # OutcomeEvaluator atomically writes this exact ordered pair.
            # An event can also be cited separately in unrelated revisions.
            if len(sources) == 2 and sources[0] != sources[1]:
                pair = (sources[0], sources[1])
                if len(definition.pairs) >= 4096 and pair not in definition.pairs:
                    definition.incomplete = True
                else:
                    definition.pairs.add(pair)
            definition.cursor = n
            definition.anchor = row["state_hash"]
        history.definitions[goal] = definition
    if definition is None or definition.cursor != latest:
        return None
    return definition


def _independent(items: set[tuple[str, str]]) -> bool:
    # Distinct URLs are not proof of independent publishers; the check is only
    # for two source IDs and two non-identical content hashes.
    return len({source for source, _ in items}) >= 2 and len({digest for _, digest in items}) >= 2


@dataclass
class EvaluationPage:
    end: int
    more: bool
    by_goal: dict[str, list[sqlite3.Row]] = field(default_factory=dict)


def _page(c: sqlite3.Connection, subject: str, cursor: int) -> EvaluationPage:
    # Only shared by goals on the same cursor in this read transaction.
    # Include physical gaps in the high water mark, but do not materialize
    # another subject's identifiers or load the body of any observation.
    rows = c.execute(
        """SELECT e.rowid AS seq,
               CASE WHEN e.subject_id=? AND e.outcome='progress' THEN e.goal_id END AS owner,
               CASE WHEN e.subject_id=? THEN e.evidence_event_id END AS evidence_event_id,
               o.event_id, d.created_at
        FROM outcome_evaluations e NOT INDEXED
        LEFT JOIN action_deliberation_runs d ON e.subject_id=?
           AND e.outcome='progress' AND e.source_type='action' AND e.source_id=d.deliberation_id
           AND e.subject_id=d.subject_id AND e.goal_id=d.goal_id AND d.status='succeeded'
           AND e.observation_id=d.observation_id
        LEFT JOIN observations o ON o.observation_id=d.observation_id AND o.subject_id=d.subject_id
           AND o.source_id=d.source_id
        WHERE e.rowid>? ORDER BY e.rowid LIMIT ?""",
        (subject, subject, subject, cursor, LIMIT + 1),
    ).fetchall()
    page = EvaluationPage(cursor, len(rows) > LIMIT)
    for item in rows[:LIMIT]:
        page.end = item["seq"]
        if item["owner"] is not None:
            page.by_goal.setdefault(item["owner"], []).append(item)
    return page


def evaluate_goal(
    c: sqlite3.Connection,
    subject: str,
    goal: str,
    history: ReviewHistory,
    deadline: float,
    pages: dict[int, EvaluationPage],
    *,
    linked_beliefs: set[str] | None = None,
) -> tuple[dict[str, Any], datetime | None]:
    definition = _definition(c, subject, goal, deadline, history)
    if definition is None:
        return {"rule": RULE, "status": "unknown_version"}, None
    result: dict[str, Any] = {
        "rule": RULE,
        "reference": definition.reference,
        "previous": definition.previous,
        "first_revision": definition.revision,
        "status": "replaying",
    }
    boundary = definition.since if definition.previous else None
    # Read at most one physical page even if almost all rows are unrelated.
    # The joins only touch our own progress records. Unbound progress (e.g.
    # at the legacy cap) cannot prove a new version or clear an objection.
    if definition.incomplete:
        result["status"] = "incomplete_evaluations"
        return result, boundary
    cursor = definition.evaluation_cursor
    if cursor not in pages:
        pages[cursor] = _page(c, subject, cursor)
    page = pages[cursor]
    for item in page.by_goal.get(goal, []):
        if time.monotonic() >= deadline:
            raise TimeoutError
        created = instant(item["created_at"])
        paired = (item["event_id"], item["evidence_event_id"]) in definition.pairs
        if boundary and created <= boundary and not paired:
            definition.excluded += 1
        elif (
            not paired or (boundary and created <= boundary) or len(definition.evaluations) >= LIMIT
        ):
            # Never discard a possible objection on clock rollback or overflow.
            definition.incomplete = True
            result["status"] = "incomplete_evaluations"
            return result, boundary
        else:
            definition.evaluations.append(item["seq"])
        definition.evaluation_cursor = item["seq"]
    definition.evaluation_cursor = page.end
    if page.more or not history.complete:
        return result, boundary
    # Recheck the current status of every credited observation, not its body.
    slots = ",".join("?" for _ in definition.evaluations) or "NULL"
    rows = c.execute(
        f"""SELECT e.evidence_event_id,e.observation_id,e.source_status,e.outcome,
        d.created_at,o.event_id,o.source_id,o.content_hash,o.status,o.injection_signals_json,
        s.status AS source_state
        FROM outcome_evaluations e NOT INDEXED
        LEFT JOIN action_deliberation_runs d ON e.source_type='action'
            AND e.source_id=d.deliberation_id
            AND e.subject_id=d.subject_id AND e.goal_id=d.goal_id AND d.status='succeeded'
            AND e.observation_id=d.observation_id
        LEFT JOIN observations o ON o.observation_id=d.observation_id AND o.subject_id=d.subject_id
            AND o.source_id=d.source_id
        LEFT JOIN world_sources s ON s.source_id=o.source_id AND s.subject_id=o.subject_id
        WHERE e.subject_id=? AND e.goal_id=? AND e.rowid IN ({slots})""",
        (subject, goal, *definition.evaluations),
    ).fetchall()
    if len(rows) != len(definition.evaluations):
        history.definitions.pop(goal, None)
        raise ValueError("evaluation sequence changed")
    objections: dict[str, Receipt] = {}
    candidates = []
    invalid = 0
    for row in rows:
        if time.monotonic() >= deadline:
            raise TimeoutError
        created = instant(row["created_at"])
        if (
            row["outcome"] != "progress"
            or (row["event_id"], row["evidence_event_id"]) not in definition.pairs
            or (boundary and created <= boundary)
        ):
            history.definitions.pop(goal, None)
            raise ValueError("evaluation binding changed")
        oid = row["observation_id"]
        for belief, receipt in history.counter.get(oid, {}).items():
            prior = objections.get(belief, receipt)
            objections[belief] = Receipt(
                max(prior.at, receipt.at), max(prior.sequence, receipt.sequence)
            )
        if (
            not oid
            or row["source_status"] != "succeeded"
            or row["status"] != "analyzed"
            or row["source_state"] != "active"
            or row["injection_signals_json"] != "[]"
            or not isinstance(row["content_hash"], str)
            or len(row["content_hash"]) != 64
            or any(ch not in "0123456789abcdef" for ch in row["content_hash"])
        ):
            invalid += 1
            continue
        candidates.append((oid, created, row["source_id"], row["content_hash"]))
    disputed = {digest for oid, _, _, digest in candidates if oid in history.counter}
    # Republishing a pre-objection document is not fresh corroboration.
    first_seen: dict[str, datetime] = {}
    cited: dict[str, int] = {}
    for oid, created, _, digest in candidates:
        first_seen[digest] = min(created, first_seen.get(digest, created))
        sequence = history.first_citation.get(oid)
        if sequence is not None:
            cited[digest] = min(sequence, cited.get(digest, sequence))
    by_belief: dict[str, set[tuple[str, str]]] = {}
    for oid, created, source, digest in candidates:
        if digest in disputed:
            continue
        for belief, support in history.support.get(oid, {}).items():
            objection = objections.get(belief)
            if support.at < created or (
                objection
                and (cited[digest] <= objection.sequence or first_seen[digest] <= objection.at)
            ):
                continue
            by_belief.setdefault(belief, set()).add((source, digest))
    if linked_beliefs is not None:
        linked_beliefs.update(by_belief)
    confirmed = {b for b, items in by_belief.items() if _independent(items)}
    unresolved = objections.keys() - confirmed
    # This is evidence readiness only, never proof of the goal's natural-language predicate.
    if unresolved:
        status = "counterevidence"
    elif invalid:
        status = "invalidated"
    elif objections:
        status = "corroborated_again"
    elif confirmed:
        status = "corroborated"
    elif by_belief:
        status = "needs_second_source"
    elif candidates:
        status = "needs_review"
    else:
        status = "needs_evidence"
    result.update(
        status=status,
        observations=len(candidates),
        excluded=definition.excluded,
        invalid=invalid,
        distinct_contents=len({r[3] for r in candidates}),
        objections=len(objections),
        unresolved=len(unresolved),
        corroborated=len(confirmed),
    )
    return result, boundary


def goal_evidence_gap(
    c: sqlite3.Connection, subject: str, goal: str, history: ReviewHistory, deadline: float
) -> float:
    """Scheduling hint only. Missing history is neutral, not a negative result."""
    from noyra.mind.belief import BeliefStore

    history.advance(c, subject, deadline)
    # Rotating between goals must not restart every multi-page replay.
    if goal in history.definitions:
        history.definitions[goal] = history.definitions.pop(goal)
    elif len(history.definitions) >= 8:
        history.definitions.pop(next(iter(history.definitions)))
    linked: set[str] = set()
    evidence, _ = evaluate_goal(c, subject, goal, history, deadline, {}, linked_beliefs=linked)
    state = evidence["status"]
    if state == "counterevidence":
        return 0.85
    if state == "invalidated":
        return 0.75
    if state == "needs_review":
        return 0.65
    if (
        state not in {"needs_second_source", "corroborated", "corroborated_again"}
        or not linked
        or len(linked) > LIMIT
    ):
        return 0.5
    marks = ",".join("?" for _ in linked)
    confidence = []
    for row in c.execute(
        "SELECT * FROM beliefs WHERE subject_id=? "
        f"AND belief_id IN ({marks}) AND status!='retracted'",
        (subject, *sorted(linked)),
    ):
        if time.monotonic() >= deadline:
            raise TimeoutError
        confidence.append(BeliefStore._from_row(row).confidence)
    if len(confidence) != len(linked):
        return 0.5
    # Evidence breadth limits confidence even for a very confident belief.
    floor = 0.6 if state == "needs_second_source" else 0.2
    return max(floor, min(0.85, 1 - sum(confidence) / len(confidence)))
