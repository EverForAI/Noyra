"""Durable lifecycle for autonomous research questions.

This layer records topic maturation separately from goals. It never grants a
capability, activates a goal, or turns a score into a conclusion.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash, new_id, utc_now

from . import inquiry, research_topics, topic_evidence, topic_policy
from .settings import CognitionSettings

RESEARCHABLE = frozenset({"gathering", "candidate", "deferred"})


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
            return self._register(connection, question)

    def lineage(self, topic_id: str) -> list[tuple[str, str, str]]:
        """Return directed edges, not inferred transfers of evidence or permission."""
        with self.database.read_transaction() as db:
            self._get(db, topic_id)
            return [
                (r[0], r[1], r[2])
                for r in db.execute(
                    "SELECT source_id,kind,target_id FROM research_topic_edges "
                    "WHERE subject_id=? AND (source_id=? OR target_id=?) ORDER BY rowid",
                    (self.subject_id, topic_id, topic_id),
                )
            ]

    def _edge(self, db: Any, source: str, target: str, kind: str, reason: str) -> None:
        if source == target or not reason.strip() or len(reason) > 1000:
            raise ValueError("invalid topic relationship")
        a = self._get(db, source)
        b = self._get(db, target)
        if kind not in {"split", "merge", "related"} or (kind == "split" and not reason.strip()):
            raise IntegrityError("unsupported topic relationship")
        if kind == "related" and reason == "review follow-up":
            linked = db.execute(
                "SELECT 1 FROM research_topic_links WHERE subject_id=? AND topic_id=? "
                "AND link_type='agenda' LIMIT 1",
                (self.subject_id, target),
            ).fetchone()
            if (
                a["status"] != "candidate"
                or b["status"] not in RESEARCHABLE
                or linked
                or db.execute(
                    "SELECT 1 FROM research_topic_edges WHERE subject_id=? AND kind='related' "
                    "AND reason='review follow-up' AND (source_id=? OR target_id=?)",
                    (self.subject_id, source, target),
                ).fetchone()
            ):
                raise IntegrityError("follow-up must be one unbound child of an accepted review")
        if kind == "merge" and (
            a["status"] != "gathering"
            or b["status"] not in RESEARCHABLE
            or topic_policy.frame(a["normalized_question"])
            != topic_policy.frame(b["normalized_question"])
            or db.execute(
                "SELECT 1 FROM research_topic_links WHERE topic_id=? LIMIT 1", (source,)
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM research_topic_edges WHERE target_id=? AND kind=?",
                (source, "merge"),
            ).fetchone()
        ):
            raise IntegrityError("only unbound equivalent questions can be merged")
        db.execute(
            "INSERT INTO research_topic_edges(subject_id,source_id,target_id,kind,"
            "reason,created_at) VALUES(?,?,?,?,?,?) ON CONFLICT(subject_id,source_id,"
            "kind,target_id) DO NOTHING",
            (self.subject_id, source, target, kind, reason, self.clock()),
        )
        if kind == "merge":
            self._save(db, dict(a, status="withdrawn"), "duplicate question merged into " + target)

    def _register(self, db: Any, question: str) -> TopicRecord:
        existing = lookup(db, self.subject_id, question)
        if existing is not None:
            return self._record(self._get(db, existing["topic_id"]))
        nearby = topic_policy.neighbors(db, self.subject_id)
        key = normalize_question(question)
        same = next(
            (
                r
                for r in nearby
                if topic_policy.frame(r["normalized_question"]) == topic_policy.frame(key)
            ),
            None,
        )
        if same is not None:
            canonical = lookup(db, self.subject_id, same["question"])
            if canonical["status"] not in RESEARCHABLE:
                return self._record(canonical)
            alias = ensure_topic_connection(db, self.subject_id, question, now=self.clock())
            self._edge(
                db, alias.topic_id, canonical["topic_id"], "merge", "equivalent question frame"
            )
            return self._record(self._get(db, canonical["topic_id"]))
        ranked = sorted(
            (
                (topic_policy.similarity(key, r["normalized_question"]), r["topic_id"])
                for r in nearby
            ),
            reverse=True,
        )
        novelty = 1.0 - 0.5 * ranked[0][0] if ranked else 1.0
        item = ensure_topic_connection(
            db, self.subject_id, question, now=self.clock(), novelty=novelty
        )
        for score, other in ranked[:3]:
            if score >= 0.5:
                self._edge(
                    db,
                    item.topic_id,
                    other,
                    "related",
                    "shared terms; independent evidence required",
                )
        return item

    def _split(self, db: Any, question: str) -> tuple[TopicRecord, ...]:
        parts = topic_policy.parts(question)
        if not parts or len({topic_policy.frame(normalize_question(q)) for q in parts}) != len(
            parts
        ):
            raise ValueError("expected two or three distinct questions")
        parent = self._register(db, question)
        if parent.status not in {"gathering", "evolving"}:
            raise IntegrityError("cannot split a closed or governed topic")
        if db.execute(
            "SELECT 1 FROM research_topic_links WHERE topic_id=? "
            "AND relation!='question_origin' LIMIT 1",
            (parent.topic_id,),
        ).fetchone():
            raise IntegrityError("cannot split an already bound topic")
        children = tuple(self._register(db, q) for q in parts)
        if len({c.topic_id for c in children}) != len(parts):
            raise IntegrityError("split would duplicate a child")
        for child in children:
            self._edge(
                db, parent.topic_id, child.topic_id, "split", "separate explicit subquestion"
            )
        if parent.status != "evolving":
            self._save(
                db,
                dict(self._get(db, parent.topic_id), status="evolving"),
                "split into independent questions",
            )
        return children

    def split(self, question: str) -> tuple[TopicRecord, ...]:
        with self.database.transaction() as db:
            return self._split(db, question)

    def discover(self, db: Any, candidate: dict[str, Any]) -> TopicRecord:
        if candidate.get("compound"):
            self._split(db, candidate["compound"])
            parent = lookup(db, self.subject_id, candidate["compound"])
            self._link(
                db, parent["topic_id"], "thought", candidate["origin_thought"], "question_origin"
            )
        if candidate.get("follow_on_topic"):
            from .research_report import ResearchReportStore

            ResearchReportStore(self.database, self.subject_id).admit_selected(
                db, candidate["follow_on_topic"], candidate["original_question"], self.clock()
            )
        item = self._register(db, candidate.get("original_question", candidate["topic"]))
        self._link(db, item.topic_id, "thought", candidate["origin_thought"], "question_origin")
        if candidate.get("follow_on_topic"):
            self._edge(
                db, candidate["follow_on_topic"], item.topic_id, "related", "review follow-up"
            )
        if item.status not in RESEARCHABLE:
            raise IntegrityError("topic cannot be reopened")
        # A child may have waited weeks for its first pair. Start its idle clock
        # at admission, not when its sibling was first considered.
        if item.status != "gathering" or item.updated_at != self.clock():
            row = dict(self._get(db, item.topic_id))
            row.update(
                status="gathering",
                source_count=0,
                hypothesis_count=0,
                testability=0.0,
                information_gain=0.0,
                conflict_score=0.0,
            )
            return self._save(db, row, "new evidence pair admitted for independent review")
        return item

    def abandon(self, db: Any, topic_id: str) -> None:
        row = dict(self._get(db, topic_id))
        if row["status"] in RESEARCHABLE:
            row["status"] = "withdrawn"
            self._save(db, row, "inquiry abandoned")

    def defer(self, db: Any, topic_id: str, reason: str) -> None:
        row = dict(self._get(db, topic_id))
        if row["status"] in {"gathering", "candidate"}:
            row.update(status="deferred", information_gain=0.0)
            self._save(db, row, reason)

    def stale(self, db: Any, agenda_id: str) -> bool:
        if not topic_policy.available(db):
            return False
        row = db.execute(
            "SELECT t.* FROM research_topics t JOIN research_topic_links l ON "
            "l.topic_id=t.topic_id AND l.subject_id=t.subject_id WHERE t.subject_id=? "
            "AND l.link_type='agenda' AND l.target_id=?",
            (self.subject_id, agenda_id),
        ).fetchone()
        if row is None:
            return False
        if row["status"] not in {"gathering", "candidate"}:
            return True
        return row["status"] in RESEARCHABLE and datetime.fromisoformat(
            self.clock()
        ) - datetime.fromisoformat(row["updated_at"]) >= timedelta(days=7)

    def park_inactive_candidates(self, db: Any) -> None:
        """After admission, cool resolved candidates without a fresh pair.

        Open agendas are handled separately to respect pending model calls.
        """
        if not topic_policy.available(db):
            return
        cutoff = datetime.fromisoformat(self.clock()) - timedelta(days=7)
        rows = db.execute(
            "SELECT t.topic_id,t.updated_at FROM research_topics t "
            "JOIN research_topic_links l ON l.topic_id=t.topic_id AND l.subject_id=t.subject_id "
            "JOIN thought_agenda_items a ON a.agenda_id=l.target_id AND a.subject_id=t.subject_id "
            "WHERE t.subject_id=? AND t.status='candidate' AND l.link_type='agenda' "
            "AND a.status='resolved' AND NOT EXISTS (SELECT 1 FROM research_topic_links n "
            "JOIN thought_agenda_items b ON b.agenda_id=n.target_id AND b.subject_id=n.subject_id "
            "WHERE n.topic_id=t.topic_id AND n.subject_id=t.subject_id AND n.link_type='agenda' "
            "AND b.rowid>a.rowid) ORDER BY t.updated_at,t.topic_id LIMIT 16",
            (self.subject_id,),
        ).fetchall()
        for topic_id, stamp in rows:
            if datetime.fromisoformat(stamp) <= cutoff:
                self.defer(db, topic_id, "no fresh evidence after review")

    def park_agenda(self, db: Any, agenda_id: str) -> None:
        if topic_policy.available(db):
            for row in db.execute(
                "SELECT topic_id FROM research_topic_links WHERE subject_id=? AND "
                "link_type='agenda' AND target_id=?",
                (self.subject_id, agenda_id),
            ).fetchall():
                self.defer(db, row[0], "agenda retired: stale or withdrawn evidence")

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
            "UPDATE research_topics SET status=?,maturity=?,novelty=?,testability=?,information_gain=?,resource_cost=?,"  # noqa: E501
            "conflict_score=?,source_count=?,hypothesis_count=?,current_revision=?,state_hash=?,updated_at=? WHERE topic_id=?",  # noqa: E501
            (
                row["status"],
                row["maturity"],
                row["novelty"],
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
        with self.database.read_transaction() as connection:
            if not self._ready(self._get(connection, topic_id)):
                return False
            agenda = topic_evidence.latest_agenda(connection, self.subject_id, topic_id)
            return bool(
                agenda
                and topic_evidence.current_review(
                    connection,
                    self.subject_id,
                    agenda[0],
                    research_topics.LocalReadings(self.database, self.subject_id),
                )
            )

    def dossier(self, topic_id: str, settings: CognitionSettings) -> dict[str, Any]:
        """Private evidence snapshot; limits are shared ceilings, not estimates."""
        with self.database.read_transaction() as db:
            return self._dossier(db, topic_id, settings)

    def _dossier(self, db: Any, topic_id: str, settings: CognitionSettings) -> dict[str, Any]:
        from .research_report import build_report

        topic = self._get(db, topic_id)
        dossier = topic_evidence.dossier(
            db,
            self.subject_id,
            topic,
            settings,
            research_topics.LocalReadings(self.database, self.subject_id),
        )
        dossier["research_report"] = build_report(
            self.database, db, self.subject_id, topic, dossier
        )
        return dossier

    def verify_report(
        self, topic_id: str, settings: CognitionSettings, report: dict[str, Any]
    ) -> None:
        """Verify a private snapshot against live evidence, not merely its own digest."""
        from .research_report import ResearchReportStore

        with self.database.read_transaction() as db:
            expected = self._dossier(db, topic_id, settings)["research_report"]
            digest = content_hash(report)
            if digest == content_hash(expected):
                return
            # Caller-supplied logs cannot be normalized away. Accept only the
            # exact persisted head, after validating its current evidence too.
            reports = ResearchReportStore(self.database, self.subject_id)
            head = reports._head(db, topic_id)
            if head:
                saved = reports._read(head)
                if digest == content_hash(saved) and reports._matches(saved, expected):
                    return
            raise IntegrityError("research report changed or no longer current")

    def snapshot_report(self, topic_id: str, settings: CognitionSettings) -> dict[str, Any]:
        """Persist one immutable report version and queue, but never dispatch, re-assessment."""
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).snapshot(
            topic_id, settings, now=self.clock()
        )

    def report_versions(self, topic_id: str) -> list[dict[str, Any]]:
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).versions(topic_id)

    def pending_report_reassessments(self, topic_id: str | None = None) -> list[dict[str, Any]]:
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).pending_reassessments(
            topic_id=topic_id
        )

    def resolve_report_reassessment(self, request_id: str, *, now: str | None = None) -> None:
        from .research_report import ResearchReportStore

        with self.database.transaction() as db:
            ResearchReportStore(self.database, self.subject_id).decide(
                db,
                request_id,
                CognitionSettings(),
                now or self.clock(),
                "resolve",
                "Closed without asserting research completion",
            )

    def accept_research_delivery(self, report_id: str, criteria: tuple[str, ...]) -> dict[str, Any]:
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).accept_delivery(
            report_id, criteria, now=self.clock()
        )

    def verify_research_delivery(self, delivery_id: str) -> dict[str, Any]:
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).verify_delivery(delivery_id)

    def research_followups(self, *, status: str | None = None) -> list[dict[str, Any]]:
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).followups(status=status)

    def decide_research_followup(
        self, followup_id: str, decision: str, *, reason: str
    ) -> dict[str, Any]:
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).decide_followup(
            followup_id, decision, reason=reason, now=self.clock()
        )

    def report_diffs(self, topic_id: str) -> list[dict[str, Any]]:
        from .research_report import ResearchReportStore

        return ResearchReportStore(self.database, self.subject_id).diffs(topic_id)

    def govern_reassessment(
        self,
        request_id: str,
        settings: CognitionSettings,
        *,
        decision: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        from .research_report import ResearchReportStore

        with self.database.transaction() as db:
            return ResearchReportStore(self.database, self.subject_id).decide(
                db, request_id, settings, self.clock(), decision, reason
            )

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
                if (
                    normalize_question(row["question"]) != row["normalized_question"]
                    or fingerprint(self.subject_id, row["question"]) != row["fingerprint"]
                    or _state_hash(dict(row)) != row["state_hash"]
                ):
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
            for link in connection.execute(
                "SELECT * FROM research_topic_links WHERE subject_id=?", (self.subject_id,)
            ):
                self._validate_target(
                    connection,
                    link["topic_id"],
                    link["link_type"],
                    link["target_id"],
                    link["relation"],
                )
            if topic_policy.available(connection):
                for edge in connection.execute(
                    "SELECT * FROM research_topic_edges WHERE subject_id=?", (self.subject_id,)
                ):
                    source = self._get(connection, edge["source_id"])
                    target = self._get(connection, edge["target_id"])
                    if edge["kind"] == "merge" and (
                        source["status"] != "withdrawn"
                        or topic_policy.frame(source["normalized_question"])
                        != topic_policy.frame(target["normalized_question"])
                    ):
                        raise IntegrityError("invalid topic merge")
                    if edge["kind"] == "split" and (
                        source["status"] != "evolving"
                        or topic_policy.frame(target["normalized_question"])
                        not in {
                            topic_policy.frame(normalize_question(q))
                            for q in topic_policy.parts(source["question"])
                        }
                    ):
                        raise IntegrityError("invalid topic split")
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
        return _clamp((evidence + value) * float(row["novelty"])) if source else 0.0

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
        self._validate_target(db, topic_id, kind, target, relation)
        self._insert_link(db, topic_id, kind, target, relation)

    def _validate_target(
        self, db: Any, topic_id: str, kind: str, target: str, relation: str
    ) -> None:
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

    def _insert_link(self, db: Any, topic_id: str, kind: str, target: str, relation: str) -> None:
        db.execute(
            "INSERT INTO research_topic_links(link_id,topic_id,subject_id,link_type,"
            "target_id,relation,created_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(topic_id,link_type,target_id,relation) DO NOTHING",
            (new_id("tlink"), topic_id, self.subject_id, kind, target, relation, self.clock()),
        )

    def _review(
        self,
        db: Any,
        topic_id: str,
        call_id: str,
        proposal: inquiry.InquiryProposal,
        comparison: dict[str, Any],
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
        novel = not comparison["repeated_origin_signal"]
        prior = {h["slot"]: h["state"] for h in comparison["previous"]}
        states = inquiry._states(
            proposal, {c["event_id"]: c["revision_id"] for c in comparison["claims"]}, comparison
        )
        changed = sum(state != prior.get(slot, "untested") for slot, state in states.items())
        gain = (0.7 * informative + 0.3 * changed) / len(signals)
        cost = topic_policy.effort(db, self.subject_id, call_id)
        row.update(
            status="candidate",
            source_count=len(observations) if independent else 1,
            hypothesis_count=len(signals),
            conflict_score=conflicts / len(signals),
            testability=informative / len(signals),
            novelty=1.0 if novel and independent else 0.0,
            resource_cost=cost,
            information_gain=gain if novel and independent else 0.0,
        )
        row["maturity"] = self._maturity(row)
        if not self._ready(row) or all(state == "withdrawn" for state in states.values()):
            row["status"] = "deferred"
        self._save(db, row, "hypothesis comparison completed")
        return self._ready(row)

    def bind_goal(self, db: Any, topic_id: str, goal_id: str) -> None:
        row = dict(self._get(db, topic_id))
        if not self._ready(row):
            raise IntegrityError("unqualified topic cannot propose a goal")
        if not db.execute(
            "SELECT 1 FROM goals WHERE subject_id=? AND goal_id=? "
            "AND status='candidate' AND origin='self'",
            (self.subject_id, goal_id),
        ).fetchone():
            raise IntegrityError("topic must reference a new self-proposed candidate")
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


def lookup(db: Any, subject: str, question: str) -> Any:
    row = db.execute(
        "SELECT * FROM research_topics WHERE subject_id=? AND fingerprint=?",
        (subject, fingerprint(subject, question)),
    ).fetchone()
    if row is not None and row["status"] == "withdrawn":
        target = db.execute(
            "SELECT t.* FROM research_topic_edges e JOIN research_topics t ON "
            "t.topic_id=e.target_id AND t.subject_id=e.subject_id WHERE e.subject_id=? "
            "AND e.source_id=? AND e.kind='merge'",
            (subject, row["topic_id"]),
        ).fetchone()
        if target is not None:
            return target
    return row


def ensure_topic_connection(
    connection: Any, subject_id: str, question: str, *, now: str, novelty: float = 1.0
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
            "maturity": 0.0,
            "novelty": novelty,
            "testability": 0.0,
            "information_gain": 0.0,
            "resource_cost": 0.0,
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
            "SELECT * FROM research_topics WHERE subject_id=? AND topic_id=?",
            (subject_id, topic_id),
        ).fetchone()
    return ResearchTopicStore._record(row)
