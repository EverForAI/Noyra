"""Durable lifecycle for autonomous research questions.

This layer records topic maturation separately from goals. It never grants a
capability, activates a goal, or turns a score into a conclusion.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash, new_id, utc_now

from . import inquiry, research_topics

ACTIVE_STATUSES = frozenset(
    {"discovered", "gathering", "candidate", "proposed", "deferred", "evolving"}
)
TERMINAL_STATUSES = frozenset({"completed", "withdrawn"})


def normalize_question(text: str) -> str:
    return research_topics.identity(text)


def fingerprint(subject: str, question: str) -> str:
    return content_hash([subject, normalize_question(question)])


def _state_hash(row: dict[str, Any]) -> str:
    return content_hash(
        {
            key: row[key]
            for key in (
                "topic_id",
                "subject_id",
                "fingerprint",
                "question",
                "normalized_question",
                "status",
                "maturity",
                "novelty",
                "testability",
                "information_gain",
                "resource_cost",
                "conflict_score",
                "source_count",
                "hypothesis_count",
                "current_revision",
            )
        }
    )


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class TopicRecord:
    topic_id: str
    subject_id: str
    fingerprint: str
    question: str
    normalized_question: str
    status: str
    maturity: float
    novelty: float
    testability: float
    information_gain: float
    resource_cost: float
    conflict_score: float
    source_count: int
    hypothesis_count: int
    current_revision: int
    created_at: str
    updated_at: str


class ResearchTopicStore:
    def __init__(self, database: Any, subject_id: str, *, clock: Callable[[], str] = utc_now):
        self.database = database
        self.subject_id = subject_id
        self.clock = clock

    def ensure_from_question(self, question: str) -> TopicRecord:
        with self.database.transaction() as connection:
            return ensure_topic_connection(connection, self.subject_id, question, now=self.clock())

    def withdraw(self, topic_id: str, reason: str) -> TopicRecord:
        if not reason.strip() or len(reason) > 2000:
            raise ValueError("invalid withdrawal reason")
        with self.database.transaction() as connection:
            row = dict(self._get(connection, topic_id))
            if row["status"] not in {"gathering", "candidate", "deferred"}:
                raise IntegrityError("topic is terminal or governed by an existing goal")
            row["status"] = "withdrawn"
            return self._save(connection, row, reason)

    def _save(self, connection: Any, row: dict[str, Any], reason: str) -> TopicRecord:
        topic_id = row["topic_id"]
        row.update(current_revision=row["current_revision"] + 1, updated_at=self.clock())
        row["maturity"] = self._maturity(row)
        row["state_hash"] = _state_hash(row)
        connection.execute(
            "UPDATE research_topics SET status=?,maturity=?,testability=?,information_gain=?,resource_cost=?,"  # noqa: E501
            "conflict_score=?,source_count=?,hypothesis_count=?,current_revision=?,state_hash=?,updated_at=? WHERE topic_id=?",  # noqa: E501
            (
                row["status"],
                row["maturity"],
                row["testability"],
                row["information_gain"],
                row["resource_cost"],
                row["conflict_score"],
                row["source_count"],
                row["hypothesis_count"],
                row["current_revision"],
                row["state_hash"],
                row["updated_at"],
                topic_id,
            ),
        )
        self._revision(connection, row, reason)
        return self._record(row)

    def sync_goals(self, db: Any) -> None:
        """Project governance outcomes at agenda refresh; never change a goal."""
        # Historical databases can discover ordinary agendas during migration.
        # Do not suppress missing-table errors on a current schema.
        version = db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        if version and int(version[0]) < 132:
            return
        states = {
            "candidate": "proposed",
            "proposed": "proposed",
            "active": "active",
            "paused": "paused",
            "reconsidering": "paused",
            "abandoned": "withdrawn",
            "achieved": "completed",
        }
        rows = db.execute(
            "SELECT t.topic_id,g.status FROM research_topics t "
            "JOIN research_topic_links l ON l.topic_id=t.topic_id AND l.subject_id=t.subject_id "
            "JOIN goals g ON g.goal_id=l.target_id AND g.subject_id=t.subject_id "
            "WHERE t.subject_id=? AND t.status IN ('proposed','active','paused') "
            "AND l.link_type='goal' AND l.relation='candidate_goal'",
            (self.subject_id,),
        ).fetchall()
        for topic_id, goal_status in rows:
            row = dict(self._get(db, topic_id))
            if row["status"] != states[goal_status]:
                row["status"] = states[goal_status]
                self._save(db, row, f"linked goal status: {goal_status}")

    def candidate_ready(self, topic_id: str) -> bool:
        with self.database.connection() as connection:
            return self._ready(self._get(connection, topic_id))

    @staticmethod
    def _ready(row: Any) -> bool:
        return (
            row["status"] == "candidate"
            and float(row["maturity"]) >= 0.58
            and int(row["source_count"]) >= 2
            and int(row["hypothesis_count"]) >= 2
            and float(row["testability"]) >= 0.35
            and float(row["information_gain"]) >= float(row["resource_cost"])
        )

    def list(self, *, statuses: tuple[str, ...] = ()) -> list[TopicRecord]:
        with self.database.connection() as connection:
            if statuses:
                marks = ",".join("?" for _ in statuses)
                rows = connection.execute(
                    f"SELECT * FROM research_topics WHERE subject_id=? AND status IN ({marks}) "
                    "ORDER BY maturity DESC,updated_at DESC,topic_id",
                    (self.subject_id, *statuses),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM research_topics WHERE subject_id=? ORDER BY updated_at DESC,topic_id",  # noqa: E501
                    (self.subject_id,),
                ).fetchall()
        return [self._record(row) for row in rows]

    def verify_integrity(self) -> int:
        with self.database.read_transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM research_topics WHERE subject_id=?", (self.subject_id,)
            ).fetchall()
            for row in rows:
                if _state_hash(dict(row)) != row["state_hash"]:
                    raise IntegrityError(f"research topic state mismatch: {row['topic_id']}")
                revisions = connection.execute(
                    "SELECT * FROM research_topic_revisions WHERE topic_id=? ORDER BY revision_number",  # noqa: E501
                    (row["topic_id"],),
                ).fetchall()
                if len(revisions) != int(row["current_revision"]):
                    raise IntegrityError("research topic revision count mismatch")
                for number, revision in enumerate(revisions, 1):
                    snapshot = dict(row)
                    snapshot.update(dict(revision), current_revision=number)
                    if (
                        revision["revision_number"] != number
                        or revision["subject_id"] != self.subject_id
                        or revision["state_hash"] != _state_hash(snapshot)
                    ):
                        raise IntegrityError("research topic revision mismatch")
                if not revisions or revisions[-1]["state_hash"] != row["state_hash"]:
                    raise IntegrityError("research topic latest revision mismatch")
            return len(rows)

    @staticmethod
    def _maturity(row: dict[str, Any]) -> float:
        source = min(1.0, int(row["source_count"]) / 3)
        hypotheses = min(1.0, int(row["hypothesis_count"]) / 2)
        conflict = float(row["conflict_score"])
        evidence = 0.25 * source + 0.25 * hypotheses + 0.2 * float(row["testability"])
        value = (
            0.2 * float(row["information_gain"])
            + 0.15 * (1 - float(row["resource_cost"]))
            + 0.15 * conflict
        )
        return _clamp(evidence + value)

    @staticmethod
    def _record(row: Any) -> TopicRecord:
        if row is None:
            raise IntegrityError("research topic is missing")
        return TopicRecord(
            row["topic_id"],
            row["subject_id"],
            row["fingerprint"],
            row["question"],
            row["normalized_question"],
            row["status"],
            float(row["maturity"]),
            float(row["novelty"]),
            float(row["testability"]),
            float(row["information_gain"]),
            float(row["resource_cost"]),
            float(row["conflict_score"]),
            int(row["source_count"]),
            int(row["hypothesis_count"]),
            int(row["current_revision"]),
            row["created_at"],
            row["updated_at"],
        )

    def _get(self, connection: Any, topic_id: str) -> Any:
        row = connection.execute(
            "SELECT * FROM research_topics WHERE subject_id=? AND topic_id=?",
            (self.subject_id, topic_id),
        ).fetchone()
        if row is None or row["state_hash"] != _state_hash(dict(row)):
            raise IntegrityError("research topic missing or inconsistent")
        return row

    def _link(self, db: Any, topic_id: str, kind: str, target: str, relation: str) -> None:
        self._get(db, topic_id)
        queries = {
            "agenda": "SELECT 1 FROM thought_agenda_items WHERE subject_id=? AND agenda_id=?",
            "goal": "SELECT 1 FROM goals WHERE subject_id=? AND goal_id=?",
            "thought": "SELECT 1 FROM thought_episodes WHERE subject_id=? AND thought_id=?",
            "observation": "SELECT 1 FROM observations WHERE subject_id=? AND observation_id=?",
            "claim": (
                "SELECT 1 FROM world_claims w JOIN world_claim_revisions r "
                "ON w.claim_id=r.claim_id WHERE w.subject_id=? AND r.revision_id=?"
            ),
            "hypothesis": (
                "SELECT 1 FROM thought_episodes t,"
                "json_each(t.proposal_json,'$.hypotheses') h WHERE t.subject_id=? "
                "AND t.thought_id=? AND json_extract(h.value,'$.slot')=?"
            ),
        }
        if (
            kind not in queries
            or not db.execute(
                queries[kind],
                (self.subject_id, target, relation)
                if kind == "hypothesis"
                else (self.subject_id, target),
            ).fetchone()
        ):
            raise IntegrityError("invalid topic link target")
        db.execute(
            "INSERT INTO research_topic_links(link_id,topic_id,subject_id,link_type,"
            "target_id,relation,created_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(topic_id,link_type,target_id,relation) DO NOTHING",
            (new_id("tlink"), topic_id, self.subject_id, kind, target, relation, self.clock()),
        )

    def _review(
        self, db: Any, topic_id: str, proposal: inquiry.InquiryProposal, comparison: dict[str, Any]
    ) -> bool:
        """Called in the same transaction immediately after inquiry.adjudicate."""
        row = dict(self._get(db, topic_id))
        if row["status"] not in {"gathering", "candidate", "deferred"}:
            return False
        observations = set()
        for item in comparison["claims"]:
            observation = db.execute(
                "SELECT observation_id FROM observations WHERE subject_id=? AND event_id=?",
                (self.subject_id, item["event_id"]),
            ).fetchone()
            if observation is None:
                raise IntegrityError("missing inquiry observation")
            observations.add(observation[0])
            self._link(db, topic_id, "observation", observation[0], "reviewed")
            self._link(db, topic_id, "claim", item["revision_id"], "reviewed_revision")
        signals = [{e.relation for e in h.evidence} for h in proposal.hypotheses]
        conflicts = sum({"support", "counter"} <= pair for pair in signals)
        informative = sum(bool(pair & {"support", "counter"}) for pair in signals)
        independent = not comparison["shared_origin_signal"]
        row.update(
            status="candidate",
            source_count=len(observations) if independent else 1,
            hypothesis_count=len(signals),
            conflict_score=conflicts / len(signals),
            testability=informative / len(signals),
            information_gain=0.0
            if comparison["repeated_origin_signal"]
            else informative / len(signals),
        )
        row["maturity"] = self._maturity(row)
        if not self._ready(row):
            row["status"] = "deferred"
        self._save(db, row, "hypothesis comparison completed")
        return self._ready(row)

    def bind_goal(self, db: Any, topic_id: str, goal_id: str) -> None:
        row = dict(self._get(db, topic_id))
        if not self._ready(row):
            raise IntegrityError("unqualified topic cannot propose a goal")
        self._link(db, topic_id, "goal", goal_id, "candidate_goal")
        row["status"] = "proposed"
        self._save(db, row, "submitted for independent goal governance")

    @staticmethod
    def _revision(connection: Any, row: dict[str, Any], reason: str) -> None:
        connection.execute(
            "INSERT INTO research_topic_revisions(revision_id,topic_id,subject_id,revision_number,status,question,maturity,"  # noqa: E501
            "novelty,testability,information_gain,resource_cost,conflict_score,source_count,hypothesis_count,reason,state_hash,created_at) "  # noqa: E501
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_id("trev"),
                row["topic_id"],
                row["subject_id"],
                row["current_revision"],
                row["status"],
                row["question"],
                row["maturity"],
                row["novelty"],
                row["testability"],
                row["information_gain"],
                row["resource_cost"],
                row["conflict_score"],
                row["source_count"],
                row["hypothesis_count"],
                reason,
                row["state_hash"],
                row["updated_at"],
            ),
        )


def ensure_topic_connection(
    connection: Any, subject_id: str, question: str, *, now: str
) -> TopicRecord:
    """Transaction-local registration used by agenda discovery."""
    clean = question.strip()
    if not normalize_question(clean) or len(clean) > 2000:
        raise ValueError("invalid research question")
    fp = fingerprint(subject_id, clean)
    row = connection.execute(
        "SELECT * FROM research_topics WHERE subject_id=? AND fingerprint=?", (subject_id, fp)
    ).fetchone()
    if row is None:
        topic_id = new_id("topic")
        values = {
            "topic_id": topic_id,
            "subject_id": subject_id,
            "fingerprint": fp,
            "question": clean,
            "normalized_question": normalize_question(clean),
            "status": "gathering",
            "maturity": 0.18,
            "novelty": 0.65,
            "testability": 0.5,
            "information_gain": 0.55,
            "resource_cost": 0.35,
            "conflict_score": 0.0,
            "source_count": 0,
            "hypothesis_count": 0,
            "current_revision": 1,
            "created_at": now,
            "updated_at": now,
        }
        values["state_hash"] = _state_hash(values)
        connection.execute(
            "INSERT INTO research_topics(topic_id,subject_id,fingerprint,question,normalized_question,status,maturity,novelty,testability,information_gain,resource_cost,conflict_score,source_count,hypothesis_count,current_revision,state_hash,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",  # noqa: E501
            tuple(
                values[k]
                for k in (
                    "topic_id",
                    "subject_id",
                    "fingerprint",
                    "question",
                    "normalized_question",
                    "status",
                    "maturity",
                    "novelty",
                    "testability",
                    "information_gain",
                    "resource_cost",
                    "conflict_score",
                    "source_count",
                    "hypothesis_count",
                    "current_revision",
                    "state_hash",
                    "created_at",
                    "updated_at",
                )
            ),
        )
        ResearchTopicStore._revision(connection, values, "topic discovered")
        row = connection.execute(
            "SELECT * FROM research_topics WHERE topic_id=?", (topic_id,)
        ).fetchone()
    return ResearchTopicStore._record(row)
