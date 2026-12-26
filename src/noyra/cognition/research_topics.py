"""Private follow-up questions. A lexical match is a lead, not a finding or authority."""

from __future__ import annotations

import json
import unicodedata
from datetime import datetime
from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.types import canonical_json, content_hash

from . import topic_policy
from .discovery import host_key, topic_terms

PREFIX = "inquiry-v1:"


def identity(text: str) -> str:
    # Retain order, numbers and negation. Do not equate competing hypotheses.
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(".!?。 ")


def duplicate_goal(db: Any, subject: str, title: str, description: str) -> bool:
    key = (identity(title), identity(description))
    return bool(all(key)) and any(
        key == (identity(row[0]), identity(row[1]))
        for row in db.execute(
            "SELECT title,description FROM goals WHERE subject_id=? AND origin='self' "
            "AND status IN ('candidate','active','paused','reconsidering')",
            (subject,),
        )
    )


# No external text goes into the receipt. Only the original question, not a page
# heading, can become the topic. Reuse the agenda's hashed revision history.
def _receipts(db: Any, agenda_id: str) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    for row in db.execute(
        "SELECT reason FROM thought_agenda_revisions WHERE agenda_id=? AND reason GLOB ? "
        "ORDER BY rowid DESC LIMIT 4",
        (agenda_id, PREFIX + "*"),
    ):
        try:
            item = json.loads(row[0][len(PREFIX) :])
            if not isinstance(item, dict) or not isinstance(item.get("parent"), str):
                raise ValueError
            for key in ("events", "hashes"):
                values = item.get(key)
                if (
                    not isinstance(values, list)
                    or len(values) != 2
                    or not all(isinstance(v, str) and v for v in values)
                    or values[0] == values[1]
                ):
                    raise ValueError
            receipts.append(item)
        except ValueError as exc:
            raise IntegrityError("invalid inquiry receipt") from exc
    if not 1 <= len(receipts) <= 3:
        raise IntegrityError("invalid inquiry receipt history")
    return receipts


_ELIGIBLE = """ FROM observations o
    JOIN world_sources s ON s.subject_id=o.subject_id AND s.source_id=o.source_id
    JOIN events e ON e.subject_id=o.subject_id AND e.event_id=o.event_id
    WHERE o.subject_id=? AND o.status='analyzed' AND o.injection_signals_json='[]'
    AND s.status IN ('active','candidate') AND e.event_type='world_observation'
    AND e.source='safe_web_reader' """


def anchors(db: Any, subject: str, agenda_id: str) -> list[Any]:
    receipts = _receipts(db, agenda_id)
    ids = receipts[0]["events"]
    hashes = receipts[0]["hashes"]
    return list(
        db.execute(
            "SELECT e.event_id,e.event_type,e.source,e.occurred_at,e.payload_hash"
            + _ELIGIBLE
            + " AND ((e.event_id=? AND o.content_hash=?) OR (e.event_id=? AND o.content_hash=?)) "
            "ORDER BY o.rowid DESC",
            (subject, ids[0], hashes[0], ids[1], hashes[1]),
        )
    )


def follow_up(db: Any, subject: str, now: str) -> dict[str, Any] | None:
    """Select at most one question per refresh, with a three-item backlog cap."""
    if (
        db.execute(
            "SELECT COUNT(*) FROM thought_agenda_items WHERE subject_id=? "
            "AND source_type='question' AND source_id GLOB ? AND status IN ('open','cooling')",
            (subject, PREFIX + "*"),
        ).fetchone()[0]
        >= 3
    ):
        return None
    # Latest episode per parent only; an inquiry cannot recursively seed itself.
    seeds = db.execute(
        """WITH recent AS (SELECT thought_id,next_question,agenda_id,subject_id,
        disposition,created_goal_id,created_at FROM thought_episodes WHERE subject_id=?
        ORDER BY created_at DESC,rowid DESC LIMIT 32)
        SELECT t.thought_id,t.next_question FROM recent t JOIN thought_agenda_items a
        ON a.agenda_id=t.agenda_id AND a.subject_id=t.subject_id
        WHERE t.disposition IN ('reflect','reframe') AND t.next_question IS NOT NULL
        AND a.status='open' AND a.source_id NOT GLOB ? AND t.created_goal_id IS NULL
        AND t.thought_id=(SELECT x.thought_id FROM thought_episodes x WHERE x.agenda_id=t.agenda_id
            ORDER BY x.created_at DESC,x.rowid DESC LIMIT 1)
        ORDER BY t.created_at DESC,t.thought_id LIMIT 8""",
        (subject, PREFIX + "*"),
    ).fetchall()
    if not topic_policy.available(db):
        return None
    # The original thought can fall outside the recent window while waiting
    # for evidence. Revisit only still-current seeds; do not revive a parent
    # that has been resolved, replaced or converted into a goal.
    parked = db.execute(
        """WITH parked AS (
        SELECT topic_id FROM research_topics WHERE subject_id=?
        AND status IN ('deferred','candidate','evolving')
        ORDER BY updated_at DESC,topic_id LIMIT 32)
        SELECT DISTINCT t.thought_id,t.next_question FROM parked p
        JOIN research_topic_links l ON l.topic_id=p.topic_id AND l.subject_id=?
        AND l.link_type='thought' AND l.relation='question_origin'
        JOIN thought_episodes t ON t.thought_id=l.target_id AND t.subject_id=l.subject_id
        JOIN thought_agenda_items a ON a.agenda_id=t.agenda_id AND a.subject_id=t.subject_id
        WHERE t.disposition IN ('reflect','reframe') AND t.next_question IS NOT NULL
        AND a.status='open' AND a.source_id NOT GLOB ? AND t.created_goal_id IS NULL
        AND t.thought_id=(SELECT x.thought_id FROM thought_episodes x WHERE x.agenda_id=t.agenda_id
            ORDER BY x.created_at DESC,x.rowid DESC LIMIT 1)
        ORDER BY t.created_at DESC,t.thought_id LIMIT 8""",
        (subject, subject, PREFIX + "*"),
    ).fetchall()
    seeds = list(dict.fromkeys((r[0], r[1]) for r in [*seeds, *parked]))
    if not seeds:
        return None
    rows = db.execute(
        "SELECT o.event_id,o.content_hash,s.url,substr(o.title,1,200),"
        "CASE WHEN o.content_archive_key IS NULL THEN substr(o.content,1,600) ELSE '' END,"
        "o.fetched_at" + _ELIGIBLE + " ORDER BY o.rowid DESC LIMIT 64",
        (subject,),
    ).fetchall()
    material = []
    instant = datetime.fromisoformat(now)
    for row in rows:
        try:
            fetched = datetime.fromisoformat(row[5])
        except ValueError:
            continue
        if fetched.tzinfo is not None and fetched <= instant:
            material.append(
                (row, topic_terms((row[3] or "") + " " + row[4]), fetched, host_key(row[2]))
            )
    best = None
    highest = -1.0
    from .topic_system import RESEARCHABLE, lookup

    nearby = topic_policy.neighbors(db, subject)
    expanded: list[tuple[str, str, str | None]] = []
    for thought_id, seed in seeds:
        children = topic_policy.parts(seed)
        if children and len({topic_policy.frame(identity(q)) for q in children}) == len(children):
            parent = lookup(db, subject, seed)
            if parent is not None and parent["status"] != "evolving":
                continue
            expanded.extend((thought_id, child, seed) for child in children)
        else:
            expanded.append((thought_id, seed, None))
    for thought_id, original, compound in expanded:
        question = original
        topic = lookup(db, subject, question)
        if topic is None:
            key = topic_policy.frame(identity(question))
            alias = next(
                (r for r in nearby if topic_policy.frame(r["normalized_question"]) == key), None
            )
            if alias is not None:
                topic = lookup(db, subject, alias["question"])
        if topic is not None:
            if topic["status"] not in RESEARCHABLE or topic_policy.cooling(topic, instant):
                continue
            question = topic["question"]
        terms = topic_terms(question)
        if len(terms) < 2:
            continue
        sid = PREFIX + content_hash([subject, identity(question)])
        existing = db.execute(
            "SELECT agenda_id,status,updated_at FROM thought_agenda_items WHERE subject_id=? "
            "AND source_type='question' AND source_id=?",
            (subject, sid),
        ).fetchone()
        used: set[str] = set()
        if existing:
            if existing[1] != "resolved" or instant <= datetime.fromisoformat(existing[2]):
                continue
            history = _receipts(db, existing[0])
            if len(history) >= 3:
                continue
            used.update(digest for item in history for digest in item["hashes"])
        matches = []
        for row, words, fetched, host in material:
            overlap = terms & words
            if len(overlap) < 2 or row[1] in used:
                continue
            if existing and fetched <= datetime.fromisoformat(existing[2]):
                continue
            matches.append((row, overlap, host))
        # Prefer specific overlap; mirrors and multiple pages at one host do not qualify.
        for i, (first, n, first_host) in enumerate(matches):
            for second, m, second_host in matches[i + 1 :]:
                if first[1] == second[1] or first_host == second_host or len(n & m) < 2:
                    continue
                score = (len(n) + len(m)) / (2 * len(terms)) - (0.1 if existing else 0.0)
                if topic is not None:
                    score += 0.1 * (
                        topic["novelty"] + topic["information_gain"] - topic["resource_cost"]
                    )
                if score <= highest:
                    continue
                highest = score
                best = dict(
                    source_type="question",
                    source_id=sid,
                    topic=question,
                    compound=compound,
                    original_question=original,
                    origin_thought=thought_id,
                    urgency=0.56,
                    novelty=round(min(1.0, 0.55 + 0.35 * score), 4),
                    emotional_weight=0.25,
                    inquiry_receipt=PREFIX
                    + canonical_json(
                        dict(
                            parent=thought_id,
                            events=[first[0], second[0]],
                            hashes=[first[1], second[1]],
                        )
                    ),
                )
    return best


def research_feedback(db: Any, subject: str, goal_id: str) -> str:
    """Report outcomes only for the selected goal, never a suggested target."""
    rows = db.execute(
        "SELECT e.rationale_code FROM outcome_evaluations e JOIN research_search_runs r "
        "ON e.source_id=r.research_id AND e.subject_id=r.subject_id AND e.goal_id=r.goal_id "
        "WHERE e.subject_id=? AND e.goal_id=? AND e.source_type='research' "
        "AND r.project_id IS NULL ORDER BY e.created_at DESC,e.rowid DESC LIMIT 3",
        (subject, goal_id),
    ).fetchall()
    if len(rows) < 2:
        return ""
    if all(row[0] == "candidate_sources_discovered" for row in rows):
        return (
            " Recent searches found candidates, not confirmation. What evidence would "
            "distinguish competing explanations before another search?"
        )
    if all(row[0] in ("research_returned_no_sources", "research_failed") for row in rows):
        return (
            " Recent searches failed or found no sources. Reconsider the question, "
            "method and cost before retrying; lack of results is not disproof."
        )
    return ""
