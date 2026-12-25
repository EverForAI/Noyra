"""Durable lifecycle for autonomous research questions.

This layer records topic maturation separately from goals. It never grants a
capability, activates a goal, or turns a score into a conclusion.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash, new_id, utc_now

TOPIC_PREFIX = "topic-v1:"
ACTIVE_STATUSES = frozenset(
    {"discovered", "gathering", "candidate", "proposed", "deferred", "evolving"}
)
TERMINAL_STATUSES = frozenset({"completed", "withdrawn"})


def normalize_question(text: str) -> str:
    value = unicodedata.normalize("NFKC", text).casefold()
    value = re.sub(r"\s+", " ", value).strip(" .!?")
    return value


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

    def ensure_from_question(
        self,
        question: str,
        *,
        source_ids: Iterable[str] = (),
        source_type: str = "agenda",
        initial_status: str = "gathering",
        novelty: float = 0.65,
        testability: float = 0.5,
        information_gain: float = 0.55,
        resource_cost: float = 0.35,
    ) -> TopicRecord:
        clean = question.strip()
        if not clean or len(clean) > 2_000:
            raise ValueError("research topic question is invalid")
        if initial_status not in ACTIVE_STATUSES:
            raise ValueError("research topic initial status is invalid")
        now = self.clock()
        normalized = normalize_question(clean)
        fp = fingerprint(self.subject_id, clean)
        ids = tuple(dict.fromkeys(str(value) for value in source_ids if str(value)))
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM research_topics WHERE subject_id=? AND fingerprint=?",
                (self.subject_id, fp),
            ).fetchone()
            if row is None:
                topic_id = new_id("topic")
                values = {
                    "topic_id": topic_id,
                    "subject_id": self.subject_id,
                    "fingerprint": fp,
                    "question": clean,
                    "normalized_question": normalized,
                    "status": initial_status,
                    "maturity": 0.18,
                    "novelty": _clamp(novelty),
                    "testability": _clamp(testability),
                    "information_gain": _clamp(information_gain),
                    "resource_cost": _clamp(resource_cost),
                    "conflict_score": 0.0,
                    "source_count": 0,
                    "hypothesis_count": 0,
                    "current_revision": 1,
                    "created_at": now,
                    "updated_at": now,
                }
                values["state_hash"] = _state_hash(values)
                connection.execute(
                    "INSERT INTO research_topics("
                    "topic_id,subject_id,fingerprint,question,normalized_question,status,"
                    "maturity,novelty,testability,information_gain,resource_cost,conflict_score,"
                    "source_count,hypothesis_count,current_revision,state_hash,created_at,updated_at) "  # noqa: E501
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tuple(
                        values[key]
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
                            "state_hash",
                            "created_at",
                            "updated_at",
                        )
                    ),
                )
                self._revision(connection, values, "topic discovered")
                row = connection.execute(
                    "SELECT * FROM research_topics WHERE topic_id=?", (topic_id,)
                ).fetchone()
            topic = self._record(row)
            for target in ids:
                self._link(connection, topic.topic_id, source_type, target, "supports_topic", now)
            return topic

    def link(
        self, topic_id: str, link_type: str, target_id: str, relation: str = "supports_topic"
    ) -> None:
        if link_type not in {"agenda", "observation", "claim", "hypothesis", "goal", "thought"}:
            raise ValueError("research topic link type is invalid")
        with self.database.transaction() as connection:
            self._get(connection, topic_id)
            self._link(connection, topic_id, link_type, target_id, relation, self.clock())

    def advance(
        self,
        topic_id: str,
        *,
        status: str | None = None,
        source_count: int | None = None,
        hypothesis_count: int | None = None,
        conflict_score: float | None = None,
        testability: float | None = None,
        information_gain: float | None = None,
        resource_cost: float | None = None,
        reason: str,
    ) -> TopicRecord:
        if not reason.strip() or len(reason) > 2_000:
            raise ValueError("research topic reason is invalid")
        with self.database.transaction() as connection:
            row = dict(self._get(connection, topic_id))
            target_status = status or str(row["status"])
            if target_status not in ACTIVE_STATUSES | TERMINAL_STATUSES | {
                "accepted",
                "active",
                "paused",
            }:
                raise ValueError("research topic status is invalid")
            if str(row["status"]) in TERMINAL_STATUSES and target_status not in TERMINAL_STATUSES:
                raise IntegrityError("terminal research topic cannot reopen silently")
            row.update(
                status=target_status,
                source_count=int(row["source_count"] if source_count is None else source_count),
                hypothesis_count=int(
                    row["hypothesis_count"] if hypothesis_count is None else hypothesis_count
                ),
                conflict_score=_clamp(
                    row["conflict_score"] if conflict_score is None else conflict_score
                ),
                testability=_clamp(row["testability"] if testability is None else testability),
                information_gain=_clamp(
                    row["information_gain"] if information_gain is None else information_gain
                ),
                resource_cost=_clamp(
                    row["resource_cost"] if resource_cost is None else resource_cost
                ),
                current_revision=int(row["current_revision"]) + 1,
                updated_at=self.clock(),
            )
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
            return self._record(
                connection.execute(
                    "SELECT * FROM research_topics WHERE topic_id=?", (topic_id,)
                ).fetchone()
            )

    def candidate_ready(self, topic_id: str) -> bool:
        with self.database.connection() as connection:
            row = self._get(connection, topic_id)
            return (
                row["status"] in {"candidate", "proposed"}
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

    @staticmethod
    def _get(connection: Any, topic_id: str) -> Any:
        row = connection.execute(
            "SELECT * FROM research_topics WHERE topic_id=?", (topic_id,)
        ).fetchone()
        if row is None:
            raise IntegrityError("research topic is missing")
        return row

    @staticmethod
    def _link(
        connection: Any, topic_id: str, link_type: str, target_id: str, relation: str, now: str
    ) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO research_topic_links(link_id,topic_id,subject_id,link_type,target_id,relation,created_at) "  # noqa: E501
            "SELECT ?,topic_id,subject_id,?,?,?,? FROM research_topics WHERE topic_id=?",
            (new_id("tlink"), link_type, target_id, relation, now, topic_id),
        )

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
    connection: Any, subject_id: str, question: str, *, now: str, source_ids: Iterable[str] = ()
) -> TopicRecord:
    """Transaction-local registration used by agenda discovery."""
    clean = question.strip()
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
    topic = ResearchTopicStore._record(row)
    for target in dict.fromkeys(str(v) for v in source_ids if str(v)):
        ResearchTopicStore._link(
            connection, topic.topic_id, "observation", target, "supports_topic", now
        )
    return topic
