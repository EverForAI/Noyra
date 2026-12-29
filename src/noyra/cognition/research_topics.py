"""Private follow-up questions. A lexical match is a lead, not a finding or authority."""

from __future__ import annotations

import json
import unicodedata
from datetime import datetime, timedelta
from typing import Any

from noyra.core.database import Database
from noyra.core.errors import IntegrityError, PayloadLimitError
from noyra.core.types import canonical_json, content_hash
from noyra.world.store import ObservationStore

from . import research_quality, topic_policy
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


class LocalReadings:
    """Short-lived, subject-bound archive prefixes for one read snapshot only."""

    def __init__(self, database: Database, subject: str, limit: int = 8):
        self.store = ObservationStore(database)
        self.subject = subject
        self.limit = limit
        self.cache: dict[str, str | None] = {}

    def prefix(self, db: Any, event: str) -> str | None:
        if event in self.cache:
            return self.cache[event]
        if len(self.cache) >= self.limit:
            return None
        self.cache[event] = None
        row = db.execute(
            "SELECT o.*" + _ELIGIBLE + " AND o.event_id=? AND o.content_archive_key IS NOT NULL",
            (self.subject, event),
        ).fetchone()
        if row is None:
            return None
        try:
            loaded = self.store._materialize_row(row, connection=db, local_only=True)
            self.cache[event] = self.store._from_row(loaded).content[:4096]
        except (IntegrityError, PayloadLimitError, OSError, ValueError):
            # An unavailable or unverifiable prefix is never an empty, DOI-free source.
            return None
        return self.cache[event]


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


class DiscoveryPages:
    """Subject-local scan hints only; every page rechecks business eligibility."""

    def __init__(self, db: Any, subject: str):
        self.db = db
        self.enabled = topic_policy.available(db, 139)
        row = (
            db.execute(
                "SELECT * FROM research_discovery_cursor WHERE subject_id=?", (subject,)
            ).fetchone()
            if self.enabled
            else None
        )
        self.positions = (
            dict(row)
            if row
            else dict.fromkeys(("parents", "parked", "reviews", "readings", "archived", "turn"), 0)
        )
        self.positions["subject_id"] = subject
        self.before = self.positions.copy()

    def scan(
        self,
        name: str,
        query: str,
        params: tuple[Any, ...],
        key: str,
        size: int,
        *,
        overlap: int = 0,
    ) -> list[Any]:
        # Descending seek prevents new arrivals from shifting an old page away.
        # Include one lookahead to reset without an empty round at end of scan.
        position = self.positions[name]
        after = f" AND {key} < ?" if position else ""
        args = (*params, position) if position else params
        rows = self.db.execute(
            query + after + f" ORDER BY {key} DESC LIMIT ?", (*args, size + 1)
        ).fetchall()
        self.positions[name] = rows[size - overlap - 1][0] if len(rows) > size else 0
        return list(rows[:size])

    def save(self) -> None:
        if not self.enabled:
            return
        if any(self.positions[k] or self.before[k] for k in ("parents", "parked", "reviews")):
            self.positions["turn"] = (self.positions["turn"] + 1) % 4
        if self.before == self.positions:
            return
        self.db.execute(
            """INSERT INTO research_discovery_cursor
            (subject_id, parents, parked, reviews, readings, archived, turn)
            VALUES(:subject_id,:parents,:parked,:reviews,:readings,:archived,:turn)
            ON CONFLICT(subject_id) DO UPDATE SET parents=:parents, parked=:parked,
            reviews=:reviews, readings=:readings, archived=:archived, turn=:turn""",
            self.positions,
        )


def _review_questions(
    db: Any, subject: str, pages: DiscoveryPages, cold: LocalReadings | None
) -> dict[str, tuple[str, str, datetime, set[str]]]:
    """At most one first-generation offshoot from each reviewed parent."""
    from .topic_evidence import current_review, latest_agenda

    query = """SELECT t.rowid,topic_id FROM research_topics t WHERE subject_id=?
        AND status='candidate'
        AND NOT EXISTS (SELECT 1 FROM research_topic_edges b WHERE b.subject_id=t.subject_id
        AND b.kind='related' AND b.reason='review follow-up' AND
        (b.source_id=t.topic_id OR b.target_id=t.topic_id))"""
    if topic_policy.available(db, 140):
        query += """ AND NOT EXISTS (SELECT 1 FROM research_report_holds h
            WHERE h.subject_id=t.subject_id AND h.topic_id=t.topic_id)"""
    recent = db.execute(query + " ORDER BY updated_at DESC,topic_id LIMIT 8", (subject,)).fetchall()
    revisit = pages.scan("reviews", query, (subject,), "t.rowid", 2)
    ordered = revisit + recent if pages.positions["turn"] == 3 else recent + revisit
    rows = dict.fromkeys(row[1] for row in ordered)
    result = {}
    for tid in rows:
        agenda = latest_agenda(db, subject, tid)
        if not agenda or agenda[1] != "open":
            continue
        episode = db.execute(
            """SELECT thought_id,next_question,model_call_id,created_at FROM thought_episodes
            WHERE subject_id=? AND agenda_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1""",
            (subject, agenda[0]),
        ).fetchone()
        if not episode or not episode[1]:
            continue
        review = current_review(db, subject, agenda[0], cold)
        if review and review["call"] == episode[2] and review["next_question"] == episode[1]:
            used = {d for r in _receipts(db, agenda[0]) for d in r["hashes"]}
            result[episode[0]] = (episode[1], tid, datetime.fromisoformat(episode[3]), used)
    return result


def _seeds(db: Any, subject: str, pages: DiscoveryPages) -> list[tuple[str, str]]:
    # Preserve the recent window, and revisit a bounded slice of the original
    # parents and parked topics regardless of timestamp ties or unrelated bursts.
    parents = """SELECT rowid,agenda_id FROM thought_agenda_items
        WHERE subject_id=? AND status='open' AND source_id NOT GLOB ?"""
    parked = """SELECT rowid,topic_id FROM research_topics WHERE subject_id=?
        AND status IN ('deferred','candidate','evolving')"""
    args = (subject, PREFIX + "*")
    latest = """ AND t.disposition IN ('reflect','reframe') AND t.next_question IS NOT NULL
        AND t.created_goal_id IS NULL AND t.thought_id=(SELECT x.thought_id FROM thought_episodes x
        WHERE x.agenda_id=t.agenda_id AND x.subject_id=t.subject_id
        ORDER BY x.created_at DESC,x.rowid DESC LIMIT 1)
        ORDER BY t.created_at DESC,t.thought_id LIMIT ?"""

    def expand(rows: list[Any], *, dormant: bool, limit: int) -> list[tuple[str, str]]:
        if not rows:
            return []
        ids = [row[1] for row in rows]
        marks = ",".join("?" for _ in ids)
        params: tuple[str, ...]
        if dormant:
            query = f"""SELECT DISTINCT t.thought_id,t.next_question FROM research_topic_links l
                JOIN thought_episodes t ON t.thought_id=l.target_id AND t.subject_id=l.subject_id
                JOIN thought_agenda_items a ON a.agenda_id=t.agenda_id AND a.subject_id=t.subject_id
                WHERE l.subject_id=? AND a.source_id NOT GLOB ? AND a.status='open'
                AND l.link_type='thought' AND l.relation='question_origin'
                AND l.topic_id IN ({marks})"""
            params = args
        else:
            query = f"""SELECT t.thought_id,t.next_question FROM thought_episodes t
                WHERE t.subject_id=? AND t.agenda_id IN ({marks})"""
            params = (subject,)
        return [(r[0], r[1]) for r in db.execute(query + latest, (*params, *ids, limit))]

    recent = expand(
        db.execute(parents + " ORDER BY updated_at DESC,agenda_id LIMIT 64", args).fetchall(),
        dormant=False,
        limit=32,
    )
    recent += expand(
        db.execute(parked + " ORDER BY updated_at DESC,topic_id LIMIT 32", (subject,)).fetchall(),
        dormant=True,
        limit=8,
    )
    revisit = expand(pages.scan("parents", parents, args, "rowid", 8), dormant=False, limit=8)
    revisit += expand(pages.scan("parked", parked, (subject,), "rowid", 4), dormant=True, limit=8)
    ordered = revisit + recent if pages.positions["turn"] == 3 else recent + revisit
    return list(dict.fromkeys(ordered))


def _material(
    db: Any, subject: str, instant: datetime, pages: DiscoveryPages, cold: LocalReadings | None
) -> list[tuple[Any, set[str], datetime, str]]:
    query = (
        "SELECT o.rowid,o.event_id,o.content_hash,s.url,substr(o.title,1,200),"
        "substr(o.content,1,600),o.fetched_at,o.content_archive_key,o.canonical_url" + _ELIGIBLE
    )
    recent = db.execute(query + " ORDER BY o.rowid DESC LIMIT 64", (subject,)).fetchall()
    rows = list(recent)
    if len(recent) == 64:
        rows.extend(
            pages.scan(
                "readings",
                query + " AND o.rowid<? AND o.content_archive_key IS NULL",
                (subject, recent[-1][0]),
                "o.rowid",
                16,
                overlap=1,
            )
        )
    rows = [r for r in rows if r[7] is None]
    if (
        cold
        and db.execute(
            "SELECT 1 FROM observation_content_segments WHERE subject_id=? LIMIT 1", (subject,)
        ).fetchone()
    ):
        rows.extend(
            pages.scan(
                "archived",
                query + " AND o.content_archive_key IS NOT NULL",
                (subject,),
                "o.rowid",
                4,
                overlap=2,
            )
        )
    material = []
    for record in rows:
        row = record[1:]
        try:
            fetched = datetime.fromisoformat(row[5])
        except ValueError:
            continue
        if fetched.tzinfo is None or fetched > instant:
            continue
        body = row[4]
        if row[6] is not None:
            body = cold.prefix(db, row[0]) if cold else None
            if body is None:
                continue
        material.append(
            (
                (*row[:4], body[:600], *row[5:]),
                topic_terms((row[3] or "") + " " + body[:600]),
                fetched,
                host_key(row[2]),
            )
        )
    return material


def follow_up(
    db: Any, subject: str, now: str, *, database: Database | None = None, advance: bool = False
) -> dict[str, Any] | None:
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
    if not topic_policy.available(db):
        return None
    pages = DiscoveryPages(db, subject)
    seeds = _seeds(db, subject, pages)
    children_by_origin = _review_questions(
        db, subject, pages, LocalReadings(database, subject) if database else None
    )
    seeds.extend((key, value[0]) for key, value in children_by_origin.items())
    instant = datetime.fromisoformat(now)
    material = (
        _material(
            db, subject, instant, pages, LocalReadings(database, subject, 4) if database else None
        )
        if seeds
        else []
    )
    if advance and db.in_transaction and not db.execute("PRAGMA query_only").fetchone()[0]:
        pages.save()
    if not material:
        return None
    best = None
    highest = -1.0
    best_dependent = True
    screens: dict[str, research_quality.Trace] = {}
    dependencies: dict[tuple[str, str], bool] = {}

    def profile(row: Any) -> research_quality.Trace:
        if row[0] not in screens:
            screens[row[0]] = research_quality.trace(row[7], row[4], truncated=True)
        return screens[row[0]]

    from .topic_evidence import latest_agenda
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
        parent_review = children_by_origin.get(thought_id)
        if parent_review:
            if compound:
                continue
            # A delivery may register a gathering topic before the independent
            # evidence pair arrives. Only reuse that exact, unbound child.
            decision = None
            if topic_policy.available(db, 138):
                decision = db.execute(
                    """SELECT f.status,f.topic_id FROM research_report_followups f
                    JOIN research_report_versions v ON v.report_id=f.report_id
                    AND v.subject_id=f.subject_id WHERE f.subject_id=? AND v.topic_id=?
                    AND f.question_hash=? AND f.question=? ORDER BY v.rowid DESC LIMIT 1""",
                    (subject, parent_review[1], content_hash(original.strip()), original.strip()),
                ).fetchone()
            if decision and decision[0] != "admitted":
                continue
            if topic is not None and (
                not decision
                or decision[0] != "admitted"
                or decision[1] != topic["topic_id"]
                or topic["status"] != "gathering"
                or latest_agenda(db, subject, topic["topic_id"])
            ):
                continue
        terms = topic_terms(question)
        if len(terms) < 2:
            continue
        sid = PREFIX + content_hash([subject, identity(question)])
        existing = latest_agenda(db, subject, topic["topic_id"]) if topic is not None else None
        if existing:
            if existing[1] == "abandoned":
                continue
            sid = existing[3]
        else:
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
                # A new cycle has its own immutable notebook. No timer-only wake:
                # both readings must arrive after the entire quiet period.
                cutoff = datetime.fromisoformat(existing[2]) + timedelta(days=30)
                if topic is None or topic["status"] != "deferred" or instant <= cutoff:
                    continue
                sid = PREFIX + content_hash([subject, identity(question), existing[0]])
            else:
                cutoff = datetime.fromisoformat(existing[2])
            used.update(digest for item in history for digest in item["hashes"])
            if topic is not None:
                for prior in db.execute(
                    "SELECT target_id FROM research_topic_links WHERE subject_id=? AND topic_id=? "
                    "AND link_type='agenda' ORDER BY rowid DESC LIMIT 4",
                    (subject, topic["topic_id"]),
                ):
                    used.update(d for r in _receipts(db, prior[0]) for d in r["hashes"])
        matches = []
        for row, words, fetched, host in material:
            if parent_review and (fetched <= parent_review[2] or row[1] in parent_review[3]):
                continue
            overlap = terms & words
            if len(overlap) < 2 or row[1] in used:
                continue
            if existing and fetched <= cutoff:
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
                if score < highest or (score == highest and not best_dependent):
                    continue
                # Never discard a relevant counterexample just for uncertain
                # origin. Prefer less dependent readings among equal matches.
                key_pair = (first[0], second[0])
                if key_pair not in dependencies:
                    a, b = profile(first), profile(second)
                    dependencies[key_pair] = (
                        a.secondary or b.secondary or bool(research_quality.overlap(a, b))
                    )
                dependent = dependencies[key_pair]
                if score == highest and dependent:
                    continue
                best_dependent = dependent
                highest = score
                best = dict(
                    source_type="question",
                    source_id=sid,
                    topic=question,
                    compound=compound,
                    original_question=original,
                    origin_thought=thought_id,
                    follow_on_topic=parent_review[1] if parent_review else None,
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
